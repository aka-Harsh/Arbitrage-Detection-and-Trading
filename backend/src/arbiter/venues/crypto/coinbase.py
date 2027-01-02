"""Coinbase connector (Advanced Trade public market data WebSocket, ``level2``).

Decision: the Advanced Trade ``level2`` channel works without authentication
for public market data (verified against the live feed), so we use it rather
than the legacy Exchange feed. It sends a full-book snapshot per product on
subscribe followed by ``update`` events. Every message on a connection carries
a ``sequence_num`` that increases by exactly one; a gap means we missed data,
so every book on that socket is dropped and resubscribed. We also subscribe to
``heartbeats`` so quiet connections stay open.

Instruments and 24h quote volume come from the public Advanced Trade REST
endpoint ``/api/v3/brokerage/market/products`` (no key needed), with the
Exchange ``/products`` endpoint as a fallback.

Docs: https://docs.cdp.coinbase.com/advanced-trade/docs/ws-channels
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.models import Instrument
from arbiter.core.numeric import ZERO
from arbiter.mapping.assets import canonical_asset
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext, VenueConnector
from arbiter.venues.ws import ResilientWebSocket, WsSettings

ADV_REST_URL = "https://api.coinbase.com"
ADV_PRODUCTS_PATH = "/api/v3/brokerage/market/products"
EXCHANGE_REST_URL = "https://api.exchange.coinbase.com"
WS_URL = "wss://advanced-trade-ws.coinbase.com"
PRODUCTS_PER_SOCKET = 40
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def iso_to_ns(text: str) -> int | None:
    """Parse an ISO-8601 UTC timestamp (up to nanosecond digits) into Unix nanoseconds."""
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    delta = dt - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def _dec(value: object, default: Decimal = ZERO) -> Decimal:
    if value in (None, ""):
        return default
    return Decimal(str(value))


def parse_advanced_products(
    payload: dict[str, Any], venue: str = "coinbase"
) -> tuple[list[Instrument], dict[str, float]]:
    """Parse the Advanced Trade products listing into instruments and 24h quote volumes."""
    instruments: list[Instrument] = []
    volumes: dict[str, float] = {}
    for p in payload.get("products", ()):
        if p.get("product_type", "SPOT") != "SPOT" or not p.get("product_id"):
            continue
        symbol = p["product_id"]
        base = canonical_asset(p.get("base_currency_id") or symbol.split("-")[0])
        quote = canonical_asset(p.get("quote_currency_id") or symbol.split("-")[-1])
        active = (
            p.get("status") == "online"
            and not p.get("trading_disabled")
            and not p.get("is_disabled")
            and not p.get("cancel_only")
            and not p.get("post_only")
            and not p.get("auction_mode")
            and not p.get("view_only")
        )
        instruments.append(
            Instrument(
                venue=venue,
                symbol=symbol,
                kind=InstrumentKind.SPOT,
                asset_class=AssetClass.CRYPTO,
                base=base,
                quote=quote,
                tick_size=_dec(p.get("price_increment") or p.get("quote_increment")),
                lot_size=_dec(p.get("base_increment")),
                min_qty=_dec(p.get("base_min_size")),
                min_notional=_dec(p.get("quote_min_size")),
                active=active,
                display_name=p.get("display_name") or f"{base}-{quote}",
            )
        )
        vol = p.get("approximate_quote_24h_volume")
        if vol not in (None, ""):
            volumes[symbol] = float(Decimal(str(vol)))
    return instruments, volumes


def parse_exchange_products(payload: list[dict[str, Any]], venue: str = "coinbase") -> list[Instrument]:
    """Parse the legacy Exchange ``/products`` listing (fallback when the Advanced endpoint fails)."""
    out: list[Instrument] = []
    for p in payload:
        base = canonical_asset(p["base_currency"])
        quote = canonical_asset(p["quote_currency"])
        active = (
            p.get("status") == "online"
            and not p.get("trading_disabled")
            and not p.get("cancel_only")
            and not p.get("post_only")
            and not p.get("auction_mode")
        )
        out.append(
            Instrument(
                venue=venue,
                symbol=p["id"],
                kind=InstrumentKind.SPOT,
                asset_class=AssetClass.CRYPTO,
                base=base,
                quote=quote,
                tick_size=_dec(p.get("quote_increment")),
                lot_size=_dec(p.get("base_increment")),
                min_qty=_dec(p.get("base_increment")),
                min_notional=_dec(p.get("min_market_funds")),
                active=active,
                display_name=f"{base}-{quote}",
            )
        )
    return out


class CoinbaseConnector(VenueConnector):
    """Coinbase spot order books from the Advanced Trade ``level2`` channel."""

    venue_id = "coinbase"
    asset_class = AssetClass.CRYPTO
    display_name = "Coinbase"
    docs_url = "https://docs.cdp.coinbase.com/advanced-trade/docs/welcome"

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self._volumes: dict[str, float] = {}
        self.gap_count = 0

    async def load_instruments(self) -> list[Instrument]:
        """Fetch products from the public Advanced Trade endpoint, falling back to the Exchange API."""
        try:
            client = self.http(ADV_REST_URL, rate=5, capacity=5)
            payload = await client.get_json(ADV_PRODUCTS_PATH, params={"product_type": "SPOT"})
            instruments, self._volumes = parse_advanced_products(payload, self.venue_id)
            if instruments:
                return instruments
        except Exception as exc:
            self.log.warning("advanced_products_failed_using_exchange_api", error=str(exc))
        exchange = self.http(EXCHANGE_REST_URL, rate=5, capacity=5)
        return parse_exchange_products(await exchange.get_json("/products"), self.venue_id)

    def rank_key(self, instrument: Instrument) -> float:
        """24h quote volume when known."""
        return self._volumes.get(instrument.symbol, 0.0)

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run one socket per 40 products, forever."""
        chunks = [instruments[i : i + PRODUCTS_PER_SOCKET] for i in range(0, len(instruments), PRODUCTS_PER_SOCKET)]
        await asyncio.gather(*(CoinbaseFeed(self, chunk).run() for chunk in chunks))


