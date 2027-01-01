"""Alpaca connector and the shared market-calendar helpers, tested with documented message shapes."""

from __future__ import annotations

import asyncio
import json
import os
from calendar import timegm
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from arbiter.bus.bus import EventBus
from arbiter.config.schema import VenueConfig
from arbiter.core.clock import SimulatedClock
from arbiter.core.enums import InstrumentKind, VenueState
from arbiter.core.errors import CredentialsMissingError, VenueError
from arbiter.core.events import Topic
from arbiter.venues.base import ConnectorContext
from arbiter.venues.stocks.alpaca import (
    AlpacaConnector,
    is_fx_open,
    is_us_equity_open,
    parse_asset,
    parse_quote,
    parse_rfc3339_ns,
    run_while_open,
    us_market_holidays,
)

FIX = Path(__file__).parent.parent / "fixtures" / "alpaca"
NS = 1_000_000_000


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def utc_ns(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> int:
    return timegm(datetime(y, mo, d, h, mi, s, tzinfo=UTC).timetuple()) * NS


class FakeWs:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, message: Any) -> None:
        self.sent.append(message)


class FakeHttp:
    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict[str, str]]] = []

    async def get_json(self, path: str, params: Any = None, **kw: Any) -> Any:
        self.calls.append((path, kw.get("headers", {})))
        result = self.routes[path]
        if isinstance(result, Exception):
            raise result
        return result


def make(monkeypatch: pytest.MonkeyPatch, **cfg: Any) -> tuple[AlpacaConnector, EventBus]:
    monkeypatch.setenv("ALPACA_KEY_T", "key-id")
    monkeypatch.setenv("ALPACA_SECRET_T", "secret-value")
    bus = EventBus()
    config = VenueConfig(
        kinds=["equity"], quotes=["USD"], api_key_env="ALPACA_KEY_T", api_secret_env="ALPACA_SECRET_T", **cfg
    )
    ctx = ConnectorContext(bus=bus, clock=SimulatedClock(start_ns=utc_ns(2024, 3, 14, 15, 0)), config=config)
    return AlpacaConnector(ctx), bus


# -- calendar helpers ------------------------------------------------------------


def test_parse_rfc3339_ns_keeps_nanoseconds() -> None:
    base = utc_ns(2024, 3, 14, 15, 51, 44)
    assert parse_rfc3339_ns("2024-03-14T15:51:44.208123456Z") == base + 208123456
    assert parse_rfc3339_ns("2024-03-14T15:51:44.5Z") == base + 500_000_000
    assert parse_rfc3339_ns("2024-03-14T15:51:44Z") == base
    assert parse_rfc3339_ns("2024-03-14T10:51:44-05:00") == base
    with pytest.raises(ValueError):
        parse_rfc3339_ns("yesterday")


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        ((2024, 3, 13, 13, 29), False),  # 09:29 EDT
        ((2024, 3, 13, 13, 30), True),  # 09:30 EDT
        ((2024, 3, 13, 19, 59), True),  # 15:59 EDT
        ((2024, 3, 13, 20, 0), False),  # 16:00 EDT
        ((2024, 1, 17, 14, 29), False),  # 09:29 EST
        ((2024, 1, 17, 14, 30), True),  # 09:30 EST
        ((2024, 3, 16, 15, 0), False),  # Saturday
        ((2024, 3, 17, 15, 0), False),  # Sunday
        ((2024, 3, 29, 15, 0), False),  # Good Friday
        ((2024, 7, 4, 15, 0), False),  # Independence Day
        ((2024, 11, 28, 15, 0), False),  # Thanksgiving
        ((2024, 12, 25, 15, 0), False),  # Christmas
        ((2024, 3, 8, 14, 30), True),  # day before US clocks change: EST
        ((2024, 3, 11, 13, 30), True),  # day after: EDT
        ((2024, 3, 11, 14, 30), True),
    ],
)
def test_us_equity_hours(moment: tuple[int, ...], expected: bool) -> None:
    assert is_us_equity_open(utc_ns(*moment)) is expected


def test_holiday_observance_rules() -> None:
    assert datetime(2021, 12, 31).date() not in us_market_holidays(2021)  # Saturday New Year is not observed
    assert datetime(2022, 12, 26).date() in us_market_holidays(2022)  # Christmas on Sunday, observed Monday
    assert datetime(2021, 7, 5).date() in us_market_holidays(2021)  # July 4 on Sunday
    assert datetime(2020, 7, 3).date() in us_market_holidays(2020)  # July 4 on Saturday
    assert datetime(2021, 6, 18).date() not in us_market_holidays(2021)  # Juneteenth not yet a market holiday
    assert datetime(2022, 6, 20).date() in us_market_holidays(2022)


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        ((2024, 3, 15, 20, 59), True),  # Friday 16:59 EDT
        ((2024, 3, 15, 21, 0), False),  # Friday 17:00 EDT
        ((2024, 3, 16, 12, 0), False),  # Saturday
        ((2024, 3, 17, 20, 59), False),  # Sunday 16:59 EDT
        ((2024, 3, 17, 21, 0), True),  # Sunday 17:00 EDT
        ((2024, 3, 13, 3, 0), True),  # midweek, night
        ((2024, 1, 19, 21, 59), True),  # Friday 16:59 EST
        ((2024, 1, 19, 22, 0), False),  # Friday 17:00 EST
    ],
)
def test_fx_week(moment: tuple[int, ...], expected: bool) -> None:
    assert is_fx_open(utc_ns(*moment)) is expected


