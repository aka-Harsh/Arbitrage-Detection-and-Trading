"""Binance spot and USDⓈ-M perpetual connectors.

Both products use the diff-depth stream (``<symbol>@depth@100ms``) together with
a REST snapshot, following Binance's documented "How to manage a local order
book correctly" procedure:

1. Open the stream and buffer events.
2. Fetch ``/depth?limit=1000``.
3. Drop buffered events that are older than the snapshot.
4. The first applied event must bridge the snapshot id; every later event must
   continue directly from the previous one (``U == prev_u + 1`` on spot,
   ``pu == prev_u`` on futures).

Any violation stops publishing for that symbol, degrades the venue and
restarts the procedure for it. Connections are dropped by Binance after 24 h,
so sessions are refreshed proactively after 23 h.

Docs: https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams
and https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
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
BOOK_CAP = 1000
"""Levels kept per side. Equal to the snapshot depth, so far levels never linger."""
MAX_BUFFERED_EVENTS = 5000
SNAPSHOT_CONCURRENCY = 3
SYMBOLS_PER_SOCKET = 100
"""Two streams per futures symbol, so at most 200 streams on a connection (limit is 1024)."""
DEFAULT_FUNDING_INTERVAL_S = 8 * 3600


class EventResult(StrEnum):
    """Outcome of feeding one depth event to :class:`DepthSync`."""

    APPLIED = "applied"
    BUFFERED = "buffered"
    DROPPED = "dropped"
    GAP = "gap"


class SnapshotResult(StrEnum):
    """Outcome of applying a REST snapshot to :class:`DepthSync`."""

    OK = "ok"
    STALE = "stale"
    GAP = "gap"


@dataclass(frozen=True, slots=True)
class DepthEvent:
    """One parsed ``depthUpdate`` message."""

    first_id: int
    last_id: int
    prev_id: int | None
    bids: list[tuple[Decimal, Decimal]]
    asks: list[tuple[Decimal, Decimal]]
    exchange_ts_ns: int | None


def parse_depth_event(data: dict[str, Any]) -> DepthEvent:
    """Parse the ``data`` object of a ``depthUpdate`` event (spot or futures)."""
    ts_ms = data.get("T", data.get("E"))
    pu = data.get("pu")
    return DepthEvent(
        first_id=int(data["U"]),
        last_id=int(data["u"]),
        prev_id=int(pu) if pu is not None else None,
        bids=parse_decimal_pairs(data["b"]),
        asks=parse_decimal_pairs(data["a"]),
        exchange_ts_ns=int(ts_ms) * NS_PER_MS if ts_ms is not None else None,
    )


class DepthSync:
    """Per-symbol state machine for Binance's snapshot plus diff procedure.

    The class never does I/O. The connector feeds it stream events and the REST
    snapshot; it answers whether the book may be published.
    """

    def __init__(self, book: L2Book, *, futures: bool) -> None:
        self.book = book
        self.futures = futures
        self.synced = False
        self.buffer: list[DepthEvent] = []
        self.last_id = 0
        self._first = False

    def reset(self) -> None:
        """Forget everything and start buffering again."""
        self.book.clear()
        self.synced = False
        self.buffer = []
        self.last_id = 0
        self._first = False

    def on_event(self, event: DepthEvent) -> EventResult:
        """Feed a stream event. Buffers until a snapshot is applied."""
        if not self.synced:
            if len(self.buffer) >= MAX_BUFFERED_EVENTS:
                # The snapshot is taking far too long; it will be seen as stale and refetched.
                self.buffer.clear()
            self.buffer.append(event)
            return EventResult.BUFFERED
        result = self._apply(event)
        if result is EventResult.GAP:
            self.reset()
        return result

    def on_snapshot(
        self,
        last_update_id: int,
        bids: list[tuple[Decimal, Decimal]],
        asks: list[tuple[Decimal, Decimal]],
    ) -> SnapshotResult:
        """Apply a REST snapshot, then replay the buffered events on top of it."""
        if self.buffer and self.buffer[0].first_id > last_update_id + (0 if self.futures else 1):
            return SnapshotResult.STALE  # even the oldest buffered event starts after the snapshot
        self.book.apply_snapshot(bids, asks, seq=last_update_id)
        self.last_id = last_update_id
        self._first = True
        self.synced = True
        pending, self.buffer = self.buffer, []
        for event in pending:
            if self._apply(event) is EventResult.GAP:
                self.reset()
                return SnapshotResult.GAP
        return SnapshotResult.OK

    def _apply(self, event: DepthEvent) -> EventResult:
        if self._first:
            stale = event.last_id < self.last_id if self.futures else event.last_id <= self.last_id
            if stale:
                return EventResult.DROPPED
            if self.futures:
                bridges = event.first_id <= self.last_id <= event.last_id
            else:
                bridges = event.first_id <= self.last_id + 1 <= event.last_id
            if not bridges:
                return EventResult.GAP
        elif self.futures:
            if event.prev_id != self.last_id:
                return EventResult.GAP
        elif event.first_id != self.last_id + 1:
            return EventResult.GAP
        self._first = False
        self.book.apply_deltas(event.bids, event.asks, seq=event.last_id, exchange_ts_ns=event.exchange_ts_ns)
        self.book.truncate(BOOK_CAP)
        self.last_id = event.last_id
        return EventResult.APPLIED


@dataclass
class _Shard:
    """One WebSocket connection and the symbols it carries."""

    symbols: list[str]
    base_url: str
    streams: Callable[[str], list[str]]
    depth: bool = True
    """False for a funding-only socket, which needs no snapshots."""
    generation: int = 0
    tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    ws: ResilientWebSocket | None = None


class _BinanceBase(VenueConnector):
    """Shared logic for the spot and USDⓈ-M connectors."""

    asset_class = AssetClass.CRYPTO
    requires_credentials = False

    futures: ClassVar[bool]
    rest_url: ClassVar[str]
    ws_url: ClassVar[str]
    """Base URL of the socket carrying depth streams."""
    mark_ws_url: ClassVar[str | None] = None
    """Base URL of the socket carrying ``markPrice`` streams (futures only)."""
    exchange_info_path: ClassVar[str]
    ticker_path: ClassVar[str]
    depth_path: ClassVar[str]
    depth_weight: ClassVar[float]
    rest_rate: ClassVar[float]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._rest: HttpClient | None = None
        self._volumes: dict[str, float] = {}
        self._books: dict[str, L2Book] = {}
        self._syncs: dict[str, DepthSync] = {}
        self._unsynced: set[str] = set()
        self._shards: list[_Shard] = []
        self._snapshot_gate = asyncio.Semaphore(SNAPSHOT_CONCURRENCY)
        self.gap_count = 0

    # -- REST ---------------------------------------------------------------------

    def _client(self) -> HttpClient:
        if self._rest is None:
            base = str(self.config.options.get("rest_url", self.rest_url))
            self._rest = self.http(base, rate=self.rest_rate, capacity=self.rest_rate * 5)
        return self._rest

    def rank_key(self, instrument: Instrument) -> float:
        """24 hour quote volume."""
        return self._volumes.get(instrument.symbol, 0.0)

    def parse_instrument(self, raw: dict[str, Any]) -> Instrument | None:
        """Turn one ``exchangeInfo`` symbol into an ``Instrument`` or None to skip it."""
        raise NotImplementedError

    async def load_instruments(self) -> list[Instrument]:
        """Fetch ``exchangeInfo`` and 24 hour volumes."""
        client = self._client()
        info = await client.get_json(self.exchange_info_path)
        instruments = [i for raw in info["symbols"] if (i := self.parse_instrument(raw)) is not None]
        try:
            tickers = await client.get_json(self.ticker_path)
            self._volumes = {t["symbol"]: float(t["quoteVolume"]) for t in tickers}
        except RateLimitedError:
            raise
        except VenueError as exc:
            self.log.warning("ticker_volume_unavailable", error=str(exc))
        await self._after_instruments()
        return instruments

    async def _after_instruments(self) -> None:
        """Hook for extra reference data loaded together with the instruments."""

    # -- streaming ----------------------------------------------------------------

    def stream_names(self, symbol: str) -> list[str]:
        """Depth stream (lower case) for one symbol."""
        return [f"{symbol.lower()}@depth@100ms"]

    def mark_stream_names(self, symbol: str) -> list[str]:
        """Funding stream names for one symbol. Empty on spot."""
        return []

    def _prepare(self, symbols: list[str]) -> None:
        """Create books, sync state machines and the socket shards for ``symbols``."""
        self._books = {s: L2Book(self.venue_id, s) for s in symbols}
        self._syncs = {s: DepthSync(self._books[s], futures=self.futures) for s in symbols}
        self._unsynced = set(symbols)
        depth_url = str(self.config.options.get("ws_url", self.ws_url))
        mark_url = str(self.config.options.get("mark_ws_url", self.mark_ws_url or ""))
        n = SYMBOLS_PER_SOCKET
        chunks = [symbols[i : i + n] for i in range(0, len(symbols), n)]
        self._shards = [_Shard(c, depth_url, self.stream_names) for c in chunks]
        if mark_url:
            self._shards += [_Shard(c, mark_url, self.mark_stream_names, depth=False) for c in chunks]

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run one socket per ``SYMBOLS_PER_SOCKET`` instruments, forever."""
        self._prepare([i.symbol for i in instruments])
        if not self._shards:
            await asyncio.Event().wait()
        await asyncio.gather(*(self._run_shard(n, shard) for n, shard in enumerate(self._shards)))

    async def _run_shard(self, index: int, shard: _Shard) -> None:
        streams = "/".join(name for s in shard.symbols for name in shard.streams(s))
        url = f"{shard.base_url}/stream?streams={streams}"

        async def on_open(_: ResilientWebSocket) -> None:
            await self._on_open(shard)

        async def on_message(message: Message, recv_ts_ns: int) -> None:
            await self.handle_message(shard, message, recv_ts_ns)

        ws = ResilientWebSocket(
            f"{self.venue_id}-{index}",
            url,
            on_open=on_open,
            on_message=on_message,
            settings=WsSettings(max_session_s=23 * 3600.0),
            now_ns=self.now_ns,
        )
        shard.ws = ws
        try:
            await ws.run()
        finally:
            self._cancel_tasks(shard)

    def _cancel_tasks(self, shard: _Shard) -> None:
        for task in shard.tasks.values():
            task.cancel()
        shard.tasks.clear()

    async def _on_open(self, shard: _Shard) -> None:
        """A (re)connection is up: drop all state and resync every symbol from scratch."""
        self._cancel_tasks(shard)
        shard.generation += 1
        if not shard.depth:
            return
        for symbol in shard.symbols:
            self._syncs[symbol].reset()
            self._unsynced.add(symbol)
            self._start_sync(shard, symbol)
        self.set_state(VenueState.SYNCING, f"{len(shard.symbols)} symbols resyncing")

    def _start_sync(self, shard: _Shard, symbol: str) -> None:
        old = shard.tasks.pop(symbol, None)
        if old is not None:
            old.cancel()
        shard.tasks[symbol] = asyncio.create_task(self._snapshot_loop(shard, symbol, shard.generation))

    async def _snapshot_loop(self, shard: _Shard, symbol: str, generation: int) -> None:
        """Fetch snapshots until one applies cleanly on top of the buffered events."""
        sync = self._syncs[symbol]
        while shard.generation == generation:
            try:
                async with self._snapshot_gate:
                    data = await self._client().get_json(
                        self.depth_path, {"symbol": symbol, "limit": 1000}, weight=self.depth_weight
                    )
                if shard.generation != generation:
                    return
                result = sync.on_snapshot(
                    int(data["lastUpdateId"]), parse_decimal_pairs(data["bids"]), parse_decimal_pairs(data["asks"])
                )
            except asyncio.CancelledError:
                raise
            except RateLimitedError as exc:
                self.set_state(VenueState.RATE_LIMITED, str(exc))
                await self.ctx.clock.sleep(exc.retry_after_s or 30.0)
                continue
            except Exception as exc:
                self.log.warning("snapshot_failed", symbol=symbol, error=str(exc))
                self.set_state(VenueState.DEGRADED, f"snapshot failed for {symbol}: {exc}")
                await self.ctx.clock.sleep(2.0)
                continue
            if result is SnapshotResult.OK:
                self._unsynced.discard(symbol)
                self.publish_book(self._books[symbol], self.now_ns())
                if not self._unsynced:
                    self.mark_healthy()
                return
            self.log.info("snapshot_retry", symbol=symbol, reason=result.value)
            await self.ctx.clock.sleep(0.2)

    async def handle_message(self, shard: _Shard, message: Message, recv_ts_ns: int) -> None:
        """Process one combined-stream frame."""
        self.record_raw("stream", message, recv_ts_ns)
        try:
            frame = msgspec.json.decode(message)
            data = frame["data"]
            event_type = data["e"]
        except (msgspec.DecodeError, KeyError, TypeError):
            self.log.warning("unparseable_message")
            return
        if event_type == "depthUpdate":
            self._on_depth(shard, data, recv_ts_ns)
        else:
            self.on_other_event(event_type, data, recv_ts_ns)

    def _on_depth(self, shard: _Shard, data: dict[str, Any], recv_ts_ns: int) -> None:
        symbol = data["s"]
        sync = self._syncs.get(symbol)
        if sync is None:
            return
        try:
            event = parse_depth_event(data)
        except (KeyError, ValueError, ArithmeticError) as exc:
            self.log.warning("bad_depth_event", symbol=symbol, error=str(exc))
            self._resync(shard, symbol, "unparseable depth event")
            return
        result = sync.on_event(event)
        if result is EventResult.GAP:
            self._resync(shard, symbol, "sequence gap")
        elif result is EventResult.APPLIED:
            self.publish_book(sync.book, recv_ts_ns)

    def _resync(self, shard: _Shard, symbol: str, reason: str) -> None:
        self.gap_count += 1
        self._syncs[symbol].reset()
        self._unsynced.add(symbol)
        self.log.warning("book_resync", symbol=symbol, reason=reason, total=self.gap_count)
        self.set_state(VenueState.DEGRADED, f"{reason} on {symbol}, resyncing")
        self._start_sync(shard, symbol)

    def on_other_event(self, event_type: str, data: dict[str, Any], recv_ts_ns: int) -> None:
        """Handle non-depth events. Overridden by the futures connector."""


