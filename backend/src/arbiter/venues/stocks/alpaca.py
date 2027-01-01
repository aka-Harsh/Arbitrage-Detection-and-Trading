"""Alpaca market data connector (IEX feed, WebSocket v2).

Docs: https://docs.alpaca.markets/docs/real-time-stock-pricing-data

* Instruments come from the Trading API ``/v2/assets`` endpoint (key and secret
  headers), quoted in USD.
* Quotes stream from ``wss://stream.data.alpaca.markets/v2/iex``. The socket
  must authenticate first (``{"action": "auth", ...}``) and only then accepts
  ``subscribe``. Each quote gives one level per side, so books are one level deep.
* This module also hosts the small market-calendar helpers (US equity hours,
  forex week, RFC 3339 parsing) that the Finnhub and OANDA connectors reuse,
  because the standard library has no time zone database on every platform.
"""

from __future__ import annotations

import asyncio
import calendar
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

import msgspec

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.errors import VenueError
from arbiter.core.models import Instrument
from arbiter.core.numeric import ZERO
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext, VenueConnector
from arbiter.venues.ws import Message, ResilientWebSocket, WsSettings

# ---------------------------------------------------------------------------
# Market calendar helpers (shared with finnhub.py and oanda.py)
# ---------------------------------------------------------------------------

_NS = 1_000_000_000
_EST = timezone(timedelta(hours=-5), "EST")
_EDT = timezone(timedelta(hours=-4), "EDT")
_TIMESTAMP = re.compile(r"^(?P<head>[^.Z+]*?)(?:\.(?P<frac>\d+))?(?P<tz>Z|[+-]\d{2}:?\d{2})?$")


def parse_rfc3339_ns(text: str) -> int:
    """Parse an RFC 3339 timestamp (any fraction length, up to nanoseconds) to Unix ns.

    Raises ``ValueError`` for anything that is not a valid timestamp.
    """
    match = _TIMESTAMP.match(text.strip())
    if match is None or not match.group("head"):
        raise ValueError(f"bad timestamp: {text!r}")
    tz = match.group("tz") or "Z"
    offset = timedelta(0)
    if tz != "Z":
        sign = -1 if tz[0] == "-" else 1
        digits = tz[1:].replace(":", "")
        offset = sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    naive = datetime.fromisoformat(match.group("head"))
    seconds = calendar.timegm(naive.timetuple()) - int(offset.total_seconds())
    frac = (match.group("frac") or "")[:9].ljust(9, "0")
    return seconds * _NS + int(frac)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def new_york_tz(utc: datetime) -> timezone:
    """Fixed-offset zone for New York at the given UTC instant (US daylight saving rules)."""
    year = utc.year
    start = datetime.combine(_nth_weekday(year, 3, 6, 2), time(7), tzinfo=UTC)  # 02:00 EST
    end = datetime.combine(_nth_weekday(year, 11, 6, 1), time(6), tzinfo=UTC)  # 02:00 EDT
    return _EDT if start <= utc < end else _EST


