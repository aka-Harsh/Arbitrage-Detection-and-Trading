"""MEXC connector tests: parsing, REST depth polling and a live check."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from arbiter.bus.bus import EventBus
from arbiter.config.schema import VenueConfig
from arbiter.core.clock import LiveClock, SimulatedClock
from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.core.events import Topic
from arbiter.core.models import BookUpdate
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext
from arbiter.venues.crypto.mexc import MexcConnector

FIX = Path(__file__).parent.parent / "fixtures" / "mexc"


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text())


class FakeHttp:
    """Returns canned depth per symbol; a value that is an exception is raised."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, Any]] = []

    async def get_json(self, path: str, params: Any = None, **kw: Any) -> Any:
        self.calls.append((path, params))
        value = self.routes[path] if path != "/api/v3/depth" else self.routes[params["symbol"]]
        if isinstance(value, Exception):
            raise value
        return value


class Rig:
    def __init__(self) -> None:
        self.bus = EventBus()
        self.books = self.bus.subscribe(Topic.BOOK, "t")
        ctx = ConnectorContext(bus=self.bus, clock=SimulatedClock(1_750_000_000_000_000_000), config=VenueConfig())
        self.conn = MexcConnector(ctx)

    def published(self) -> list[BookUpdate]:
        out = []
        while (e := self.books.get_nowait()) is not None:
            out.append(e)
        return out


def test_parse_exchange_info() -> None:
    rig = Rig()
    payload = load("exchange_info.json")
    suspended = dict(payload["symbols"][0], symbol="XXXUSDT", status="2")  # suspended
    payload["symbols"].append(suspended)
    instruments = rig.conn.parse_exchange_info(payload)
    btc = next(i for i in instruments if i.symbol == "BTCUSDT")
    assert (btc.base, btc.quote) == ("BTC", "USDT")
    assert btc.tick_size == Decimal("0.01")
    assert btc.lot_size == Decimal("0.000001")
    assert btc.min_notional == Decimal(1)
    assert btc.active
    assert not instruments[-1].active
    rig.conn._volumes = rig.conn.parse_tickers(load("tickers.json"))
    assert rig.conn.rank_key(btc) > 0


async def test_load_instruments_uses_rest() -> None:
    rig = Rig()
    rig.conn._client = FakeHttp(  # type: ignore[assignment]
        {"/api/v3/exchangeInfo": load("exchange_info.json"), "/api/v3/ticker/24hr": load("tickers.json")}
    )
    instruments = await rig.conn.load_instruments()
    assert "BTCUSDT" in {i.symbol for i in instruments}
    assert rig.conn._volumes["BTCUSDT"] > 0


def test_apply_depth_publishes_sorted_book() -> None:
    rig = Rig()
    book = L2Book("mexc", "BTCUSDT")
    assert rig.conn.apply_depth(book, load("depth.json"), 42) is True
    (update,) = rig.published()
    assert update.bids[0] == (Decimal("60127.02"), Decimal("0.01227054"))
    assert update.asks[0] == (Decimal("60127.03"), Decimal("0.01193998"))
    assert update.seq == 88090124237
    assert update.exchange_ts_ns == 1796188435718 * 1_000_000
    assert update.recv_ts_ns == 42


def test_crossed_or_empty_depth_is_not_published() -> None:
    rig = Rig()
    book = L2Book("mexc", "BTCUSDT")
    crossed = {"lastUpdateId": 1, "bids": [["101", "1"]], "asks": [["100", "1"]], "timestamp": 1}
    assert rig.conn.apply_depth(book, crossed, 1) is False
    empty = {"lastUpdateId": 2, "bids": [], "asks": [], "timestamp": 2}
    assert rig.conn.apply_depth(book, empty, 2) is False
    assert rig.published() == []


async def test_poll_books_partial_failure_still_publishes_others() -> None:
    rig = Rig()
    rig.conn._client = FakeHttp(  # type: ignore[assignment]
        {"BTCUSDT": load("depth.json"), "ETHUSDT": VenueError("mexc", "HTTP 500")}
    )
    books = {s: L2Book("mexc", s) for s in ("BTCUSDT", "ETHUSDT")}
    await rig.conn.poll_books(books)
    assert [b.symbol for b in rig.published()] == ["BTCUSDT"]
    assert rig.conn.poll_failures == 1


async def test_poll_books_total_failure_raises() -> None:
    rig = Rig()
    rig.conn._client = FakeHttp({"BTCUSDT": VenueError("mexc", "HTTP 500")})  # type: ignore[assignment]
    with pytest.raises(VenueError):
        await rig.conn.poll_books({"BTCUSDT": L2Book("mexc", "BTCUSDT")})
    assert rig.published() == []


async def test_poll_books_rate_limit_propagates() -> None:
    rig = Rig()
    rig.conn._client = FakeHttp({"BTCUSDT": RateLimitedError("mexc", 5.0)})  # type: ignore[assignment]
    with pytest.raises(RateLimitedError):
        await rig.conn.poll_books({"BTCUSDT": L2Book("mexc", "BTCUSDT")})


async def test_stream_polls_until_cancelled() -> None:
    rig = Rig()
    rig.conn._client = FakeHttp({"BTCUSDT": load("depth.json")})  # type: ignore[assignment]
    instruments = [i for i in rig.conn.parse_exchange_info(load("exchange_info.json")) if i.symbol == "BTCUSDT"]
    task = asyncio.create_task(rig.conn.stream(instruments))
    for _ in range(20):
        await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert len(rig.published()) == 1
    assert rig.conn.state.value == "healthy"


@pytest.mark.live
async def test_live_mexc_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "live")
    conn = MexcConnector(ConnectorContext(bus=bus, clock=LiveClock(), config=VenueConfig(max_symbols=2, depth=10)))
    task = asyncio.create_task(conn.run())
    try:
        await asyncio.sleep(15)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await conn.close()
    books = []
    while (e := sub.get_nowait()) is not None:
        books.append(e)
    assert books, "no books received"
    for b in books:
        assert b.bids
        assert b.asks
        assert b.bids[0][0] < b.asks[0][0]
