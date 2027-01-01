"""Finnhub connector: real-time US trades over WebSocket.

Docs: https://finnhub.io/docs/api/websocket-trades

Finnhub's free WebSocket only carries trades, not quotes, so this connector
publishes ``TradeTick`` events and no order books. A synthetic book built from
last trades would be fake liquidity, so none is produced. The venue is marked
healthy while trades (or the server's ping frames) arrive.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

import msgspec

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.errors import VenueError
from arbiter.core.models import Instrument, TradeTick
from arbiter.core.numeric import ZERO
from arbiter.venues.base import VenueConnector
from arbiter.venues.stocks.alpaca import is_us_equity_open, run_while_open
from arbiter.venues.ws import Message, ResilientWebSocket, WsSettings

REST_URL = "https://finnhub.io/api/v1"
WS_URL = "wss://ws.finnhub.io"
NS_PER_MS = 1_000_000


def parse_trades(venue: str, msg: dict[str, Any], recv_ts_ns: int) -> list[TradeTick]:
    """Parse a ``{"type": "trade", "data": [...]}`` message into ticks.

    Trades with a non-positive price or size, or unusable fields, are dropped.
    Finnhub does not report the aggressor side, so ``side`` is ``None``.
    """
    if msg.get("type") != "trade":
        return []
    ticks: list[TradeTick] = []
    for item in msg.get("data") or []:
        try:
            price, size = Decimal(str(item["p"])), Decimal(str(item["v"]))
            symbol = str(item["s"])
            ts_ms = int(item["t"])
        except (KeyError, ValueError, TypeError, InvalidOperation):
            continue
        if not (price.is_finite() and size.is_finite()) or price <= ZERO or size <= ZERO:
            continue
        ticks.append(
            TradeTick(
                venue=venue,
                symbol=symbol,
                price=price,
                size=size,
                side=None,
                recv_ts_ns=recv_ts_ns,
                exchange_ts_ns=ts_ms * NS_PER_MS,
            )
        )
    return ticks


def parse_symbol(venue: str, item: dict[str, Any]) -> Instrument | None:
    """Turn one ``/stock/symbol`` row into an ``EQUITY`` instrument quoted in its currency."""
    symbol = item.get("symbol")
    currency = item.get("currency")
    if not isinstance(symbol, str) or not isinstance(currency, str) or not symbol or not currency:
        return None
    tags = tuple(f"{k}:{item[k]}" for k in ("mic", "type", "figi") if item.get(k))
    return Instrument(
        venue=venue,
        symbol=symbol,
        kind=InstrumentKind.EQUITY,
        asset_class=AssetClass.EQUITY,
        base=symbol.upper(),
        quote=currency.upper(),
        tick_size=Decimal("0.01"),
        lot_size=Decimal(1),
        min_qty=Decimal(1),
        display_name=item.get("description") or None,
        tags=tags,
    )


class FinnhubConnector(VenueConnector):
    """US stock trades from Finnhub (trades only, no books)."""

    venue_id: ClassVar[str] = "finnhub"
    asset_class: ClassVar[AssetClass] = AssetClass.EQUITY
    display_name: ClassVar[str] = "Finnhub"
    docs_url: ClassVar[str] = "https://finnhub.io/docs/api/websocket-trades"
    requires_credentials: ClassVar[bool] = True

    async def load_instruments(self) -> list[Instrument]:
        """List US symbols from ``/stock/symbol``; ``select_instruments`` then applies the config."""
        http = self.http(REST_URL, rate=5)
        rows = await http.get_json(
            "/stock/symbol", {"exchange": "US"}, headers={"X-Finnhub-Token": self.credential("key") or ""}
        )
        instruments = [i for r in rows if (i := parse_symbol(self.venue_id, r)) is not None]
        if not instruments:
            raise VenueError(self.venue_id, "symbol list was empty; check the API key")
        return instruments

    async def stream(self, instruments: list[Instrument]) -> None:
        """Stream trades while the US equity market is open."""
        await run_while_open(self, is_us_equity_open, self._session)

    async def _session(self) -> None:
        token = self.credential("key") or ""
        ws = ResilientWebSocket(
            "finnhub",
            f"{WS_URL}?token={token}",
            on_open=self._on_open,
            on_message=self._on_message,
            settings=WsSettings(stall_timeout_s=60.0),
            now_ns=self.now_ns,
        )
        try:
            await ws.run()
        finally:
            await ws.close()

    async def _on_open(self, ws: ResilientWebSocket) -> None:
        self.set_state(VenueState.SYNCING, "subscribing")
        for instrument in self.subscribed:
            await ws.send({"type": "subscribe", "symbol": instrument.symbol})

    def _on_message(self, message: Message, recv_ts_ns: int) -> None:
        self.record_raw("trades", message, recv_ts_ns)
        self.handle_message(msgspec.json.decode(message), recv_ts_ns)

    def handle_message(self, msg: dict[str, Any], recv_ts_ns: int) -> None:
        """Publish trades; treat pings as proof of life; surface server errors."""
        kind = msg.get("type")
        if kind == "trade":
            known = {i.symbol for i in self.subscribed}
            for tick in parse_trades(self.venue_id, msg, recv_ts_ns):
                if tick.symbol in known:
                    self.publish_trade(tick)
            self.mark_healthy()
        elif kind == "ping":
            self.mark_healthy()
        elif kind == "error":
            self.set_state(VenueState.DEGRADED, f"server error: {msg.get('msg')}")