def new_york_time(ts_ns: int) -> datetime:
    """Local New York wall-clock time for a Unix-ns timestamp."""
    utc = datetime.fromtimestamp(ts_ns // _NS, tz=UTC)
    return utc.astimezone(new_york_tz(utc))


def _easter(year: int) -> date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    el = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * el) // 451
    month = (h + el - 7 * m + 114) // 31
    day = (h + el - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def us_market_holidays(year: int) -> frozenset[date]:
    """NYSE full-day closures for ``year`` (early 13:00 closes are not modelled)."""

    def observed(day: date) -> date:
        if day.weekday() == 5:
            return day - timedelta(days=1)
        if day.weekday() == 6:
            return day + timedelta(days=1)
        return day

    days = {
        _nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Presidents' Day
        _easter(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),  # Memorial Day
        observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        observed(date(year, 12, 25)),
    }
    if year >= 2022:
        days.add(observed(date(year, 6, 19)))  # Juneteenth
    new_year = date(year, 1, 1)
    if new_year.weekday() != 5:  # a Saturday New Year is not observed on the Friday before
        days.add(observed(new_year))
    return frozenset(days)


def is_us_equity_open(ts_ns: int) -> bool:
    """True during the regular NYSE/Nasdaq session, 09:30 to 16:00 New York time."""
    local = new_york_time(ts_ns)
    if local.weekday() >= 5 or local.date() in us_market_holidays(local.year):
        return False
    return time(9, 30) <= local.time() < time(16, 0)


def is_fx_open(ts_ns: int) -> bool:
    """True from Sunday 17:00 to Friday 17:00 New York time, the interbank forex week."""
    local = new_york_time(ts_ns)
    weekday, clock = local.weekday(), local.time()
    if weekday == 5:
        return False
    if weekday == 4 and clock >= time(17, 0):
        return False
    return not (weekday == 6 and clock < time(17, 0))


async def run_while_open(
    connector: VenueConnector,
    is_open: Callable[[int], bool],
    session: Callable[[], Coroutine[Any, Any, None]],
    *,
    check_s: float = 30.0,
) -> None:
    """Run ``session`` only while the market is open.

    Outside market hours the connector reports ``MAINTENANCE`` ("market
    closed") instead of failing. When the market closes the session task is
    cancelled, and a fresh one starts at the next open. A session that raises
    propagates its error so the connector lifecycle can retry.
    """
    task: asyncio.Task[None] | None = None
    try:
        while True:
            if task is not None and task.done():
                task.result()
                task = None
            if is_open(connector.now_ns()):
                if task is None:
                    connector.set_state(VenueState.SYNCING, "market open")
                    task = asyncio.create_task(session())
            else:
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    task = None
                if connector.state is not VenueState.MAINTENANCE:
                    connector.set_state(VenueState.MAINTENANCE, "market closed")
            await connector.ctx.clock.sleep(check_s)
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


# ---------------------------------------------------------------------------
# Alpaca
# ---------------------------------------------------------------------------

DATA_WS_URL = "wss://stream.data.alpaca.markets/v2/iex"
TRADING_URL = "https://paper-api.alpaca.markets"
FRACTIONAL_LOT = Decimal("0.000000001")


@dataclass(frozen=True)
class AlpacaQuote:
    """One parsed quote message. A missing side means the venue had no quote there."""

    symbol: str
    bid: tuple[Decimal, Decimal] | None
    ask: tuple[Decimal, Decimal] | None
    ts_ns: int | None


def _side(price: Any, size: Any) -> tuple[Decimal, Decimal] | None:
    try:
        p, s = Decimal(str(price)), Decimal(str(size))
    except (InvalidOperation, ValueError):
        return None
    if not (p.is_finite() and s.is_finite()) or p <= ZERO or s <= ZERO:
        return None
    return p, s


def parse_quote(msg: dict[str, Any]) -> AlpacaQuote | None:
    """Parse a ``{"T": "q", ...}`` message. Returns ``None`` for malformed quotes."""
    symbol = msg.get("S")
    if msg.get("T") != "q" or not isinstance(symbol, str):
        return None
    ts_ns: int | None
    try:
        ts_ns = parse_rfc3339_ns(str(msg["t"]))
    except (KeyError, ValueError):
        ts_ns = None
    return AlpacaQuote(symbol, _side(msg.get("bp"), msg.get("bs")), _side(msg.get("ap"), msg.get("as")), ts_ns)


def parse_asset(venue: str, asset: dict[str, Any]) -> Instrument | None:
    """Turn a Trading API asset into an ``EQUITY`` instrument quoted in USD."""
    if asset.get("class") != "us_equity" or not isinstance(asset.get("symbol"), str):
        return None
    fractionable = bool(asset.get("fractionable"))
    lot = FRACTIONAL_LOT if fractionable else Decimal(1)
    return Instrument(
        venue=venue,
        symbol=asset["symbol"],
        kind=InstrumentKind.EQUITY,
        asset_class=AssetClass.EQUITY,
        base=asset["symbol"].upper(),
        quote="USD",
        tick_size=Decimal("0.01"),
        lot_size=lot,
        min_qty=lot,
        min_notional=Decimal(1) if fractionable else ZERO,
        display_name=asset.get("name"),
        active=asset.get("status") == "active" and bool(asset.get("tradable")),
        tags=(f"exchange:{asset['exchange']}",) if asset.get("exchange") else (),
    )


class AlpacaConnector(VenueConnector):
    """US equities from Alpaca's free IEX feed, one-level books from quotes."""

    venue_id: ClassVar[str] = "alpaca"
    asset_class: ClassVar[AssetClass] = AssetClass.EQUITY
    display_name: ClassVar[str] = "Alpaca (IEX)"
    docs_url: ClassVar[str] = "https://docs.alpaca.markets/docs/real-time-stock-pricing-data"
    requires_credentials: ClassVar[bool] = True

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self.books: dict[str, L2Book] = {}
        self.authenticated = False
        self._ws: ResilientWebSocket | None = None

    def has_credentials(self) -> bool:
        return self.credential("key") is not None and self.credential("secret") is not None

    def _auth_headers(self) -> dict[str, str]:
        return {
            "APCA-API-KEY-ID": self.credential("key") or "",
            "APCA-API-SECRET-KEY": self.credential("secret") or "",
        }

    async def load_instruments(self) -> list[Instrument]:
        """Fetch the configured symbols (or all active US equities) from the Trading API."""
        http = self.http(str(self.config.options.get("trading_url", TRADING_URL)), rate=3)
        headers = self._auth_headers()
        found: list[Instrument] = []
        if self.config.symbols:
            for symbol in self.config.symbols:
                try:
                    asset = await http.get_json(f"/v2/assets/{symbol}", headers=headers)
                except VenueError as exc:
                    self.log.warning("asset_lookup_failed", symbol=symbol, error=str(exc))
                    continue
                instrument = parse_asset(self.venue_id, asset)
                if instrument is not None:
                    found.append(instrument)
        else:
            assets = await http.get_json(
                "/v2/assets", {"status": "active", "asset_class": "us_equity"}, headers=headers
            )
            found = [i for a in assets if (i := parse_asset(self.venue_id, a)) is not None]
        if not found:
            raise VenueError(self.venue_id, "no tradable instruments found; check symbols and credentials")
        return found

    async def stream(self, instruments: list[Instrument]) -> None:
        """Stream quotes while the US equity market is open."""
        await run_while_open(self, is_us_equity_open, self._session)

    async def _session(self) -> None:
        ws = ResilientWebSocket(
            "alpaca",
            str(self.config.options.get("ws_url", DATA_WS_URL)),
            on_open=self._on_open,
            on_message=self._on_message,
            settings=WsSettings(stall_timeout_s=90.0),
            now_ns=self.now_ns,
        )
        try:
            await ws.run()
        finally:
            await ws.close()

    async def _on_open(self, ws: ResilientWebSocket) -> None:
        # Reconnects start from scratch: clear every book and authenticate again.
        self.books = {i.symbol: L2Book(self.venue_id, i.symbol) for i in self.subscribed}
        self.authenticated = False
        self._ws = ws
        self.set_state(VenueState.SYNCING, "authenticating")
        await ws.send({"action": "auth", "key": self.credential("key"), "secret": self.credential("secret")})

    async def _on_message(self, message: Message, recv_ts_ns: int) -> None:
        """Handle one frame. Alpaca batches several messages into one JSON array."""
        self.record_raw("iex", message, recv_ts_ns)
        data = msgspec.json.decode(message)
        for msg in data if isinstance(data, list) else [data]:
            await self.handle_message(msg, recv_ts_ns)

    async def handle_message(self, msg: dict[str, Any], recv_ts_ns: int) -> None:
        """Dispatch one decoded message (quote, auth success, error or subscription ack)."""
        kind = msg.get("T")
        if kind == "q":
            self.handle_quote(msg, recv_ts_ns)
        elif kind == "success" and msg.get("msg") == "authenticated":
            self.authenticated = True
            if self._ws is not None:
                await self._ws.send({"action": "subscribe", "quotes": [i.symbol for i in self.subscribed]})
        elif kind == "error":
            self._handle_error(msg)
        elif kind == "subscription":
            self.log.info("subscribed", quotes=len(msg.get("quotes") or []))

    def handle_quote(self, msg: dict[str, Any], recv_ts_ns: int) -> None:
        """Apply one quote to its one-level book and publish it when valid."""
        quote = parse_quote(msg)
        if quote is None:
            return
        book = self.books.get(quote.symbol)
        if book is None:
            return
        bids = [quote.bid] if quote.bid else []
        asks = [quote.ask] if quote.ask else []
        book.apply_snapshot(bids, asks, exchange_ts_ns=quote.ts_ns)
        if self.publish_book(book, recv_ts_ns):
            self.mark_healthy()
        else:
            self.log.debug("quote_not_published", symbol=quote.symbol)

    def _handle_error(self, msg: dict[str, Any]) -> None:
        code, text = msg.get("code"), msg.get("msg")
        if code in (402, 404):
            self.set_state(VenueState.FAILED, f"authentication failed ({code}): {text}")
            raise VenueError(self.venue_id, f"authentication failed ({code}): {text}")
        if code == 406:
            self.set_state(VenueState.DEGRADED, "connection limit exceeded (one stream per account)")
        else:
            self.set_state(VenueState.DEGRADED, f"stream error {code}: {text}")