class BinanceSpotConnector(_BinanceBase):
    """Binance spot markets."""

    venue_id = "binance"
    display_name = "Binance"
    docs_url = "https://developers.binance.com/docs/binance-spot-api-docs"

    futures = False
    rest_url = "https://api.binance.com"
    ws_url = "wss://stream.binance.com:9443"
    exchange_info_path = "/api/v3/exchangeInfo"
    ticker_path = "/api/v3/ticker/24hr"
    depth_path = "/api/v3/depth"
    depth_weight = 50.0
    rest_rate = 50.0

    def parse_instrument(self, raw: dict[str, Any]) -> Instrument | None:
        """Parse one spot symbol with its PRICE_FILTER, LOT_SIZE and NOTIONAL rules."""
        filters = {f["filterType"]: f for f in raw.get("filters", [])}
        price, lot = filters.get("PRICE_FILTER"), filters.get("LOT_SIZE")
        if price is None or lot is None:
            return None
        notional = filters.get("NOTIONAL") or filters.get("MIN_NOTIONAL") or {}
        return Instrument(
            venue=self.venue_id,
            symbol=raw["symbol"],
            kind=InstrumentKind.SPOT,
            asset_class=AssetClass.CRYPTO,
            base=canonical_asset(raw["baseAsset"]),
            quote=canonical_asset(raw["quoteAsset"]),
            tick_size=Decimal(price["tickSize"]),
            lot_size=Decimal(lot["stepSize"]),
            min_qty=Decimal(lot["minQty"]),
            min_notional=Decimal(notional.get("minNotional", "0")),
            active=raw.get("status") == "TRADING" and bool(raw.get("isSpotTradingAllowed", True)),
        )


