"""Gemini spot connector (market data v2 ``l2`` subscription).

The ``l2`` stream sends, per symbol, a first message that holds the whole
book (it carries ``auction_events`` and ``trades`` keys) and then
``l2_updates`` with absolute quantities per price level (``0`` removes the
level). The protocol has no sequence numbers or checksums, so integrity is
protected as follows: a book is only built from a message that is explicitly
a snapshot, updates for unsynced books are ignored, and a crossed book after an
update drops the book and resubscribes that symbol. On reconnect everything
restarts from fresh snapshots.

Gemini only offers per-symbol detail lookups and no volume data. To stay
inside its public rate limit, ``load_instruments`` looks up details only for
symbols whose name ends in a configured quote currency, major assets first, at
most ``options.max_detail_lookups`` (default 100) symbols unless symbols are
configured explicitly. Perpetual symbols (``...PERP``) are not covered.

Docs: https://docs.gemini.com/websocket/market-data/v2/
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.core.models import Instrument
from arbiter.core.numeric import ZERO
from arbiter.mapping.assets import canonical_asset
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import VenueConnector
from arbiter.venues.ws import ResilientWebSocket, WsSettings

REST_URL = "https://api.gemini.com"
WS_URL = "wss://api.gemini.com/v2/marketdata"
SYMBOLS_PER_SOCKET = 50
DEFAULT_MAX_DETAIL_LOOKUPS = 100
MAJOR_BASES = (
    "BTC", "ETH", "SOL", "XRP", "DOGE", "LTC", "LINK", "AVAX", "ADA", "DOT", "BCH", "SHIB", "UNI", "AAVE",
    "ATOM", "MATIC", "NEAR", "PEPE", "SUI", "FIL", "XLM", "TRX", "ARB", "OP", "APT", "INJ", "PAXG",
)  # fmt: skip
"""Assets that dominate Gemini's volume, used to rank because Gemini publishes no volume figures."""


def _dec(value: object, default: Decimal = ZERO) -> Decimal:
    if value in (None, ""):
        return default
    return Decimal(str(value))


def parse_symbol_details(info: dict[str, Any], venue: str = "gemini") -> Instrument | None:
    """Turn one ``/v1/symbols/details/<symbol>`` response into a spot instrument.

    Gemini's ``tick_size`` is the *quantity* step, ``quote_increment`` is the price tick.
    """
    if info.get("product_type", "spot") != "spot":
        return None
    symbol = str(info["symbol"]).upper()
    base = canonical_asset(str(info["base_currency"]))
    quote = canonical_asset(str(info["quote_currency"]))
    return Instrument(
        venue=venue,
        symbol=symbol,
        kind=InstrumentKind.SPOT,
        asset_class=AssetClass.CRYPTO,
        base=base,
        quote=quote,
        tick_size=_dec(info.get("quote_increment")),
        lot_size=_dec(info.get("tick_size")),
        min_qty=_dec(info.get("min_order_size")),
        active=info.get("status") == "open",
        display_name=f"{base}/{quote}",
    )


def choose_lookup_symbols(all_symbols: list[str], wanted: list[str], quotes: list[str], limit: int) -> list[str]:
    """Pick which symbols get a details lookup (see module docstring)."""
    available = {s.upper() for s in all_symbols if not s.lower().endswith("perp")}
    if wanted:
        return [s for s in wanted if s.upper() in available]
    suffixes = tuple(q.lower() for q in quotes)
    candidates = [s for s in available if s.lower().endswith(suffixes)]

    def priority(symbol: str) -> tuple[int, str]:
        for index, base in enumerate(MAJOR_BASES):
            if symbol.startswith(base) and symbol[len(base) :] in {q.upper() for q in quotes}:
                return (index, symbol)
        return (len(MAJOR_BASES), symbol)

    return sorted(candidates, key=priority)[:limit]


