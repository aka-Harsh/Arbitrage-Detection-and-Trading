"""Crypto.com Exchange spot connector (API v1).

Subscribes to ``book.<instrument>.50`` with ``SNAPSHOT_AND_UPDATE`` delivery at
100 ms. The first message per instrument is a full snapshot; later
``book.update`` messages are deltas that carry ``u`` (this update's id) and
``pu`` (the previous update's id). A delta whose ``pu`` does not equal the last
applied ``u`` means a missed message: the book is dropped, nothing is published
and the channel is re-subscribed to get a fresh snapshot. The venue also sends
a checksum (``cs``) but does not document its algorithm publicly, so it is not
verified; sequence continuity is the integrity guard.
"""

from __future__ import annotations

import itertools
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

REST_URL = "https://api.crypto.com"
WS_URL = "wss://stream.crypto.com/exchange/v1/market"
BOOK_DEPTH = 50
CHANNELS_PER_REQUEST = 50
NS_PER_MS = 1_000_000


class CryptocomConnector(VenueConnector):
    """Crypto.com Exchange spot order books."""

    venue_id = "cryptocom"
    asset_class = AssetClass.CRYPTO
    display_name = "Crypto.com Exchange"
    docs_url = "https://exchange-docs.crypto.com/exchange/v1/rest-ws/index.html"
    requires_credentials = False

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self._books: dict[str, L2Book] = {}
        self._last_u: dict[str, int] = {}
        self._volumes: dict[str, float] = {}
        self._client: HttpClient | None = None
        self._ids = itertools.count(1)
        self.resync_count = 0

    @property
    def client(self) -> HttpClient:
        """Shared REST client (created on first use)."""
        if self._client is None:
            self._client = self.http(REST_URL, rate=5)
        return self._client

    # -- reference data ---------------------------------------------------------

    async def load_instruments(self) -> list[Instrument]:
        """Fetch spot instruments and 24h volumes."""
        payload = await self.client.get_json("/exchange/v1/public/get-instruments")
        instruments = self.parse_instruments(payload)
        try:
            self._volumes = self.parse_tickers(await self.client.get_json("/exchange/v1/public/get-tickers"))
        except RateLimitedError:
            raise
        except VenueError as exc:
            self.log.warning("tickers_unavailable", error=str(exc))
        return instruments

    def parse_instruments(self, payload: dict[str, Any]) -> list[Instrument]:
        """Keep ``CCY_PAIR`` instruments; perpetuals and futures are other products."""
        out: list[Instrument] = []
        for row in payload["result"]["data"]:
            if row.get("inst_type") != "CCY_PAIR":
                continue
            qty_tick = Decimal(str(row.get("qty_tick_size") or "0"))
            out.append(
                Instrument(
                    venue=self.venue_id,
                    symbol=row["symbol"],
                    kind=InstrumentKind.SPOT,
                    asset_class=AssetClass.CRYPTO,
                    base=canonical_asset(row["base_ccy"]),
                    quote=canonical_asset(row["quote_ccy"]),
                    tick_size=Decimal(str(row["price_tick_size"])),
                    lot_size=qty_tick,
                    min_qty=qty_tick,
                    active=bool(row.get("tradable")),
                )
            )
        return out

    @staticmethod
    def parse_tickers(payload: dict[str, Any]) -> dict[str, float]:
        """Map instrument to 24h quote volume (``vv``)."""
        return {t["i"]: float(t.get("vv") or 0) for t in payload["result"]["data"]}

    def rank_key(self, instrument: Instrument) -> float:
        """24h quote volume."""
        return self._volumes.get(instrument.symbol, 0.0)

    # -- streaming --------------------------------------------------------------

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run the feed for all instruments on one socket, forever."""
        symbols = [i.symbol for i in instruments]
        self._books = {s: L2Book(self.venue_id, s) for s in symbols}

        async def on_open(ws: ResilientWebSocket) -> None:
            for symbol in symbols:
                self.reset_symbol(symbol)
            self.set_state(VenueState.SYNCING, "websocket connected")
            await self.ctx.clock.sleep(1.0)  # the venue asks for a pause before the first request
            for i in range(0, len(symbols), CHANNELS_PER_REQUEST):
                await self.subscribe(ws, symbols[i : i + CHANNELS_PER_REQUEST])

        async def on_message(message: str | bytes, recv_ns: int) -> None:
            await self.handle_message(ws, message, recv_ns)

        ws = ResilientWebSocket(
            self.venue_id,
            WS_URL,
            on_open=on_open,
            on_message=on_message,
            settings=WsSettings(stall_timeout_s=30.0),
            now_ns=self.now_ns,
        )
        await ws.run()

    def reset_symbol(self, symbol: str) -> None:
        """Drop a book so it waits for a fresh snapshot."""
        self._books[symbol].clear()
        self._last_u.pop(symbol, None)

    async def subscribe(self, ws: ResilientWebSocket, symbols: list[str]) -> None:
        """Subscribe to the 50-level book of ``symbols``."""
        await ws.send(
            {
                "id": next(self._ids),
                "method": "subscribe",
                "params": {
                    "channels": [f"book.{s}.{BOOK_DEPTH}" for s in symbols],
                    "book_subscription_type": "SNAPSHOT_AND_UPDATE",
                    "book_update_frequency": 100,
                },
            }
        )

    async def resubscribe(self, ws: ResilientWebSocket, symbol: str, reason: str) -> None:
        """Drop the book and re-subscribe its channel for a new snapshot."""
        self.resync_count += 1
        self.log.warning("resync", symbol=symbol, reason=reason, resyncs=self.resync_count)
        self.set_state(VenueState.DEGRADED, f"{reason} on {symbol}, resyncing")
        self.reset_symbol(symbol)
        channel = f"book.{symbol}.{BOOK_DEPTH}"
        await ws.send({"id": next(self._ids), "method": "unsubscribe", "params": {"channels": [channel]}})
        await self.subscribe(ws, [symbol])

    async def handle_message(self, ws: ResilientWebSocket, message: str | bytes, recv_ns: int) -> None:
        """Dispatch one raw WebSocket message."""
        try:
            msg = msgspec.json.decode(message)
        except msgspec.DecodeError:
            self.log.warning("bad_json")
            return
        method = msg.get("method")
        if method == "public/heartbeat":
            await ws.send({"id": msg["id"], "method": "public/respond-heartbeat"})
            return
        if msg.get("code", 0) != 0:
            self.log.warning("ws_error", code=msg.get("code"), message=msg.get("message"))
            return
        result = msg.get("result")
        if not result:
            return
        channel = result.get("channel")
        if channel not in ("book", "book.update"):
            return
        self.record_raw(channel, message, recv_ns)
        symbol = result["instrument_name"]
        if symbol not in self._books:
            return
        data = result["data"][0]
        if channel == "book":
            self.apply_snapshot(symbol, data)
        elif not await self.apply_update(ws, symbol, data):
            return
        book = self._books[symbol]
        if book.is_crossed():
            await self.resubscribe(ws, symbol, "crossed book")
        elif self.publish_book(book, recv_ns):
            self.mark_healthy()

    def apply_snapshot(self, symbol: str, data: dict[str, Any]) -> None:
        """Replace the book with a full snapshot."""
        book = self._books[symbol]
        book.apply_snapshot(
            parse_decimal_pairs(data.get("bids") or ()),
            parse_decimal_pairs(data.get("asks") or ()),
            seq=int(data["u"]),
            exchange_ts_ns=int(data["t"]) * NS_PER_MS if data.get("t") else None,
        )
        book.truncate(BOOK_DEPTH)
        self._last_u[symbol] = int(data["u"])

    async def apply_update(self, ws: ResilientWebSocket, symbol: str, data: dict[str, Any]) -> bool:
        """Apply one delta if it continues the sequence. Returns False when a resync was started."""
        last = self._last_u.get(symbol)
        if last is None:
            return False  # delta before a snapshot: wait for the snapshot
        if int(data["pu"]) != last:
            await self.resubscribe(ws, symbol, "sequence gap")
            return False
        book = self._books[symbol]
        update = data["update"]
        book.apply_deltas(
            parse_decimal_pairs(update.get("bids") or ()),
            parse_decimal_pairs(update.get("asks") or ()),
            seq=int(data["u"]),
            exchange_ts_ns=int(data["t"]) * NS_PER_MS if data.get("t") else None,
        )
        book.truncate(BOOK_DEPTH)
        self._last_u[symbol] = int(data["u"])
        return True