async def test_run_while_open_reports_market_closed_then_runs_session(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, bus = make(monkeypatch)
    clock: SimulatedClock = conn.ctx.clock  # type: ignore[assignment]
    clock.advance_to(utc_ns(2024, 3, 16, 15, 0))  # Saturday
    status = bus.subscribe(Topic.VENUE_STATUS, "t")
    started: list[int] = []
    cancelled: list[bool] = []

    async def session() -> None:
        started.append(clock.now_ns())
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    task = asyncio.create_task(run_while_open(conn, is_us_equity_open, session, check_s=30))
    for _ in range(5):
        await asyncio.sleep(0)
    assert conn.state is VenueState.MAINTENANCE
    assert not started
    first = status.get_nowait()
    assert first.state is VenueState.MAINTENANCE
    assert first.reason == "market closed"

    clock.advance_to(utc_ns(2024, 3, 18, 14, 0))  # Monday 10:00 EDT
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(started) == 1

    clock.advance_to(utc_ns(2024, 3, 18, 20, 5))  # Monday 16:05 EDT
    for _ in range(5):
        await asyncio.sleep(0)
    assert cancelled == [True]
    assert conn.state is VenueState.MAINTENANCE

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_run_while_open_propagates_session_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    clock: SimulatedClock = conn.ctx.clock  # type: ignore[assignment]
    clock.advance_to(utc_ns(2024, 3, 18, 14, 0))

    async def session() -> None:
        raise VenueError("alpaca", "boom")

    task = asyncio.create_task(run_while_open(conn, is_us_equity_open, session, check_s=30))
    for _ in range(3):
        await asyncio.sleep(0)
    clock.advance_to(utc_ns(2024, 3, 18, 14, 1))
    with pytest.raises(VenueError):
        await asyncio.wait_for(task, 1)


# -- parsing ---------------------------------------------------------------------


def test_parse_asset_fractionable_equity() -> None:
    inst = parse_asset("alpaca", load("asset_aapl.json"))
    assert inst is not None
    assert (inst.symbol, inst.base, inst.quote) == ("AAPL", "AAPL", "USD")
    assert inst.kind is InstrumentKind.EQUITY
    assert inst.tick_size == Decimal("0.01")
    assert inst.lot_size == Decimal("0.000000001")
    assert inst.active
    assert "exchange:NASDAQ" in inst.tags


def test_parse_asset_inactive_and_non_equity() -> None:
    halted = parse_asset("alpaca", load("asset_halted.json"))
    assert halted is not None
    assert not halted.active
    assert halted.lot_size == 1
    assert parse_asset("alpaca", load("asset_crypto.json")) is None


def test_parse_quote_uses_exact_decimals_and_nanosecond_time() -> None:
    quote = parse_quote(load("ws_quotes.json")[0])
    assert quote is not None
    assert quote.bid == (Decimal("187.15"), Decimal(2))
    assert quote.ask == (Decimal("187.2"), Decimal(3))
    assert quote.ts_ns == utc_ns(2024, 3, 14, 15, 51, 44) + 208123456


def test_parse_quote_zero_side_means_no_quote() -> None:
    quote = parse_quote(load("ws_quote_no_ask.json")[0])
    assert quote is not None
    assert quote.ask is None
    assert quote.bid is not None
    assert parse_quote({"T": "t", "S": "AAPL"}) is None
    assert parse_quote({"T": "q"}) is None


# -- connector -------------------------------------------------------------------


async def test_load_instruments_uses_key_headers_and_skips_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch, symbols=["AAPL", "NOPE", "HALT"])
    fake = FakeHttp(
        {
            "/v2/assets/AAPL": load("asset_aapl.json"),
            "/v2/assets/NOPE": VenueError("alpaca", "HTTP 404"),
            "/v2/assets/HALT": load("asset_halted.json"),
        }
    )
    monkeypatch.setattr(conn, "http", lambda *a, **k: fake)
    instruments = await conn.load_instruments()
    assert [i.symbol for i in instruments] == ["AAPL", "HALT"]
    assert fake.calls[0][1] == {"APCA-API-KEY-ID": "key-id", "APCA-API-SECRET-KEY": "secret-value"}
    assert [i.symbol for i in conn.select_instruments(instruments)] == ["AAPL"]  # halted is inactive


async def test_load_instruments_fails_when_nothing_found(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch, symbols=["NOPE"])
    monkeypatch.setattr(conn, "http", lambda *a, **k: FakeHttp({"/v2/assets/NOPE": VenueError("alpaca", "404")}))
    with pytest.raises(VenueError):
        await conn.load_instruments()