class GeminiConnector(VenueConnector):
    """Gemini spot order books from the v2 ``l2`` stream."""

    venue_id = "gemini"
    asset_class = AssetClass.CRYPTO
    display_name = "Gemini"
    docs_url = "https://docs.gemini.com/"

    async def load_instruments(self) -> list[Instrument]:
        """List symbols, then look up details for the selected ones at a polite rate."""
        client = self.http(REST_URL, rate=4, capacity=4)
        all_symbols = await client.get_json("/v1/symbols")
        limit = int(self.config.options.get("max_detail_lookups", DEFAULT_MAX_DETAIL_LOOKUPS))
        chosen = choose_lookup_symbols(all_symbols, self.config.symbols, self.config.quotes, limit)

        async def lookup(symbol: str) -> Instrument | None:
            try:
                info = await client.get_json(f"/v1/symbols/details/{symbol.lower()}")
            except RateLimitedError:
                raise
            except VenueError as exc:
                self.log.warning("symbol_details_failed", symbol=symbol, error=str(exc))
                return None
            return parse_symbol_details(info, self.venue_id)

        results = await asyncio.gather(*(lookup(s) for s in chosen))
        return [i for i in results if i is not None]

    def rank_key(self, instrument: Instrument) -> float:
        """Gemini publishes no volume, so rank major assets first (see ``MAJOR_BASES``)."""
        if instrument.base in MAJOR_BASES:
            return float(len(MAJOR_BASES) - MAJOR_BASES.index(instrument.base))
        return 0.0

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run one socket per 50 symbols, forever."""
        chunks = [instruments[i : i + SYMBOLS_PER_SOCKET] for i in range(0, len(instruments), SYMBOLS_PER_SOCKET)]
        await asyncio.gather(*(GeminiFeed(self, chunk).run() for chunk in chunks))


class GeminiFeed:
    """One WebSocket carrying a slice of Gemini symbols."""

    def __init__(self, connector: GeminiConnector, instruments: list[Instrument]) -> None:
        self.c = connector
        self.books: dict[str, L2Book] = {i.symbol: L2Book(connector.venue_id, i.symbol) for i in instruments}
        self.synced: set[str] = set()
        self.ws = ResilientWebSocket(
            f"gemini-{next(iter(self.books), 'none')}",
            WS_URL,
            on_open=self.on_open,
            on_message=self.on_message,
            settings=WsSettings(stall_timeout_s=30.0),
            now_ns=connector.now_ns,
        )

    async def run(self) -> None:
        """Connect and keep the feed alive until cancelled."""
        await self.ws.run()

    async def _send(self, kind: str, symbols: list[str]) -> None:
        await self.ws.send({"type": kind, "subscriptions": [{"name": "l2", "symbols": symbols}]})

    async def on_open(self, _ws: ResilientWebSocket) -> None:
        """Clear every book and subscribe from scratch."""
        for book in self.books.values():
            book.clear()
        self.synced.clear()
        self.c.set_state(VenueState.SYNCING, "websocket connected")
        await self._send("subscribe", list(self.books))

    async def resync(self, symbol: str, reason: str) -> None:
        """Drop ``symbol``'s book and resubscribe for a fresh snapshot."""
        self.books[symbol].clear()
        self.synced.discard(symbol)
        self.c.set_state(VenueState.DEGRADED, f"{symbol}: {reason}")
        await self._send("unsubscribe", [symbol])
        await self._send("subscribe", [symbol])

    async def on_message(self, raw: str | bytes, recv_ns: int) -> None:
        """Handle one frame."""
        self.c.record_raw("l2", raw, recv_ns)
        try:
            msg = json.loads(raw)
        except ValueError:
            self.c.log.warning("bad_json")
            return
        if not isinstance(msg, dict):
            return
        kind = msg.get("type")
        if kind == "error":
            self.c.log.warning("gemini_error", reason=msg.get("reason"), message=msg.get("message"))
            return
        if kind != "l2_updates":
            return
        symbol = msg.get("symbol")
        book = self.books.get(symbol) if isinstance(symbol, str) else None
        if book is None or not isinstance(symbol, str):
            return
        bids: list[tuple[Decimal, Decimal]] = []
        asks: list[tuple[Decimal, Decimal]] = []
        for side, price, qty in msg.get("changes", ()):
            (bids if side == "buy" else asks).append((Decimal(price), Decimal(qty)))
        is_snapshot = "auction_events" in msg or "trades" in msg
        if is_snapshot:
            book.apply_snapshot(bids, asks)
            self.synced.add(symbol)
        elif symbol in self.synced:
            book.apply_deltas(bids, asks)
        else:
            return  # update for an unsynced book (for example in flight during a resync)
        if book.is_crossed():
            self.c.log.warning("crossed_book", symbol=symbol)
            await self.resync(symbol, "crossed book")
            return
        if self.c.publish_book(book, recv_ns):
            self.c.mark_healthy()