class BinanceUsdmConnector(_BinanceBase):
    """Binance USDⓈ-M perpetual futures, with funding from the ``markPrice`` stream."""

    venue_id = "binance_usdm"
    display_name = "Binance USDⓈ-M Futures"
    docs_url = "https://developers.binance.com/docs/derivatives/usds-margined-futures"

    futures = True
    rest_url = "https://fapi.binance.com"
    ws_url = "wss://fstream.binance.com/public"
    mark_ws_url = "wss://fstream.binance.com/market"
    exchange_info_path = "/fapi/v1/exchangeInfo"
    ticker_path = "/fapi/v1/ticker/24hr"
    depth_path = "/fapi/v1/depth"
    depth_weight = 20.0
    rest_rate = 20.0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._funding_interval_s: dict[str, int] = {}

    def parse_instrument(self, raw: dict[str, Any]) -> Instrument | None:
        """Parse one perpetual contract. Dated futures and TradFi contracts are skipped."""
        if raw.get("contractType") != "PERPETUAL":
            return None
        filters = {f["filterType"]: f for f in raw.get("filters", [])}
        price, lot = filters.get("PRICE_FILTER"), filters.get("LOT_SIZE")
        if price is None or lot is None:
            return None
        notional = filters.get("MIN_NOTIONAL") or {}
        return Instrument(
            venue=self.venue_id,
            symbol=raw["symbol"],
            kind=InstrumentKind.PERPETUAL,
            asset_class=AssetClass.CRYPTO,
            base=canonical_asset(raw["baseAsset"]),
            quote=canonical_asset(raw["quoteAsset"]),
            settle=canonical_asset(raw.get("marginAsset", raw["quoteAsset"])),
            tick_size=Decimal(price["tickSize"]),
            lot_size=Decimal(lot["stepSize"]),
            min_qty=Decimal(lot["minQty"]),
            min_notional=Decimal(notional.get("notional", "0")),
            contract_size=ONE,
            is_inverse=False,
            active=raw.get("status") == "TRADING",
        )

    async def _after_instruments(self) -> None:
        """Symbols that do not settle every 8 hours are listed in ``fundingInfo``."""
        try:
            info = await self._client().get_json("/fapi/v1/fundingInfo")
        except RateLimitedError:
            raise
        except VenueError as exc:
            self.log.warning("funding_info_unavailable", error=str(exc))
            return
        self._funding_interval_s = {x["symbol"]: int(x["fundingIntervalHours"]) * 3600 for x in info}

    def mark_stream_names(self, symbol: str) -> list[str]:
        """The mark price stream carries funding. It lives on a separate socket since 2026."""
        return [f"{symbol.lower()}@markPrice"]

    def on_other_event(self, event_type: str, data: dict[str, Any], recv_ts_ns: int) -> None:
        """Publish funding from ``markPriceUpdate``."""
        if event_type != "markPriceUpdate":
            return
        update = self.parse_mark_price(data, recv_ts_ns)
        if update is not None:
            self.publish_funding(update)

    def parse_mark_price(self, data: dict[str, Any], recv_ts_ns: int) -> FundingUpdate | None:
        """Convert a ``markPriceUpdate`` payload. Returns None when it carries no funding rate."""
        symbol = data.get("s")
        rate = data.get("r")
        if symbol not in self._syncs or rate in (None, ""):
            return None
        try:
            next_ms = int(data["T"])
            return FundingUpdate(
                venue=self.venue_id,
                symbol=symbol,
                rate=Decimal(str(rate)),
                interval_s=self._funding_interval_s.get(symbol, DEFAULT_FUNDING_INTERVAL_S),
                recv_ts_ns=recv_ts_ns,
                next_funding_ns=next_ms * NS_PER_MS if next_ms > 0 else None,
                mark_price=Decimal(str(data["p"])),
                index_price=Decimal(str(data["i"])),
            )
        except (KeyError, ValueError, ArithmeticError):
            self.log.warning("bad_mark_price", symbol=symbol)
            return None


__all__ = [
    "BinanceSpotConnector",
    "BinanceUsdmConnector",
    "DepthEvent",
    "DepthSync",
    "EventResult",
    "SnapshotResult",
    "parse_depth_event",
]
