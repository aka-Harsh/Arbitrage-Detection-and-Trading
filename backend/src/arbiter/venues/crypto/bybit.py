"""Bybit v5 spot and linear perpetual connectors.

Order books use the ``orderbook.<depth>.<symbol>`` topic: a ``snapshot`` on
subscribe, then ``delta`` messages whose update id ``u`` must increase by
exactly one. Bybit re-sends a ``snapshot`` after a service restart (``u == 1``),
which replaces the book. A gap in ``u`` or a crossed book stops publishing for
that symbol and resubscribes its topic, which makes Bybit send a fresh snapshot.

Linear perpetuals also subscribe to ``tickers.<symbol>``. The ticker is a
snapshot followed by deltas that carry only changed fields, so the connector
keeps the merged state to publish funding rate, next funding time, mark and
index price.

Docs: https://bybit-exchange.github.io/docs/v5/ws/connect
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any, ClassVar

import msgspec

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.core.models import FundingUpdate, Instrument
from arbiter.core.numeric import ONE
from arbiter.mapping.assets import canonical_asset
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import VenueConnector, parse_decimal_pairs
from arbiter.venues.http import HttpClient
from arbiter.venues.ws import Message, ResilientWebSocket, WsSettings

NS_PER_MS = 1_000_000
SYMBOLS_PER_SOCKET = 50
SUBSCRIBE_BATCH = 10
"""Bybit spot accepts at most 10 topics per subscribe request."""
DEFAULT_FUNDING_INTERVAL_S = 8 * 3600
FUNDING_PUBLISH_MIN_GAP_NS = 1_000_000_000
"""Tickers tick every 100 ms; funding is republished at most once a second unless the rate changes."""


class BookResult(StrEnum):
    """Outcome of feeding one orderbook message to :class:`BybitBook`."""

    SNAPSHOT = "snapshot"
    DELTA = "delta"
    IGNORED = "ignored"
    GAP = "gap"


class BybitBook:
    """Snapshot plus delta state for one symbol, validating Bybit's update id."""

    def __init__(self, book: L2Book, depth: int) -> None:
        self.book = book
        self.depth = depth
        self.synced = False
        self.last_u = 0

    def reset(self) -> None:
        """Drop the book and ignore deltas until the next snapshot."""
        self.book.clear()
        self.synced = False
        self.last_u = 0

    def apply(self, kind: str, data: dict[str, Any], exchange_ts_ns: int | None) -> BookResult:
        """Apply one ``orderbook`` payload. Returns GAP when the book cannot be trusted."""
        bids = parse_decimal_pairs(data["b"])
        asks = parse_decimal_pairs(data["a"])
        u = int(data["u"])
        if kind == "snapshot":
            self.book.apply_snapshot(bids, asks, seq=u, exchange_ts_ns=exchange_ts_ns)
            self.synced = True
            self.last_u = u
            self.book.truncate(self.depth)
            return BookResult.SNAPSHOT
        if kind != "delta" or not self.synced:
            return BookResult.IGNORED
        if u != self.last_u + 1:
            self.reset()
            return BookResult.GAP
        self.book.apply_deltas(bids, asks, seq=u, exchange_ts_ns=exchange_ts_ns)
        self.book.truncate(self.depth)
        self.last_u = u
        if self.book.is_crossed():
            self.reset()
            return BookResult.GAP
        return BookResult.DELTA


@dataclass
class _Shard:
    symbols: list[str]
    ws: ResilientWebSocket | None = None
    tickers: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_funding: dict[str, tuple[int, Decimal]] = field(default_factory=dict)


