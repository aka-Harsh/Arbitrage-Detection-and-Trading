"""OKX spot and USDT-margined swap connectors.

Order books use the public ``books`` channel (400 levels, 100 ms). Integrity is
enforced in two layers:

* **Sequence chain** (always): ``prevSeqId`` of every update must equal the
  ``seqId`` of the previous message. A break, or a maintenance reset (``seqId``
  smaller than ``prevSeqId``), stops publishing for the symbol and resubscribes
  its channel, which makes OKX send a fresh snapshot.
* **CRC32 checksum** (when present): the checksum covers the top 25 bid and ask
  levels, built from the original price and size strings as
  ``bid1px:bid1sz:ask1px:ask1sz:...``. OKX has deprecated it on ``books`` and
  now sends a constant ``0`` there (documented: "must no longer be used for
  integrity verification"). The connector therefore verifies the checksum only
  when it is non-zero, so it keeps working if OKX re-enables it, and treats
  ``0`` as "not provided". The raw strings are kept next to the ``L2Book`` for
  this purpose.

Swaps also subscribe to ``funding-rate`` (rate, next settlement), ``mark-price``
and ``index-tickers``. Swap book sizes are in contracts; ``Instrument.contract_size``
holds the base-asset value of one contract (``ctVal * ctMult``).

Docs: https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-order-book-channel
"""

from __future__ import annotations

import asyncio
import zlib
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any, ClassVar

import msgspec

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.core.models import FundingUpdate, Instrument
from arbiter.core.numeric import ZERO
from arbiter.mapping.assets import canonical_asset
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import VenueConnector
from arbiter.venues.http import HttpClient
from arbiter.venues.ws import Message, ResilientWebSocket, WsSettings

NS_PER_MS = 1_000_000
BOOK_CAP = 400
"""OKX maintains 400 levels per side on the ``books`` channel."""
CHECKSUM_LEVELS = 25
SUBSCRIBE_BATCH = 20
SUBSCRIBE_PAUSE_S = 0.4
"""OKX allows 3 requests per second per connection."""
DEFAULT_FUNDING_INTERVAL_S = 8 * 3600
RECONNECT_NOTICE_CODES = frozenset({"64008"})


class BookResult(StrEnum):
    """Outcome of feeding one ``books`` message to :class:`OkxBook`."""

    SNAPSHOT = "snapshot"
    UPDATE = "update"
    IGNORED = "ignored"
    SEQUENCE_GAP = "sequence_gap"
    CHECKSUM_MISMATCH = "checksum_mismatch"
    CROSSED = "crossed"


def crc32_signed(text: str) -> int:
    """CRC32 of ``text`` as the signed 32-bit integer OKX reports."""
    value = zlib.crc32(text.encode())
    return value - (1 << 32) if value >= (1 << 31) else value


