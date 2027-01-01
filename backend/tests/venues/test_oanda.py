"""OANDA connector tests using the documented v20 payload shapes."""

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
from arbiter.core.errors import CredentialsMissingError, VenueError
from arbiter.core.events import Topic
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext
from arbiter.venues.fx.oanda import OandaConnector, parse_instrument, parse_levels
from arbiter.venues.stocks.alpaca import is_fx_open

FIX = Path(__file__).parent.parent / "fixtures" / "oanda"
T0 = 1_750_000_000_000_000_000


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


class FakeHttp:
    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.calls: list[str] = []

    async def get_json(self, path: str, params: Any = None, **kw: Any) -> Any:
        self.calls.append(path)
        return self.payload


def make(monkeypatch: pytest.MonkeyPatch, **options: Any) -> tuple[OandaConnector, EventBus]:
    monkeypatch.setenv("OANDA_TOKEN_T", "tok")
    monkeypatch.setenv("OANDA_ACCOUNT_T", "101-001-1234567-001")
    bus = EventBus()
    config = VenueConfig(
        kinds=["fx_pair"],
        quotes=["USD", "EUR", "JPY"],
        api_key_env="OANDA_TOKEN_T",
        options={"account_env": "OANDA_ACCOUNT_T", "practice": True, **options},
    )
    return OandaConnector(ConnectorContext(bus=bus, clock=SimulatedClock(T0), config=config)), bus


def stream_lines() -> list[str]:
    return (FIX / "stream.ndjson").read_text(encoding="utf-8").splitlines()


def test_parse_instrument_rules_and_canonical_codes() -> None:
    data = load("instruments.json")["instruments"]
    eurusd = parse_instrument("oanda", data[0])
    assert eurusd is not None
    assert (eurusd.symbol, eurusd.base, eurusd.quote) == ("EUR_USD", "EUR", "USD")
    assert eurusd.kind is InstrumentKind.FX_PAIR
    assert eurusd.tick_size == Decimal("0.00001")
    assert eurusd.lot_size == Decimal(1)
    assert eurusd.min_qty == Decimal(1)
    jpy = parse_instrument("oanda", data[1])
    assert jpy is not None
    assert jpy.tick_size == Decimal("0.001")
    assert parse_instrument("oanda", data[2]) is None  # metals are not FX pairs


def test_parse_levels_ignores_invalid() -> None:
    levels = parse_levels(
        [{"price": "1.1", "liquidity": 5}, {"price": "bad", "liquidity": 1}, {"price": "1.2", "liquidity": 0}, {}]
    )
    assert levels == [(Decimal("1.1"), Decimal(5))]
    assert parse_levels(None) == []