class _BybitBase(VenueConnector):
    """Shared logic for the spot and linear connectors."""

    asset_class = AssetClass.CRYPTO
    requires_credentials = False
    docs_url = "https://bybit-exchange.github.io/docs/v5/intro"

    category: ClassVar[str]
    rest_url: ClassVar[str] = "https://api.bybit.com"
    ws_url: ClassVar[str]
    with_tickers: ClassVar[bool] = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._rest: HttpClient | None = None
        self._volumes: dict[str, float] = {}
        self._books: dict[str, BybitBook] = {}
        self._shards: list[_Shard] = []
        self._unsynced: set[str] = set()
        self._funding_interval_s: dict[str, int] = {}
        self.gap_count = 0

    @property
    def book_depth(self) -> int:
        """Orderbook depth to subscribe: 50 unless the configuration needs more."""
        return 50 if self.config.depth <= 50 else 200

    # -- REST ---------------------------------------------------------------------

    def _client(self) -> HttpClient:
        if self._rest is None:
            base = str(self.config.options.get("rest_url", self.rest_url))
            self._rest = self.http(base, rate=10, capacity=30)
        return self._rest

    def rank_key(self, instrument: Instrument) -> float:
        """24 hour quote turnover."""
        return self._volumes.get(instrument.symbol, 0.0)

    def parse_instrument(self, raw: dict[str, Any]) -> Instrument | None:
        """Turn one ``instruments-info`` entry into an ``Instrument`` or None to skip it."""
        raise NotImplementedError

    async def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        reply = await self._client().get_json(path, params)
        if not isinstance(reply, dict) or reply.get("retCode") != 0:
            code = reply.get("retCode") if isinstance(reply, dict) else None
            msg = reply.get("retMsg") if isinstance(reply, dict) else reply
            if code == 10006:
                raise RateLimitedError(self.venue_id, None, f"Bybit rate limit: {msg}")
            raise VenueError(self.venue_id, f"{path} failed: retCode={code} {msg}")
        result: dict[str, Any] = reply["result"]
        return result

    async def load_instruments(self) -> list[Instrument]:
        """Page through ``instruments-info`` and load 24 hour turnover from ``tickers``."""
        raws: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(20):
            params: dict[str, Any] = {"category": self.category, "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            result = await self._get("/v5/market/instruments-info", params)
            raws.extend(result["list"])
            cursor = result.get("nextPageCursor") or ""
            if not cursor:
                break
        instruments = [i for raw in raws if (i := self.parse_instrument(raw)) is not None]
        try:
            tickers = await self._get("/v5/market/tickers", {"category": self.category})
            self._volumes = {t["symbol"]: float(t.get("turnover24h") or 0) for t in tickers["list"]}
        except RateLimitedError:
            raise
        except VenueError as exc:
            self.log.warning("ticker_volume_unavailable", error=str(exc))
        return instruments

    # -- streaming ----------------------------------------------------------------

    def topics(self, symbol: str) -> list[str]:
        """Topics to subscribe for one symbol."""
        topics = [f"orderbook.{self.book_depth}.{symbol}"]
        if self.with_tickers:
            topics.append(f"tickers.{symbol}")
        return topics

    def _prepare(self, symbols: list[str]) -> None:
        """Create books and socket shards for ``symbols``."""
        self._books = {s: BybitBook(L2Book(self.venue_id, s), self.book_depth) for s in symbols}
        self._unsynced = set(symbols)
        self._shards = [
            _Shard(symbols=symbols[i : i + SYMBOLS_PER_SOCKET]) for i in range(0, len(symbols), SYMBOLS_PER_SOCKET)
        ]

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run one socket per ``SYMBOLS_PER_SOCKET`` instruments, forever."""
        self._prepare([i.symbol for i in instruments])
        if not self._shards:
            await asyncio.Event().wait()
        await asyncio.gather(*(self._run_shard(n, shard) for n, shard in enumerate(self._shards)))

    async def _run_shard(self, index: int, shard: _Shard) -> None:
        url = str(self.config.options.get("ws_url", self.ws_url))

        async def on_open(ws: ResilientWebSocket) -> None:
            await self._on_open(shard, ws)

        async def on_message(message: Message, recv_ts_ns: int) -> None:
            await self.handle_message(shard, message, recv_ts_ns)

        shard.ws = ResilientWebSocket(
            f"{self.venue_id}-{index}",
            url,
            on_open=on_open,
            on_message=on_message,
            settings=WsSettings(
                ping_interval_s=None, ping_timeout_s=None, app_ping_interval_s=20.0, app_ping_payload={"op": "ping"}
            ),
            now_ns=self.now_ns,
        )
        await shard.ws.run()

    async def _on_open(self, shard: _Shard, ws: ResilientWebSocket) -> None:
        """Reset every book on the shard and subscribe from scratch."""
        for symbol in shard.symbols:
            self._books[symbol].reset()
            self._unsynced.add(symbol)
        shard.tickers.clear()
        shard.last_funding.clear()
        self.set_state(VenueState.SYNCING, f"{len(shard.symbols)} symbols resyncing")
        topics = [t for s in shard.symbols for t in self.topics(s)]
        for i in range(0, len(topics), SUBSCRIBE_BATCH):
            await ws.send({"op": "subscribe", "args": topics[i : i + SUBSCRIBE_BATCH]})

    async def handle_message(self, shard: _Shard, message: Message, recv_ts_ns: int) -> None:
        """Process one WebSocket frame."""
        self.record_raw("stream", message, recv_ts_ns)
        try:
            msg = msgspec.json.decode(message)
            topic = msg.get("topic") if isinstance(msg, dict) else None
        except msgspec.DecodeError:
            self.log.warning("unparseable_message")
            return
        if topic is None:
            self._on_control(msg)
            return
        try:
            if topic.startswith("orderbook."):
                await self._on_book(shard, msg, recv_ts_ns)
            elif topic.startswith("tickers."):
                self._on_ticker(shard, msg, recv_ts_ns)
        except (KeyError, ValueError, ArithmeticError, TypeError, IndexError) as exc:
            symbol = topic.rsplit(".", 1)[-1]
            self.log.warning("bad_message", topic=topic, error=str(exc))
            if topic.startswith("orderbook.") and symbol in self._books:
                await self._resync(shard, symbol, "unparseable orderbook message")

    def _on_control(self, msg: Any) -> None:
        if isinstance(msg, dict) and msg.get("success") is False:
            self.log.error("subscription_rejected", reply=str(msg)[:300])
            self.set_state(VenueState.DEGRADED, f"venue rejected request: {msg.get('ret_msg')}")

    async def _on_book(self, shard: _Shard, msg: dict[str, Any], recv_ts_ns: int) -> None:
        data = msg["data"]
        symbol = data["s"]
        state = self._books.get(symbol)
        if state is None:
            return
        ts_ms = msg.get("cts", msg.get("ts"))
        exchange_ts = int(ts_ms) * NS_PER_MS if ts_ms is not None else None
        result = state.apply(msg["type"], data, exchange_ts)
        if result is BookResult.GAP:
            await self._resync(shard, symbol, "update id gap or crossed book")
            return
        if result is BookResult.IGNORED:
            return
        if self.publish_book(state.book, recv_ts_ns):
            if symbol in self._unsynced:
                self._unsynced.discard(symbol)
            if not self._unsynced:
                self.mark_healthy()

    async def _resync(self, shard: _Shard, symbol: str, reason: str) -> None:
        """Stop publishing ``symbol`` and ask Bybit for a fresh snapshot."""
        self.gap_count += 1
        self._books[symbol].reset()
        self._unsynced.add(symbol)
        self.log.warning("book_resync", symbol=symbol, reason=reason, total=self.gap_count)
        self.set_state(VenueState.DEGRADED, f"{reason} on {symbol}, resyncing")
        topic = f"orderbook.{self.book_depth}.{symbol}"
        if shard.ws is not None:
            await shard.ws.send({"op": "unsubscribe", "args": [topic]})
            await shard.ws.send({"op": "subscribe", "args": [topic]})

    def _on_ticker(self, shard: _Shard, msg: dict[str, Any], recv_ts_ns: int) -> None:
        """Hook for ticker topics. Only the linear connector uses them."""


class BybitSpotConnector(_BybitBase):
    """Bybit spot markets."""

    venue_id = "bybit"
    display_name = "Bybit"
    category = "spot"
    ws_url = "wss://stream.bybit.com/v5/public/spot"

    def parse_instrument(self, raw: dict[str, Any]) -> Instrument | None:
        """Parse one spot symbol."""
        lot = raw.get("lotSizeFilter") or {}
        price = raw.get("priceFilter") or {}
        if "tickSize" not in price or "basePrecision" not in lot:
            return None
        return Instrument(
            venue=self.venue_id,
            symbol=raw["symbol"],
            kind=InstrumentKind.SPOT,
            asset_class=AssetClass.CRYPTO,
            base=canonical_asset(raw["baseCoin"]),
            quote=canonical_asset(raw["quoteCoin"]),
            tick_size=Decimal(price["tickSize"]),
            lot_size=Decimal(lot["basePrecision"]),
            min_qty=Decimal(lot.get("minOrderQty", "0")),
            min_notional=Decimal(lot.get("minOrderAmt", "0")),
            active=raw.get("status") == "Trading",
        )


class BybitLinearConnector(_BybitBase):
    """Bybit USDT/USDC linear perpetuals with funding from ``tickers``."""

    venue_id = "bybit_linear"
    display_name = "Bybit Linear"
    category = "linear"
    ws_url = "wss://stream.bybit.com/v5/public/linear"
    with_tickers = True

    def parse_instrument(self, raw: dict[str, Any]) -> Instrument | None:
        """Parse one linear perpetual. Dated futures are skipped."""
        if raw.get("contractType") != "LinearPerpetual":
            return None
        lot = raw.get("lotSizeFilter") or {}
        price = raw.get("priceFilter") or {}
        if "tickSize" not in price or "qtyStep" not in lot:
            return None
        minutes = int(raw.get("fundingInterval") or 0)
        if minutes > 0:
            self._funding_interval_s[raw["symbol"]] = minutes * 60
        return Instrument(
            venue=self.venue_id,
            symbol=raw["symbol"],
            kind=InstrumentKind.PERPETUAL,
            asset_class=AssetClass.CRYPTO,
            base=canonical_asset(raw["baseCoin"]),
            quote=canonical_asset(raw["quoteCoin"]),
            settle=canonical_asset(raw.get("settleCoin") or raw["quoteCoin"]),
            tick_size=Decimal(price["tickSize"]),
            lot_size=Decimal(lot["qtyStep"]),
            min_qty=Decimal(lot.get("minOrderQty", "0")),
            min_notional=Decimal(lot.get("minNotionalValue", "0")),
            contract_size=ONE,
            is_inverse=False,
            active=raw.get("status") == "Trading",
        )

    def _on_ticker(self, shard: _Shard, msg: dict[str, Any], recv_ts_ns: int) -> None:
        """Merge a ticker snapshot or delta and publish funding when it is complete and due."""
        data = msg["data"]
        symbol = data["symbol"]
        if symbol not in self._books:
            return
        merged = shard.tickers.setdefault(symbol, {})
        if msg.get("type") == "snapshot":
            merged.clear()
        merged.update({k: v for k, v in data.items() if v not in (None, "")})
        update = self.build_funding(symbol, merged, recv_ts_ns)
        if update is None:
            return
        last = shard.last_funding.get(symbol)
        if last is not None and last[1] == update.rate and recv_ts_ns - last[0] < FUNDING_PUBLISH_MIN_GAP_NS:
            return
        shard.last_funding[symbol] = (recv_ts_ns, update.rate)
        self.publish_funding(update)

    def build_funding(self, symbol: str, merged: dict[str, Any], recv_ts_ns: int) -> FundingUpdate | None:
        """Build a ``FundingUpdate`` from merged ticker state, or None while fields are missing."""
        if "fundingRate" not in merged:
            return None
        try:
            next_ms = int(merged.get("nextFundingTime", 0))
            return FundingUpdate(
                venue=self.venue_id,
                symbol=symbol,
                rate=Decimal(str(merged["fundingRate"])),
                interval_s=self._funding_interval_s.get(symbol, DEFAULT_FUNDING_INTERVAL_S),
                recv_ts_ns=recv_ts_ns,
                next_funding_ns=next_ms * NS_PER_MS if next_ms > 0 else None,
                mark_price=Decimal(str(merged["markPrice"])) if "markPrice" in merged else None,
                index_price=Decimal(str(merged["indexPrice"])) if "indexPrice" in merged else None,
            )
        except (ValueError, ArithmeticError):
            self.log.warning("bad_ticker", symbol=symbol)
            return None


__all__ = ["BookResult", "BybitBook", "BybitLinearConnector", "BybitSpotConnector"]