class OkxBook:
    """One symbol's book plus the raw strings needed to verify OKX's checksum."""

    def __init__(self, book: L2Book) -> None:
        self.book = book
        self.synced = False
        self.seq_id: int | None = None
        self._raw_bids: dict[Decimal, tuple[str, str]] = {}
        self._raw_asks: dict[Decimal, tuple[str, str]] = {}

    def reset(self) -> None:
        """Drop all state and ignore updates until the next snapshot."""
        self.book.clear()
        self._raw_bids.clear()
        self._raw_asks.clear()
        self.synced = False
        self.seq_id = None

    def checksum(self) -> int:
        """Checksum of the current top 25 levels, in OKX's format."""
        bids = self.book.top_bids(CHECKSUM_LEVELS)
        asks = self.book.top_asks(CHECKSUM_LEVELS)
        parts: list[str] = []
        for i in range(max(len(bids), len(asks))):
            if i < len(bids):
                parts.extend(self._raw_bids[bids[i][0]])
            if i < len(asks):
                parts.extend(self._raw_asks[asks[i][0]])
        return crc32_signed(":".join(parts))

    def apply(self, action: str, entry: dict[str, Any]) -> BookResult:
        """Apply one ``data`` entry of a ``books`` message and verify it."""
        seq_id = int(entry["seqId"])
        if action == "snapshot":
            self.reset()
            self._load(entry)
            self.synced = True
        elif action == "update":
            if not self.synced:
                return BookResult.IGNORED
            prev_seq_id = int(entry["prevSeqId"])
            if prev_seq_id != self.seq_id or seq_id < prev_seq_id:
                # Broken chain, or OKX reset its sequence after maintenance: take a fresh snapshot.
                self.reset()
                return BookResult.SEQUENCE_GAP
            self._load(entry)
        else:
            return BookResult.IGNORED
        self.seq_id = seq_id
        self.book.seq = seq_id
        ts = entry.get("ts")
        self.book.exchange_ts_ns = int(ts) * NS_PER_MS if ts else None
        self._truncate()
        expected = int(entry.get("checksum") or 0)
        if expected != 0 and expected != self.checksum():
            self.reset()
            return BookResult.CHECKSUM_MISMATCH
        if self.book.is_crossed():
            self.reset()
            return BookResult.CROSSED
        return BookResult.SNAPSHOT if action == "snapshot" else BookResult.UPDATE

    def _load(self, entry: dict[str, Any]) -> None:
        for levels, raw, is_bid in ((entry["bids"], self._raw_bids, True), (entry["asks"], self._raw_asks, False)):
            side = self.book.bids if is_bid else self.book.asks
            for level in levels:
                price_s, size_s = str(level[0]), str(level[1])
                price, size = Decimal(price_s), Decimal(size_s)
                if size > ZERO:
                    side[price] = size
                    raw[price] = (price_s, size_s)
                else:
                    side.pop(price, None)
                    raw.pop(price, None)

    def _truncate(self) -> None:
        if len(self.book.bids) > BOOK_CAP or len(self.book.asks) > BOOK_CAP:
            self.book.truncate(BOOK_CAP)
            for raw, side in ((self._raw_bids, self.book.bids), (self._raw_asks, self.book.asks)):
                for price in [p for p in raw if p not in side]:
                    del raw[price]


@dataclass
class _Shard:
    symbols: list[str]
    ws: ResilientWebSocket | None = None


