"""Bitget spot connector (API v2).

Subscribes to the ``books`` channel (full depth snapshot, then incremental
updates). Every update carries ``seq`` and ``pseq`` (the previous sequence), so
a gap is detected when ``pseq`` differs from the last applied ``seq``. When the
message also carries a ``checksum`` it is verified (CRC32, signed, over the top
25 levels with bid and ask interleaved, using the venue's own number strings).
Either failure drops the book and re-subscribes the channel for a new snapshot.
"""

from __future__ import annotations

import zlib
from decimal import Decimal
from typing import Any

import msgspec

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.core.models import Instrument
from arbiter.mapping.assets import canonical_asset
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext, VenueConnector, parse_decimal_pairs
from arbiter.venues.http import HttpClient
from arbiter.venues.ws import ResilientWebSocket, WsSettings

REST_URL = "https://api.bitget.com"
WS_URL = "wss://ws.bitget.com/v2/ws/public"
CHECKSUM_LEVELS = 25
CHANNELS_PER_REQUEST = 50
BOOK_CAP = 500
"""Levels kept per side. The feed is full depth, so keep far more than is published."""
NS_PER_MS = 1_000_000


def _step(decimals: int) -> Decimal:
    """``10 ** -decimals`` as an exact Decimal."""
    return Decimal(1).scaleb(-decimals)


def book_checksum(book: L2Book) -> int:
    """Bitget checksum of the local book: signed CRC32 of ``bid:size:ask:size:...`` for the top 25 levels."""
    bids = book.top_bids(CHECKSUM_LEVELS)
    asks = book.top_asks(CHECKSUM_LEVELS)
    parts: list[str] = []
    for i in range(CHECKSUM_LEVELS):
        if i < len(bids):
            parts += [format(bids[i][0], "f"), format(bids[i][1], "f")]
        if i < len(asks):
            parts += [format(asks[i][0], "f"), format(asks[i][1], "f")]
    value = zlib.crc32(":".join(parts).encode())
    return value - (1 << 32) if value >= 1 << 31 else value