async def test_open_authenticates_then_subscribes_then_publishes_quotes(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, bus = make(monkeypatch, symbols=["AAPL", "SPY"])
    aapl = parse_asset("alpaca", load("asset_aapl.json"))
    spy = parse_asset("alpaca", {**load("asset_aapl.json"), "symbol": "SPY", "fractionable": False})
    assert aapl
    assert spy
    conn.subscribed = [aapl, spy]
    books = bus.subscribe(Topic.BOOK, "t")
    ws = FakeWs()

    await conn._on_open(ws)  # type: ignore[arg-type]
    assert ws.sent == [{"action": "auth", "key": "key-id", "secret": "secret-value"}]
    assert conn.state is VenueState.SYNCING

    await conn._on_message(json.dumps(load("ws_connected.json")), 1)
    assert len(ws.sent) == 1  # nothing before authentication
    await conn._on_message(json.dumps(load("ws_authenticated.json")), 2)
    assert ws.sent[1] == {"action": "subscribe", "quotes": ["AAPL", "SPY"]}

    await conn._on_message(json.dumps(load("ws_quotes.json")), 123)
    first, second = books.get_nowait(), books.get_nowait()
    assert (first.venue, first.symbol) == ("alpaca", "AAPL")
    assert first.bids == ((Decimal("187.15"), Decimal(2)),)
    assert first.asks == ((Decimal("187.2"), Decimal(3)),)
    assert first.recv_ts_ns == 123
    assert first.exchange_ts_ns == utc_ns(2024, 3, 14, 15, 51, 44) + 208123456
    assert second.symbol == "SPY"
    assert second.asks[0][0] == Decimal("512.33")
    assert conn.state is VenueState.HEALTHY


async def test_crossed_quote_is_not_published_and_one_sided_quote_replaces_book(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, bus = make(monkeypatch, symbols=["AAPL"])
    aapl = parse_asset("alpaca", load("asset_aapl.json"))
    assert aapl
    conn.subscribed = [aapl]
    books = bus.subscribe(Topic.BOOK, "t")
    await conn._on_open(FakeWs())  # type: ignore[arg-type]

    await conn._on_message(json.dumps(load("ws_quotes.json")[:1]), 1)
    assert books.get_nowait() is not None
    await conn._on_message(json.dumps(load("ws_quote_crossed.json")), 2)
    assert books.get_nowait() is None  # crossed book suppressed
    await conn._on_message(json.dumps(load("ws_quote_no_ask.json")), 3)
    one_sided = books.get_nowait()
    assert one_sided.asks == ()
    assert one_sided.bids[0][0] == Decimal("187.15")


async def test_reconnect_clears_books(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch, symbols=["AAPL"])
    aapl = parse_asset("alpaca", load("asset_aapl.json"))
    assert aapl
    conn.subscribed = [aapl]
    await conn._on_open(FakeWs())  # type: ignore[arg-type]
    await conn._on_message(json.dumps(load("ws_quotes.json")[:1]), 1)
    assert not conn.books["AAPL"].is_empty()
    await conn._on_open(FakeWs())  # type: ignore[arg-type]
    assert conn.books["AAPL"].is_empty()
    assert not conn.authenticated


async def test_auth_failure_marks_failed_and_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch, symbols=["AAPL"])
    with pytest.raises(VenueError):
        await conn._on_message(json.dumps(load("ws_auth_failed.json")), 1)
    assert conn.state is VenueState.FAILED


async def test_connection_limit_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    await conn._on_message(json.dumps(load("ws_connection_limit.json")), 1)
    assert conn.state is VenueState.DEGRADED


async def test_run_without_credentials_disables(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    monkeypatch.delenv("ALPACA_SECRET_T")
    with pytest.raises(CredentialsMissingError):
        await conn.run()
    assert conn.state is VenueState.DISABLED


def test_registry_entry() -> None:
    from arbiter.venues.registry import load_connector_class

    cls = load_connector_class("alpaca")
    assert cls is AlpacaConnector
    assert cls.requires_credentials


@pytest.mark.live
async def test_live_alpaca() -> None:
    """Run against the real IEX feed for ~15 s. Needs ALPACA_API_KEY and ALPACA_API_SECRET."""
    if not (os.environ.get("ALPACA_API_KEY") and os.environ.get("ALPACA_API_SECRET")):
        pytest.skip("ALPACA_API_KEY / ALPACA_API_SECRET not set")
    from arbiter.core.clock import LiveClock

    bus = EventBus()
    config = VenueConfig(
        kinds=["equity"],
        quotes=["USD"],
        symbols=["SPY", "AAPL"],
        api_key_env="ALPACA_API_KEY",
        api_secret_env="ALPACA_API_SECRET",
    )
    conn = AlpacaConnector(ConnectorContext(bus=bus, clock=LiveClock(), config=config))
    books = bus.subscribe(Topic.BOOK, "live")
    task = asyncio.create_task(conn.run())
    try:
        await asyncio.sleep(15)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await conn.close()
    if not is_us_equity_open(LiveClock().now_ns()):
        assert conn.state in (VenueState.MAINTENANCE, VenueState.DISCONNECTED)
        return
    book = books.get_nowait()
    assert book is not None
    assert book.bids
    assert book.asks
    assert book.bids[0][0] < book.asks[0][0]
