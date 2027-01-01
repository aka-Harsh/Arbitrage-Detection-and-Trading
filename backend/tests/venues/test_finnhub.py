"""Finnhub connector tests (trades only)."""

from __future__ import annotations

import asyncio
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from arbiter.bus.bus import EventBus
from arbiter.config.schema import VenueConfig
from arbiter.core.clock import SimulatedClock
from arbiter.core.enums import InstrumentKind, VenueState
from arbiter.core.errors import CredentialsMissingError
from arbiter.core.events import Topic
from arbiter.venues.base import ConnectorContext
from arbiter.venues.stocks.finnhub import FinnhubConnector, parse_symbol, parse_trades

FIX = Path(__file__).parent.parent / "fixtures" / "finnhub"
T0 = 1_750_000_000_000_000_000


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


class FakeWs:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, message: Any) -> None:
        self.sent.append(message)


class FakeHttp:
    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.calls: list[tuple[str, Any, dict[str, str]]] = []

    async def get_json(self, path: str, params: Any = None, **kw: Any) -> Any:
        self.calls.append((path, params, kw.get("headers", {})))
        return self.payload


def make(monkeypatch: pytest.MonkeyPatch, **cfg: Any) -> tuple[FinnhubConnector, EventBus]:
    monkeypatch.setenv("FINNHUB_KEY_T", "tok")
    bus = EventBus()
    config = VenueConfig(kinds=["equity"], quotes=["USD"], api_key_env="FINNHUB_KEY_T", **cfg)
    return FinnhubConnector(ConnectorContext(bus=bus, clock=SimulatedClock(T0), config=config)), bus


def test_parse_trades_filters_bad_rows() -> None:
    ticks = parse_trades("finnhub", load("ws_trade.json"), 77)
    assert [t.symbol for t in ticks] == ["AAPL", "SPY", "UNSUBSCRIBED"]  # zero price dropped
    first = ticks[0]
    assert first.price == Decimal("187.18")
    assert first.size == Decimal(100)
    assert first.side is None
    assert first.exchange_ts_ns == 1710431504123 * 1_000_000
    assert first.recv_ts_ns == 77


def test_parse_trades_ignores_other_message_types() -> None:
    assert parse_trades("finnhub", load("ws_ping.json"), 1) == []
    assert parse_trades("finnhub", {"type": "trade", "data": [{"p": "x"}]}, 1) == []


def test_parse_symbol() -> None:
    rows = load("stock_symbols.json")
    aapl = parse_symbol("finnhub", rows[0])
    assert aapl is not None
    assert aapl.kind is InstrumentKind.EQUITY
    assert aapl.quote == "USD"
    assert aapl.display_name == "APPLE INC"
    assert "mic:XNAS" in aapl.tags
    assert parse_symbol("finnhub", rows[2]) is None  # no currency


async def test_load_instruments_and_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch, symbols=["AAPL"])
    fake = FakeHttp(load("stock_symbols.json"))
    monkeypatch.setattr(conn, "http", lambda *a, **k: fake)
    instruments = await conn.load_instruments()
    assert [i.symbol for i in instruments] == ["AAPL", "SPY"]
    assert fake.calls[0] == ("/stock/symbol", {"exchange": "US"}, {"X-Finnhub-Token": "tok"})
    assert [i.symbol for i in conn.select_instruments(instruments)] == ["AAPL"]


async def test_subscribes_each_symbol_and_publishes_only_trades(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, bus = make(monkeypatch)
    conn.subscribed = [i for r in load("stock_symbols.json")[:2] if (i := parse_symbol("finnhub", r))]
    trades = bus.subscribe(Topic.TRADE, "t")
    books = bus.subscribe(Topic.BOOK, "b")
    ws = FakeWs()
    await conn._on_open(ws)  # type: ignore[arg-type]
    assert ws.sent == [{"type": "subscribe", "symbol": "AAPL"}, {"type": "subscribe", "symbol": "SPY"}]

    conn._on_message(json.dumps(load("ws_trade.json")), 5)
    got = [trades.get_nowait(), trades.get_nowait()]
    assert [t.symbol for t in got] == ["AAPL", "SPY"]  # unsubscribed symbol dropped
    assert trades.get_nowait() is None
    assert books.get_nowait() is None  # never a synthetic book
    assert conn.state is VenueState.HEALTHY


async def test_ping_marks_healthy_and_error_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    conn._on_message(json.dumps(load("ws_ping.json")), 1)
    assert conn.state is VenueState.HEALTHY
    conn._on_message(json.dumps({"type": "error", "msg": "Subscribing to too many symbols"}), 2)
    assert conn.state is VenueState.DEGRADED


async def test_run_without_key_disables(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    monkeypatch.delenv("FINNHUB_KEY_T")
    with pytest.raises(CredentialsMissingError):
        await conn.run()
    assert conn.state is VenueState.DISABLED


def test_registry_entry() -> None:
    from arbiter.venues.registry import load_connector_class

    assert load_connector_class("finnhub") is FinnhubConnector


@pytest.mark.live
async def test_live_finnhub() -> None:
    """Run against the real feed for ~15 s. Needs FINNHUB_API_KEY."""
    if not os.environ.get("FINNHUB_API_KEY"):
        pytest.skip("FINNHUB_API_KEY not set")
    from arbiter.core.clock import LiveClock
    from arbiter.venues.stocks.alpaca import is_us_equity_open

    bus = EventBus()
    config = VenueConfig(kinds=["equity"], quotes=["USD"], symbols=["AAPL", "SPY"], api_key_env="FINNHUB_API_KEY")
    conn = FinnhubConnector(ConnectorContext(bus=bus, clock=LiveClock(), config=config))
    trades = bus.subscribe(Topic.TRADE, "live")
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
    tick = trades.get_nowait()
    assert tick is not None
    assert tick.price > 0
    assert tick.size > 0