class BitgetConnector(VenueConnector):
    """Bitget spot order books via the ``books`` channel."""

    venue_id = "bitget"
    asset_class = AssetClass.CRYPTO
    display_name = "Bitget"
    docs_url = "https://www.bitget.com/api-doc/spot/websocket/public/Depth-Channel"
    requires_credentials = False

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self._books: dict[str, L2Book] = {}
        self._volumes: dict[str, float] = {}
        self._client: HttpClient | None = None
        self.resync_count = 0

    @property
    def client(self) -> HttpClient:
        """Shared REST client (created on first use)."""
        if self._client is None:
            self._client = self.http(REST_URL, rate=5)
        return self._client

    # -- reference data ---------------------------------------------------------

    async def load_instruments(self) -> list[Instrument]:
        """Fetch spot symbols and 24h volumes."""
        payload = await self.client.get_json("/api/v2/spot/public/symbols")
        instruments = self.parse_symbols(payload)
        try:
            self._volumes = self.parse_tickers(await self.client.get_json("/api/v2/spot/market/tickers"))
        except RateLimitedError:
            raise
        except VenueError as exc:
            self.log.warning("tickers_unavailable", error=str(exc))
        return instruments

    def parse_symbols(self, payload: dict[str, Any]) -> list[Instrument]:
        """Turn the ``symbols`` response into instruments."""
        out: list[Instrument] = []
        for row in payload["data"]:
            quote = canonical_asset(row["quoteCoin"])
            min_usdt = Decimal(str(row.get("minTradeUSDT") or "0"))
            out.append(
                Instrument(
                    venue=self.venue_id,
                    symbol=row["symbol"],
                    kind=InstrumentKind.SPOT,
                    asset_class=AssetClass.CRYPTO,
                    base=canonical_asset(row["baseCoin"]),
                    quote=quote,
                    tick_size=_step(int(row["pricePrecision"])),
                    lot_size=_step(int(row["quantityPrecision"])),
                    min_qty=Decimal(str(row.get("minTradeAmount") or "0")),
                    # minTradeUSDT is expressed in USDT, so it is only a quote-currency value for USDT pairs.
                    min_notional=min_usdt if quote == "USDT" else Decimal(0),
                    active=row.get("status") == "online",
                    tags=("innovation",) if row.get("areaSymbol") == "yes" else (),
                )
            )
        return out

    @staticmethod
    def parse_tickers(payload: dict[str, Any]) -> dict[str, float]:
        """Map symbol to 24h quote volume."""
        return {t["symbol"]: float(t.get("quoteVolume") or 0) for t in payload["data"]}

    def rank_key(self, instrument: Instrument) -> float:
        """24h quote volume. Innovation-zone symbols rank last: their reported volumes are inflated
        and the tokenised-stock ones accept a subscription but stream no depth."""
        if "innovation" in instrument.tags:
            return 0.0
        return self._volumes.get(instrument.symbol, 0.0)

    # -- streaming --------------------------------------------------------------

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run the feed for all symbols on one socket, forever."""
        symbols = [i.symbol for i in instruments]
        self._books = {s: L2Book(self.venue_id, s) for s in symbols}

        async def on_open(ws: ResilientWebSocket) -> None:
            for book in self._books.values():
                book.clear()
            self.set_state(VenueState.SYNCING, "websocket connected")
            for i in range(0, len(symbols), CHANNELS_PER_REQUEST):
                await self.subscribe(ws, symbols[i : i + CHANNELS_PER_REQUEST])

        async def on_message(message: str | bytes, recv_ns: int) -> None:
            await self.handle_message(ws, message, recv_ns)

        ws = ResilientWebSocket(
            self.venue_id,
            WS_URL,
            on_open=on_open,
            on_message=on_message,
            settings=WsSettings(
                ping_interval_s=None,
                ping_timeout_s=None,
                app_ping_interval_s=25.0,
                app_ping_payload="ping",
                stall_timeout_s=40.0,
            ),
            now_ns=self.now_ns,
        )
        await ws.run()

    @staticmethod
    def _args(symbols: list[str]) -> list[dict[str, str]]:
        return [{"instType": "SPOT", "channel": "books", "instId": s} for s in symbols]

    async def subscribe(self, ws: ResilientWebSocket, symbols: list[str]) -> None:
        """Subscribe to ``books`` for ``symbols``."""
        await ws.send({"op": "subscribe", "args": self._args(symbols)})

    async def resubscribe(self, ws: ResilientWebSocket, symbol: str, reason: str) -> None:
        """Drop the book and re-subscribe its channel for a new snapshot."""
        self.resync_count += 1
        self.log.warning("resync", symbol=symbol, reason=reason, resyncs=self.resync_count)
        self.set_state(VenueState.DEGRADED, f"{reason} on {symbol}, resyncing")
        self._books[symbol].clear()
        await ws.send({"op": "unsubscribe", "args": self._args([symbol])})
        await self.subscribe(ws, [symbol])

    async def handle_message(self, ws: ResilientWebSocket, message: str | bytes, recv_ns: int) -> None:
        """Dispatch one raw WebSocket message."""
        if message in ("pong", b"pong"):
            return
        try:
            msg = msgspec.json.decode(message)
        except msgspec.DecodeError:
            self.log.warning("bad_json")
            return
        if msg.get("event") == "error":
            self.log.warning("ws_error", code=msg.get("code"), message=msg.get("msg"))
            return
        action = msg.get("action")
        if action not in ("snapshot", "update"):
            return
        symbol = msg["arg"]["instId"]
        book = self._books.get(symbol)
        if book is None:
            return
        self.record_raw("books", message, recv_ns)
        data = msg["data"][0]
        if action == "snapshot":
            self.apply_snapshot(book, data)
        else:
            if book.seq is None:
                return  # stale update from before a resync: wait for the snapshot
            reason = self.apply_update(book, data)
            if reason is not None:
                await self.resubscribe(ws, symbol, reason)
                return
        expected = data.get("checksum")
        if expected is not None and book_checksum(book) != int(expected):
            await self.resubscribe(ws, symbol, "checksum mismatch")
            return
        if book.is_crossed():
            await self.resubscribe(ws, symbol, "crossed book")
        elif self.publish_book(book, recv_ns):
            self.mark_healthy()

    @staticmethod
    def apply_snapshot(book: L2Book, data: dict[str, Any]) -> None:
        """Replace the book with a full snapshot."""
        ts = data.get("ts")
        book.apply_snapshot(
            parse_decimal_pairs(data["bids"]),
            parse_decimal_pairs(data["asks"]),
            seq=int(data["seq"]) if data.get("seq") is not None else None,
            exchange_ts_ns=int(ts) * NS_PER_MS if ts else None,
        )
        book.truncate(BOOK_CAP)

    @staticmethod
    def apply_update(book: L2Book, data: dict[str, Any]) -> str | None:
        """Apply an incremental update to a synced book. Returns a reason string if the sequence is broken."""
        pseq = data.get("pseq")
        if pseq is not None and int(pseq) != book.seq:
            return "sequence gap"
        ts = data.get("ts")
        book.apply_deltas(
            parse_decimal_pairs(data.get("bids") or ()),
            parse_decimal_pairs(data.get("asks") or ()),
            seq=int(data["seq"]) if data.get("seq") is not None else None,
            exchange_ts_ns=int(ts) * NS_PER_MS if ts else None,
        )
        book.truncate(BOOK_CAP)
        return None