async def test_load_instruments_uses_practice_host_and_account(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    fake = FakeHttp(load("instruments.json"))
    hosts: list[str] = []

    def fake_http(base: str, **kw: Any) -> FakeHttp:
        hosts.append(base)
        assert kw["headers"]["Authorization"] == "Bearer tok"
        return fake

    monkeypatch.setattr(conn, "http", fake_http)
    instruments = await conn.load_instruments()
    assert [i.symbol for i in instruments] == ["EUR_USD", "USD_JPY"]
    assert hosts == ["https://api-fxpractice.oanda.com"]
    assert fake.calls == ["/v3/accounts/101-001-1234567-001/instruments"]
    assert [i.symbol for i in conn.select_instruments(instruments)] == ["EUR_USD", "USD_JPY"]


async def test_load_instruments_live_host_when_not_practice(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch, practice=False)
    hosts: list[str] = []

    def fake_http(base: str, **kw: Any) -> FakeHttp:
        hosts.append(base)
        return FakeHttp(load("instruments.json"))

    monkeypatch.setattr(conn, "http", fake_http)
    await conn.load_instruments()
    assert hosts == ["https://api-fxtrade.oanda.com"]


async def test_load_instruments_empty_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    monkeypatch.setattr(conn, "http", lambda *a, **k: FakeHttp({"instruments": []}))
    with pytest.raises(VenueError):
        await conn.load_instruments()


async def test_price_message_becomes_multi_level_book(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, bus = make(monkeypatch)
    conn.books = {"EUR_USD": L2Book("oanda", "EUR_USD")}
    books = bus.subscribe(Topic.BOOK, "t")
    conn.handle_line(stream_lines()[0], 1)  # heartbeat
    assert conn.state is VenueState.HEALTHY
    conn.handle_line(stream_lines()[1].encode(), 99)
    book = books.get_nowait()
    assert (book.venue, book.symbol, book.recv_ts_ns) == ("oanda", "EUR_USD", 99)
    assert book.bids == ((Decimal("1.09254"), Decimal(10000000)), (Decimal("1.09253"), Decimal(10000000)))
    assert book.asks[0] == (Decimal("1.09262"), Decimal(10000000))
    assert book.exchange_ts_ns == 1710431504 * 10**9 + 123456789


async def test_non_tradeable_price_sets_market_closed_and_clears_book(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, bus = make(monkeypatch)
    conn.books = {"EUR_USD": L2Book("oanda", "EUR_USD"), "USD_JPY": L2Book("oanda", "USD_JPY")}
    books = bus.subscribe(Topic.BOOK, "t")
    conn.handle_line(stream_lines()[1], 1)
    assert books.get_nowait() is not None
    conn.handle_line(stream_lines()[2], 2)  # USD_JPY non-tradeable
    assert books.get_nowait() is None
    assert conn.state is VenueState.MAINTENANCE
    conn.handle_line(stream_lines()[0], 3)  # heartbeat must not flip the state back
    assert conn.state is VenueState.MAINTENANCE
    conn.handle_line(stream_lines()[1], 4)  # tradeable price resumes
    assert conn.state is VenueState.HEALTHY
    assert books.get_nowait() is not None


async def test_bad_and_unknown_lines_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, bus = make(monkeypatch)
    books = bus.subscribe(Topic.BOOK, "t")
    conn.handle_line("", 1)
    conn.handle_line("{not json", 1)
    conn.handle_line(stream_lines()[1], 1)  # no book registered for the instrument
    assert books.get_nowait() is None


async def test_crossed_price_not_published(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, bus = make(monkeypatch)
    conn.books = {"EUR_USD": L2Book("oanda", "EUR_USD")}
    books = bus.subscribe(Topic.BOOK, "t")
    msg = json.loads(stream_lines()[1])
    msg["bids"] = [{"price": "1.2", "liquidity": 1}]
    conn.handle_line(json.dumps(msg), 1)
    assert books.get_nowait() is None


async def test_credentials_need_token_and_account(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    assert conn.has_credentials()
    monkeypatch.delenv("OANDA_ACCOUNT_T")
    assert not conn.has_credentials()
    with pytest.raises(CredentialsMissingError):
        await conn.run()
    assert conn.state is VenueState.DISABLED


def test_registry_entry() -> None:
    from arbiter.venues.registry import load_connector_class

    cls = load_connector_class("oanda")
    assert cls is OandaConnector
    assert cls.requires_credentials


@pytest.mark.live
async def test_live_oanda() -> None:
    """Run against the practice stream for ~15 s. Needs OANDA_API_TOKEN and OANDA_ACCOUNT_ID."""
    if not (os.environ.get("OANDA_API_TOKEN") and os.environ.get("OANDA_ACCOUNT_ID")):
        pytest.skip("OANDA_API_TOKEN / OANDA_ACCOUNT_ID not set")
    from arbiter.core.clock import LiveClock

    bus = EventBus()
    config = VenueConfig(
        kinds=["fx_pair"],
        quotes=["USD"],
        symbols=["EUR_USD"],
        api_key_env="OANDA_API_TOKEN",
        options={"account_env": "OANDA_ACCOUNT_ID", "practice": True},
    )
    conn = OandaConnector(ConnectorContext(bus=bus, clock=LiveClock(), config=config))
    books = bus.subscribe(Topic.BOOK, "live")
    task = asyncio.create_task(conn.run())
    try:
        await asyncio.sleep(15)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await conn.close()
    if not is_fx_open(LiveClock().now_ns()):
        assert conn.state in (VenueState.MAINTENANCE, VenueState.DISCONNECTED)
        return
    book = books.get_nowait()
    assert book is not None
    assert book.bids[0][0] < book.asks[0][0]
