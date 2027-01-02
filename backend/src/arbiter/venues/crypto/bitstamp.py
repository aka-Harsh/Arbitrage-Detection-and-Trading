"""Bitstamp connector (WebSocket v2 ``order_book`` channel).

Decision: Bitstamp's ``diff_order_book`` channel has no sequence numbers or
checksums, so a missed diff would silently corrupt a book and could never be
detected. The ``order_book_<pair>`` channel instead sends the complete top 100
levels on every change, which makes each message self-contained: there is
nothing to drift and no REST snapshot race. We drop messages whose
``microtimestamp`` is older than the last one applied, and never publish a
crossed or empty book.

Instruments come from ``/api/v2/trading-pairs-info/`` and 24h volume from
``/api/v2/ticker/``. Fiat/fiat pairs (EUR/USD, GBP/USD...) are skipped: they
are currencies, not crypto markets.

Docs: https://www.bitstamp.net/websocket/v2/
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.models import Instrument
from arbiter.core.numeric import ONE
from arbiter.mapping.assets import canonical_asset, is_fiat
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext, VenueConnector, parse_decimal_pairs
from arbiter.venues.ws import ResilientWebSocket, WsSettings

REST_URL = "https://www.bitstamp.net"
WS_URL = "wss://ws.bitstamp.net"
PAIRS_PER_SOCKET = 50
CHANNEL_PREFIX = "order_book_"


def parse_trading_pairs(payload: list[dict[str, Any]], venue: str = "bitstamp") -> list[Instrument]:
    """Turn ``trading-pairs-info`` into instruments (symbol is the lower-case ``url_symbol``)."""
    out: list[Instrument] = []
    for info in payload:
        name = info.get("name", "")
        if "/" not in name:
            continue
        raw_base, raw_quote = name.split("/", 1)
        base, quote = canonical_asset(raw_base), canonical_asset(raw_quote)
        if is_fiat(base):
            continue
        base_dec = int(info.get("base_decimals", 0))
        counter_dec = int(info.get("counter_decimals", 0))
        min_order = str(info.get("minimum_order", "")).split()
        min_notional = Decimal(min_order[0]) if min_order else Decimal(0)
        out.append(
            Instrument(
                venue=venue,
                symbol=info["url_symbol"],
                kind=InstrumentKind.SPOT,
                asset_class=AssetClass.CRYPTO,
                base=base,
                quote=quote,
                tick_size=ONE.scaleb(-counter_dec),
                lot_size=ONE.scaleb(-base_dec),
                min_qty=ONE.scaleb(-base_dec),
                min_notional=min_notional,
                active=info.get("trading") == "Enabled",
                display_name=name,
            )
        )
    return out


def parse_ticker_volumes(payload: list[dict[str, Any]]) -> dict[str, float]:
    """24h quote volume keyed by ``url_symbol`` (pair name lower-cased without slash)."""
    out: dict[str, float] = {}
    for t in payload:
        pair = str(t.get("pair", ""))
        if "/" not in pair:
            continue
        price = t.get("vwap") or t.get("last")
        try:
            out[pair.replace("/", "").lower()] = float(Decimal(str(t["volume"])) * Decimal(str(price)))
        except (KeyError, ArithmeticError):
            continue
    return out


class BitstampConnector(VenueConnector):
    """Bitstamp spot order books from the full ``order_book`` channel."""

    venue_id = "bitstamp"
    asset_class = AssetClass.CRYPTO
    display_name = "Bitstamp"
    docs_url = "https://www.bitstamp.net/api/"

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self._volumes: dict[str, float] = {}

    async def load_instruments(self) -> list[Instrument]:
        """Fetch trading rules and 24h volumes."""
        client = self.http(REST_URL, rate=5, capacity=5)
        instruments = parse_trading_pairs(await client.get_json("/api/v2/trading-pairs-info/"), self.venue_id)
        try:
            self._volumes = parse_ticker_volumes(await client.get_json("/api/v2/ticker/"))
        except Exception as exc:  # ranking is optional
            self.log.warning("ticker_unavailable", error=str(exc))
        return instruments

    def rank_key(self, instrument: Instrument) -> float:
        """24h quote volume when known."""
        return self._volumes.get(instrument.symbol, 0.0)

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run one socket per 50 pairs, forever."""
        chunks = [instruments[i : i + PAIRS_PER_SOCKET] for i in range(0, len(instruments), PAIRS_PER_SOCKET)]
        await asyncio.gather(*(BitstampFeed(self, chunk).run() for chunk in chunks))


class BitstampFeed:
    """One WebSocket carrying a slice of Bitstamp pairs."""

    def __init__(self, connector: BitstampConnector, instruments: list[Instrument]) -> None:
        self.c = connector
        self.books: dict[str, L2Book] = {i.symbol: L2Book(connector.venue_id, i.symbol) for i in instruments}
        self.last_micro: dict[str, int] = {}
        self.ws = ResilientWebSocket(
            f"bitstamp-{next(iter(self.books), 'none')}",
            WS_URL,
            on_open=self.on_open,
            on_message=self.on_message,
            settings=WsSettings(stall_timeout_s=60.0),
            now_ns=connector.now_ns,
        )

    async def run(self) -> None:
        """Connect and keep the feed alive until cancelled."""
        await self.ws.run()

    async def on_open(self, _ws: ResilientWebSocket) -> None:
        """Clear every book and subscribe to each pair's full order book channel."""
        for book in self.books.values():
            book.clear()
        self.last_micro.clear()
        self.c.set_state(VenueState.SYNCING, "websocket connected")
        for symbol in self.books:
            await self.ws.send({"event": "bts:subscribe", "data": {"channel": CHANNEL_PREFIX + symbol}})

    async def on_message(self, raw: str | bytes, recv_ns: int) -> None:
        """Apply one ``order_book`` snapshot (or react to a control event)."""
        self.c.record_raw("order_book", raw, recv_ns)
        try:
            msg = json.loads(raw)
        except ValueError:
            self.c.log.warning("bad_json")
            return
        if not isinstance(msg, dict):
            return
        event = msg.get("event")
        if event == "bts:request_reconnect":
            raise ConnectionError("Bitstamp requested a reconnect")  # ResilientWebSocket reconnects and resubscribes
        if event == "bts:error":
            self.c.log.warning("bitstamp_error", data=msg.get("data"), channel=msg.get("channel"))
            return
        if event != "data":
            return
        channel = str(msg.get("channel", ""))
        symbol = channel[len(CHANNEL_PREFIX) :] if channel.startswith(CHANNEL_PREFIX) else None
        book = self.books.get(symbol) if symbol else None
        data = msg.get("data")
        if symbol is None or book is None or not isinstance(data, dict):
            return
        micro = int(data.get("microtimestamp", 0))
        if micro and micro < self.last_micro.get(symbol, 0):
            return  # out-of-order message, a newer snapshot was already applied
        bids = parse_decimal_pairs(data.get("bids", ()))
        asks = parse_decimal_pairs(data.get("asks", ()))
        book.apply_snapshot(bids, asks, exchange_ts_ns=micro * 1_000 if micro else None)
        if micro:
            self.last_micro[symbol] = micro
        if book.is_crossed():
            book.clear()
            self.last_micro.pop(symbol, None)
            self.c.set_state(VenueState.DEGRADED, f"{symbol}: crossed book")
            self.c.log.warning("crossed_book", symbol=symbol)
            return
        if self.c.publish_book(book, recv_ns):
            self.c.mark_healthy()