class _OkxBase(VenueConnector):
    """Shared logic for the spot and swap connectors."""

    asset_class = AssetClass.CRYPTO
    requires_credentials = False
    docs_url = "https://www.okx.com/docs-v5/en/"

    inst_type: ClassVar[str]
    rest_url: ClassVar[str] = "https://www.okx.com"
    ws_url: ClassVar[str] = "wss://ws.okx.com:8443/ws/v5/public"
    symbols_per_socket: ClassVar[int] = 50

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._rest: HttpClient | None = None
        self._volumes: dict[str, float] = {}
        self._books: dict[str, OkxBook] = {}
        self._shards: list[_Shard] = []
        self._unsynced: set[str] = set()
        self.resync_count = 0
        self.checksum_failures = 0

    # -- REST ---------------------------------------------------------------------

    def _client(self) -> HttpClient:
        if self._rest is None:
            base = str(self.config.options.get("rest_url", self.rest_url))
            self._rest = self.http(base, rate=10, capacity=20)
        return self._rest

    def rank_key(self, instrument: Instrument) -> float:
        """24 hour volume in quote currency."""
        return self._volumes.get(instrument.symbol, 0.0)

    def parse_instrument(self, raw: dict[str, Any]) -> Instrument | None:
        """Turn one ``instruments`` entry into an ``Instrument`` or None to skip it."""
        raise NotImplementedError

    def quote_volume(self, ticker: dict[str, Any]) -> float:
        """24 hour volume in quote currency from a ``tickers`` entry."""
        raise NotImplementedError

    async def _get(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        reply = await self._client().get_json(path, params)
        if not isinstance(reply, dict) or reply.get("code") != "0":
            code = reply.get("code") if isinstance(reply, dict) else None
            msg = reply.get("msg") if isinstance(reply, dict) else reply
            if code in ("50011", "50061"):
                raise RateLimitedError(self.venue_id, None, f"OKX rate limit: {msg}")
            raise VenueError(self.venue_id, f"{path} failed: code={code} {msg}")
        data: list[dict[str, Any]] = reply["data"]
        return data

    async def load_instruments(self) -> list[Instrument]:
        """Fetch instruments and 24 hour volumes for this instrument type."""
        raws = await self._get("/api/v5/public/instruments", {"instType": self.inst_type})
        instruments = [i for raw in raws if (i := self.parse_instrument(raw)) is not None]
        try:
            tickers = await self._get("/api/v5/market/tickers", {"instType": self.inst_type})
            self._volumes = {t["instId"]: self.quote_volume(t) for t in tickers}
        except RateLimitedError:
            raise
        except (VenueError, KeyError, ValueError, ArithmeticError) as exc:
            self.log.warning("ticker_volume_unavailable", error=str(exc))
        return instruments

    # -- streaming ----------------------------------------------------------------

    def channels(self, symbol: str) -> list[dict[str, str]]:
        """Subscription arguments for one symbol."""
        return [{"channel": "books", "instId": symbol}]

    def _prepare(self, symbols: list[str]) -> None:
        """Create books and socket shards for ``symbols``."""
        self._books = {s: OkxBook(L2Book(self.venue_id, s)) for s in symbols}
        self._unsynced = set(symbols)
        n = self.symbols_per_socket
        self._shards = [_Shard(symbols=symbols[i : i + n]) for i in range(0, len(symbols), n)]

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run one socket per ``symbols_per_socket`` instruments, forever."""
        self._prepare([i.symbol for i in instruments])
        if not self._shards:
            await asyncio.Event().wait()
        await asyncio.gather(*(self._run_shard(i, shard) for i, shard in enumerate(self._shards)))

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
                ping_interval_s=None,
                ping_timeout_s=None,
                app_ping_interval_s=20.0,
                app_ping_payload="ping",
            ),
            now_ns=self.now_ns,
        )
        await shard.ws.run()

    async def _on_open(self, shard: _Shard, ws: ResilientWebSocket) -> None:
        """Reset every book on the shard and subscribe from scratch."""
        for symbol in shard.symbols:
            self._books[symbol].reset()
            self._unsynced.add(symbol)
        self.set_state(VenueState.SYNCING, f"{len(shard.symbols)} symbols resyncing")
        args: list[dict[str, str]] = []
        for symbol in shard.symbols:
            args.extend(a for a in self.channels(symbol) if a not in args)
        for i in range(0, len(args), SUBSCRIBE_BATCH):
            if i:
                await self.ctx.clock.sleep(SUBSCRIBE_PAUSE_S)
            await ws.send({"op": "subscribe", "args": args[i : i + SUBSCRIBE_BATCH]})

    async def handle_message(self, shard: _Shard, message: Message, recv_ts_ns: int) -> None:
        """Process one WebSocket frame."""
        if message == "pong":
            return
        self.record_raw("stream", message, recv_ts_ns)
        msg: Any = None
        try:
            msg = msgspec.json.decode(message)
            if not isinstance(msg, dict):
                return
            if "event" in msg:
                self._on_event(msg)
                return
            channel = msg["arg"]["channel"]
            if channel == "books":
                await self._on_books(shard, msg, recv_ts_ns)
            else:
                self.on_channel(channel, msg, recv_ts_ns)
        except (msgspec.DecodeError, KeyError, ValueError, ArithmeticError, TypeError, IndexError) as exc:
            self.log.warning("bad_message", error=str(exc))
            arg = msg.get("arg") if isinstance(msg, dict) else None
            symbol = arg.get("instId") if isinstance(arg, dict) else None
            if isinstance(arg, dict) and arg.get("channel") == "books" and symbol in self._books:
                await self._resync(shard, symbol, "unparseable books message")

    def _on_event(self, msg: dict[str, Any]) -> None:
        event = msg["event"]
        if event == "error":
            self.log.error("okx_error", code=msg.get("code"), msg=msg.get("msg"))
            self.set_state(VenueState.DEGRADED, f"OKX error {msg.get('code')}: {msg.get('msg')}")
        elif event == "notice" and msg.get("code") in RECONNECT_NOTICE_CODES:
            raise ConnectionError("OKX is about to close the connection for an upgrade")

    async def _on_books(self, shard: _Shard, msg: dict[str, Any], recv_ts_ns: int) -> None:
        symbol = msg["arg"]["instId"]
        state = self._books.get(symbol)
        if state is None:
            return
        for entry in msg["data"]:
            result = state.apply(msg["action"], entry)
            if result in (BookResult.SEQUENCE_GAP, BookResult.CHECKSUM_MISMATCH, BookResult.CROSSED):
                if result is BookResult.CHECKSUM_MISMATCH:
                    self.checksum_failures += 1
                await self._resync(shard, symbol, result.value.replace("_", " "))
                return
            if result is BookResult.IGNORED:
                return
            if self.publish_book(state.book, recv_ts_ns):
                self._unsynced.discard(symbol)
                if not self._unsynced:
                    self.mark_healthy()

    async def _resync(self, shard: _Shard, symbol: str, reason: str) -> None:
        """Stop publishing ``symbol`` and ask OKX for a fresh snapshot."""
        self.resync_count += 1
        self._books[symbol].reset()
        self._unsynced.add(symbol)
        self.log.warning(
            "book_resync",
            symbol=symbol,
            reason=reason,
            resyncs=self.resync_count,
            checksum_failures=self.checksum_failures,
        )
        self.set_state(VenueState.DEGRADED, f"{reason} on {symbol}, resyncing")
        if shard.ws is not None:
            arg = {"channel": "books", "instId": symbol}
            await shard.ws.send({"op": "unsubscribe", "args": [arg]})
            await shard.ws.send({"op": "subscribe", "args": [arg]})

    def on_channel(self, channel: str, msg: dict[str, Any], recv_ts_ns: int) -> None:
        """Handle channels other than ``books``. Overridden by the swap connector."""


class OkxSpotConnector(_OkxBase):
    """OKX spot markets."""

    venue_id = "okx"
    display_name = "OKX"
    inst_type = "SPOT"

    def parse_instrument(self, raw: dict[str, Any]) -> Instrument | None:
        """Parse one spot instrument."""
        if not raw.get("baseCcy") or not raw.get("quoteCcy"):
            return None
        return Instrument(
            venue=self.venue_id,
            symbol=raw["instId"],
            kind=InstrumentKind.SPOT,
            asset_class=AssetClass.CRYPTO,
            base=canonical_asset(raw["baseCcy"]),
            quote=canonical_asset(raw["quoteCcy"]),
            tick_size=Decimal(raw["tickSz"]),
            lot_size=Decimal(raw["lotSz"]),
            min_qty=Decimal(raw["minSz"]),
            active=raw.get("state") == "live",
        )

    def quote_volume(self, ticker: dict[str, Any]) -> float:
        """On spot, ``volCcy24h`` is quote currency volume."""
        return float(ticker["volCcy24h"])


class OkxSwapConnector(_OkxBase):
    """OKX linear (USDT/USDC) perpetual swaps with funding."""

    venue_id = "okx_swap"
    display_name = "OKX Swap"
    inst_type = "SWAP"
    symbols_per_socket = 25
    """Four channels per swap, so 100 channels per connection."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._index_id: dict[str, str] = {}
        self._mark: dict[str, Decimal] = {}
        self._index: dict[str, Decimal] = {}

    def parse_instrument(self, raw: dict[str, Any]) -> Instrument | None:
        """Parse one linear swap. Inverse (coin-margined) swaps are skipped."""
        if raw.get("ctType") != "linear":
            return None
        family = str(raw.get("instFamily") or raw.get("uly") or "")
        base_raw, _, quote_raw = family.partition("-")
        if not base_raw or not quote_raw:
            return None
        symbol = raw["instId"]
        self._index_id[symbol] = family
        return Instrument(
            venue=self.venue_id,
            symbol=symbol,
            kind=InstrumentKind.PERPETUAL,
            asset_class=AssetClass.CRYPTO,
            base=canonical_asset(base_raw),
            quote=canonical_asset(quote_raw),
            settle=canonical_asset(raw.get("settleCcy") or quote_raw),
            tick_size=Decimal(raw["tickSz"]),
            lot_size=Decimal(raw["lotSz"]),
            min_qty=Decimal(raw["minSz"]),
            contract_size=Decimal(raw["ctVal"]) * Decimal(raw.get("ctMult") or "1"),
            is_inverse=False,
            active=raw.get("state") == "live",
        )

    def quote_volume(self, ticker: dict[str, Any]) -> float:
        """On linear swaps, ``volCcy24h`` is base volume, so scale by the last price."""
        return float(ticker["volCcy24h"]) * float(ticker["last"])

    def channels(self, symbol: str) -> list[dict[str, str]]:
        """Books, funding rate, mark price and the underlying index."""
        args = [
            *super().channels(symbol),
            {"channel": "funding-rate", "instId": symbol},
            {"channel": "mark-price", "instId": symbol},
        ]
        index = self._index_id.get(symbol)
        if index is not None:
            args.append({"channel": "index-tickers", "instId": index})
        return args

    async def _on_open(self, shard: _Shard, ws: ResilientWebSocket) -> None:
        self._mark.clear()
        self._index.clear()
        await super()._on_open(shard, ws)

    def on_channel(self, channel: str, msg: dict[str, Any], recv_ts_ns: int) -> None:
        """Track mark and index prices and publish funding."""
        if channel == "mark-price":
            for entry in msg["data"]:
                self._mark[entry["instId"]] = Decimal(entry["markPx"])
        elif channel == "index-tickers":
            for entry in msg["data"]:
                self._index[entry["instId"]] = Decimal(entry["idxPx"])
        elif channel == "funding-rate":
            for entry in msg["data"]:
                update = self.parse_funding(entry, recv_ts_ns)
                if update is not None:
                    self.publish_funding(update)

    def parse_funding(self, entry: dict[str, Any], recv_ts_ns: int) -> FundingUpdate | None:
        """Convert a ``funding-rate`` entry. Returns None if it is not for a subscribed swap."""
        symbol = entry["instId"]
        if symbol not in self._books:
            return None
        funding_ms = int(entry["fundingTime"])
        next_ms = int(entry["nextFundingTime"]) if entry.get("nextFundingTime") else 0
        interval_ms = next_ms - funding_ms
        interval_s = interval_ms // 1000 if interval_ms > 0 else DEFAULT_FUNDING_INTERVAL_S
        predicted = entry.get("nextFundingRate")
        return FundingUpdate(
            venue=self.venue_id,
            symbol=symbol,
            rate=Decimal(entry["fundingRate"]),
            interval_s=interval_s,
            recv_ts_ns=recv_ts_ns,
            next_funding_ns=funding_ms * NS_PER_MS,
            predicted_rate=Decimal(predicted) if predicted else None,
            mark_price=self._mark.get(symbol),
            index_price=self._index.get(self._index_id.get(symbol, "")),
        )


__all__ = ["BookResult", "OkxBook", "OkxSpotConnector", "OkxSwapConnector", "crc32_signed"]