class CoinbaseFeed:
    """One WebSocket carrying a slice of Coinbase products with sequence checking."""

    def __init__(self, connector: CoinbaseConnector, instruments: list[Instrument]) -> None:
        self.c = connector
        self.books: dict[str, L2Book] = {i.symbol: L2Book(connector.venue_id, i.symbol) for i in instruments}
        self.synced: set[str] = set()
        self.last_seq: int | None = None
        self.ws = ResilientWebSocket(
            f"coinbase-{next(iter(self.books), 'none')}",
            WS_URL,
            on_open=self.on_open,
            on_message=self.on_message,
            settings=WsSettings(stall_timeout_s=30.0),
            now_ns=connector.now_ns,
        )

    async def run(self) -> None:
        """Connect and keep the feed alive until cancelled."""
        await self.ws.run()

    async def _send(self, kind: str, products: list[str]) -> None:
        await self.ws.send({"type": kind, "product_ids": products, "channel": "level2"})

    async def on_open(self, _ws: ResilientWebSocket) -> None:
        """Reset all state (sequence numbers restart per connection) and subscribe."""
        for book in self.books.values():
            book.clear()
        self.synced.clear()
        self.last_seq = None
        self.c.set_state(VenueState.SYNCING, "websocket connected")
        await self._send("subscribe", list(self.books))
        await self.ws.send({"type": "subscribe", "channel": "heartbeats"})

    async def resync(self, products: list[str], reason: str) -> None:
        """Drop the books of ``products`` and request fresh snapshots."""
        for product in products:
            self.books[product].clear()
            self.synced.discard(product)
        self.c.set_state(VenueState.DEGRADED, reason)
        await self._send("unsubscribe", products)
        await self._send("subscribe", products)

    async def on_message(self, raw: str | bytes, recv_ns: int) -> None:
        """Handle one frame: check the sequence, then apply ``l2_data`` events."""
        self.c.record_raw("level2", raw, recv_ns)
        try:
            msg = json.loads(raw)
        except ValueError:
            self.c.log.warning("bad_json")
            return
        if not isinstance(msg, dict):
            return
        if msg.get("type") == "error":
            self.c.log.warning("coinbase_error", message=msg.get("message"))
            return
        seq = msg.get("sequence_num")
        if isinstance(seq, int):
            previous, self.last_seq = self.last_seq, seq
            if previous is not None and seq != previous + 1:
                self.c.gap_count += 1
                self.c.log.warning("sequence_gap", expected=previous + 1, got=seq, gaps=self.c.gap_count)
                await self.resync(list(self.books), f"sequence gap: expected {previous + 1}, got {seq}")
                return  # this message may be part of the gap: drop it, fresh snapshots follow
        if msg.get("channel") != "l2_data":
            return
        for event in msg.get("events", ()):
            await self._apply(event, recv_ns)

    async def _apply(self, event: dict[str, Any], recv_ns: int) -> None:
        product = event.get("product_id")
        book = self.books.get(product) if isinstance(product, str) else None
        if book is None or not isinstance(product, str):
            return
        bids: list[tuple[Decimal, Decimal]] = []
        asks: list[tuple[Decimal, Decimal]] = []
        latest_ts: int | None = None
        for u in event.get("updates", ()):
            level = (Decimal(u["price_level"]), Decimal(u["new_quantity"]))
            (bids if u.get("side") == "bid" else asks).append(level)
            ts = iso_to_ns(u["event_time"]) if u.get("event_time") else None
            if ts is not None and (latest_ts is None or ts > latest_ts):
                latest_ts = ts
        kind = event.get("type")
        if kind == "snapshot":
            book.apply_snapshot(bids, asks, exchange_ts_ns=latest_ts)
            self.synced.add(product)
        elif kind == "update" and product in self.synced:
            book.apply_deltas(bids, asks, exchange_ts_ns=latest_ts)
        else:
            return
        if book.is_crossed():
            await self.resync([product], f"{product}: crossed book")
            return
        if self.c.publish_book(book, recv_ns):
            self.c.mark_healthy()
