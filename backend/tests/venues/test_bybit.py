"""Bybit spot and linear connector tests: parsing, snapshot/delta, gap resync, funding."""

from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import pytest

from arbiter.bus.bus import EventBus, Subscription
from arbiter.config.schema import VenueConfig
from arbiter.core.clock import LiveClock, SimulatedClock
from arbiter.core.enums import InstrumentKind, VenueState
from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.core.events import Topic
from arbiter.core.models import BookUpdate, FundingUpdate
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext
from arbiter.venues.crypto import bybit
from arbiter.venues.crypto.bybit import BookResult, BybitBook, BybitLinearConnector, BybitSpotConnector
from tests.conftest import make_instrument

FIXTURES = Path(__file__).parent.parent / "fixtures" / "bybit"


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


class FakeHttp:
    """Stands in for ``HttpClient``. Routes are keyed by (path, category)."""

    def __init__(self, routes: dict[tuple[str, str | None], Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def get_json(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.calls.append((path, params))
        value = self.routes[(path, (params or {}).get("category"))]
        return value() if callable(value) else value


class FakeWs:
    """Records what the connector sends."""

    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, message: Any) -> None:
        self.sent.append(message)


def make(cls: type[Any], routes: dict[tuple[str, str | None], Any] | None = None, **cfg: Any) -> Any:
    bus = EventBus()
    ctx = ConnectorContext(bus=bus, clock=SimulatedClock(1_750_000_000_000_000_000), config=VenueConfig(**cfg))
    c = cls(ctx)
    c._rest = FakeHttp(routes or {})
    c.test_books = bus.subscribe(Topic.BOOK, "books")
    c.test_funding = bus.subscribe(Topic.FUNDING, "funding")
    return c


def drain(sub: Subscription) -> list[Any]:
    out = []
    while (event := sub.get_nowait()) is not None:
        out.append(event)
    return out


def routes_for(category: str) -> dict[tuple[str, str | None], Any]:
    return {
        ("/v5/market/instruments-info", category): load(f"{category}_instruments.json"),
        ("/v5/market/tickers", category): load(f"{category}_tickers.json"),
    }


def book_msg(
    symbol: str, kind: str, u: int, bids: Any, asks: Any, depth: int = 50, cts: int = 1_750_000_000_123
) -> str:
    return json.dumps(
        {
            "topic": f"orderbook.{depth}.{symbol}",
            "type": kind,
            "ts": cts + 5,
            "cts": cts,
            "data": {"s": symbol, "b": bids, "a": asks, "u": u, "seq": u * 10},
        }
    )


def setup(cls: type[Any]) -> tuple[Any, Any, FakeWs]:
    c = make(cls)
    c._prepare(["BTCUSDT"])
    shard = c._shards[0]
    ws = FakeWs()
    shard.ws = ws
    return c, shard, ws


# -- instruments --------------------------------------------------------------------


async def test_spot_instruments() -> None:
    c = make(BybitSpotConnector, routes_for("spot"))
    instruments = {i.symbol: i for i in await c.load_instruments()}
    btc = instruments["BTCUSDT"]
    assert (btc.base, btc.quote, btc.kind, btc.venue) == ("BTC", "USDT", InstrumentKind.SPOT, "bybit")
    assert btc.tick_size == Decimal("0.1")
    assert btc.lot_size == Decimal("0.000001")
    assert btc.min_qty == Decimal("0.000001")
    assert btc.min_notional == Decimal("5")
    assert btc.active
    assert c.rank_key(btc) > 0
    assert instruments["ETHBTC"].quote == "BTC"


async def test_linear_instruments_only_perpetuals() -> None:
    c = make(BybitLinearConnector, routes_for("linear"))
    instruments = {i.symbol: i for i in await c.load_instruments()}
    assert "BTCUSDT-04DEC26" not in instruments
    btc = instruments["BTCUSDT"]
    assert (btc.base, btc.quote, btc.settle, btc.kind) == ("BTC", "USDT", "USDT", InstrumentKind.PERPETUAL)
    assert btc.tick_size == Decimal("0.10")
    assert btc.lot_size == Decimal("0.001")
    assert btc.min_qty == Decimal("0.001")
    assert btc.min_notional == Decimal("5")
    assert c._funding_interval_s["BTCUSDT"] == 8 * 3600
    assert c.rank_key(btc) > 1e9


async def test_instruments_follow_cursor_pagination() -> None:
    page1 = load("spot_instruments.json")
    page1["result"]["nextPageCursor"] = "abc"
    pages = iter([page1, load("spot_instruments.json")])
    routes: dict[tuple[str, str | None], Any] = {
        ("/v5/market/instruments-info", "spot"): lambda: next(pages),
        ("/v5/market/tickers", "spot"): load("spot_tickers.json"),
    }
    c = make(BybitSpotConnector, routes)
    await c.load_instruments()
    assert c._rest.calls[1][1]["cursor"] == "abc"


async def test_api_error_codes() -> None:
    err = {"retCode": 10001, "retMsg": "params error", "result": {}}
    c = make(BybitSpotConnector, {("/v5/market/instruments-info", "spot"): err})
    with pytest.raises(VenueError):
        await c.load_instruments()
    limited = {"retCode": 10006, "retMsg": "Too many visits", "result": {}}
    c = make(BybitSpotConnector, {("/v5/market/instruments-info", "spot"): limited})
    with pytest.raises(RateLimitedError):
        await c.load_instruments()


# -- BybitBook ----------------------------------------------------------------------


def new_book() -> BybitBook:
    return BybitBook(L2Book("bybit", "BTCUSDT"), 50)


def payload(u: int, bids: Any = (), asks: Any = ()) -> dict[str, Any]:
    return {"b": [list(b) for b in bids], "a": [list(a) for a in asks], "u": u}


def test_snapshot_then_deltas() -> None:
    b = new_book()
    assert b.apply("snapshot", payload(5, [("100", "1")], [("101", "1")]), None) is BookResult.SNAPSHOT
    assert b.apply("delta", payload(6, [("100", "0"), ("99", "3")], [("101", "2")]), 7) is BookResult.DELTA
    assert b.book.best_bid() == (Decimal("99"), Decimal("3"))
    assert b.book.best_ask() == (Decimal("101"), Decimal("2"))
    assert b.book.seq == 6
    assert b.book.exchange_ts_ns == 7


def test_delta_before_snapshot_is_ignored() -> None:
    assert new_book().apply("delta", payload(6, [("100", "1")]), None) is BookResult.IGNORED


def test_update_id_gap_resets_book() -> None:
    b = new_book()
    b.apply("snapshot", payload(5, [("100", "1")], [("101", "1")]), None)
    assert b.apply("delta", payload(7, [("100", "2")]), None) is BookResult.GAP
    assert not b.synced
    assert b.book.is_empty()
    assert b.apply("delta", payload(8, [("100", "2")]), None) is BookResult.IGNORED


def test_snapshot_with_u1_replaces_book_after_restart() -> None:
    b = new_book()
    b.apply("snapshot", payload(500, [("100", "1")], [("101", "1")]), None)
    assert b.apply("snapshot", payload(1, [("90", "1")], [("91", "1")]), None) is BookResult.SNAPSHOT
    assert b.book.best_bid() == (Decimal("90"), Decimal("1"))
    assert b.last_u == 1
    assert b.apply("delta", payload(2, [("90", "2")]), None) is BookResult.DELTA


def test_crossed_delta_is_a_gap() -> None:
    b = new_book()
    b.apply("snapshot", payload(5, [("100", "1")], [("101", "1")]), None)
    assert b.apply("delta", payload(6, [("102", "1")]), None) is BookResult.GAP
    assert b.book.is_empty()


def test_depth_is_truncated() -> None:
    b = BybitBook(L2Book("bybit", "X"), 3)
    b.apply("snapshot", payload(1, [(str(100 - i), "1") for i in range(10)], [("200", "1")]), None)
    assert len(b.book.bids) == 3
    assert b.book.best_bid() == (Decimal("100"), Decimal("1"))


def test_recorded_streams_apply_cleanly() -> None:
    for name in ("spot_ws.json", "linear_ws.json"):
        b = new_book()
        frames = [m for m in load(name) if m.get("topic", "").startswith("orderbook")]
        results = [b.apply(m["type"], m["data"], m["cts"]) for m in frames]
        assert results[0] is BookResult.SNAPSHOT
        assert set(results[1:]) == {BookResult.DELTA}
        assert not b.book.is_crossed()
        assert len(b.book.bids) <= 50


# -- connector ----------------------------------------------------------------------


async def test_connector_publishes_recorded_stream() -> None:
    c, shard, ws = setup(BybitLinearConnector)
    await c._on_open(shard, ws)
    assert ws.sent == [{"op": "subscribe", "args": ["orderbook.50.BTCUSDT", "tickers.BTCUSDT"]}]
    assert c.state is VenueState.SYNCING
    frames = [m for m in load("linear_ws.json") if "topic" in m]
    for i, frame in enumerate(frames):
        await c.handle_message(shard, json.dumps(frame), 100 + i)
    books: list[BookUpdate] = drain(c.test_books)
    assert len(books) == len(frames)
    assert books[0].seq == frames[0]["data"]["u"]
    assert books[-1].seq == frames[-1]["data"]["u"]
    assert books[-1].exchange_ts_ns == frames[-1]["cts"] * 1_000_000
    assert books[-1].recv_ts_ns == 100 + len(frames) - 1
    assert len(books[0].bids) == 20  # config.depth
    assert c.state is VenueState.HEALTHY


async def test_gap_suppresses_publishing_and_resubscribes() -> None:
    c, shard, ws = setup(BybitSpotConnector)
    await c._on_open(shard, ws)
    ws.sent.clear()
    await c.handle_message(shard, book_msg("BTCUSDT", "snapshot", 10, [["100", "1"]], [["101", "1"]]), 1)
    await c.handle_message(shard, book_msg("BTCUSDT", "delta", 11, [["100", "2"]], []), 2)
    assert len(drain(c.test_books)) == 2

    await c.handle_message(shard, book_msg("BTCUSDT", "delta", 13, [["100", "9"]], []), 3)  # u 12 missing
    assert drain(c.test_books) == []
    assert c.state is VenueState.DEGRADED
    assert c.gap_count == 1
    assert ws.sent == [
        {"op": "unsubscribe", "args": ["orderbook.50.BTCUSDT"]},
        {"op": "subscribe", "args": ["orderbook.50.BTCUSDT"]},
    ]
    # Deltas that arrive before the fresh snapshot are ignored, never published.
    await c.handle_message(shard, book_msg("BTCUSDT", "delta", 14, [["100", "9"]], []), 4)
    assert drain(c.test_books) == []
    await c.handle_message(shard, book_msg("BTCUSDT", "snapshot", 20, [["100", "5"]], [["101", "1"]]), 5)
    (book,) = drain(c.test_books)
    assert book.bids[0] == (Decimal("100"), Decimal("5"))
    assert book.seq == 20
    assert c.state is VenueState.HEALTHY


async def test_reconnect_resets_books() -> None:
    c, shard, ws = setup(BybitSpotConnector)
    await c._on_open(shard, ws)
    await c.handle_message(shard, book_msg("BTCUSDT", "snapshot", 10, [["100", "1"]], [["101", "1"]]), 1)
    drain(c.test_books)
    await c._on_open(shard, ws)
    assert c._books["BTCUSDT"].book.is_empty()
    assert "BTCUSDT" in c._unsynced
    await c.handle_message(shard, book_msg("BTCUSDT", "delta", 11, [["100", "2"]], []), 2)
    assert drain(c.test_books) == []


async def test_subscriptions_are_batched() -> None:
    c = make(BybitSpotConnector)
    c._prepare([f"A{i}USDT" for i in range(25)])
    ws = FakeWs()
    await c._on_open(c._shards[0], ws)
    assert [len(m["args"]) for m in ws.sent] == [10, 10, 5]


async def test_bad_messages_do_not_crash_or_publish() -> None:
    c, shard, ws = setup(BybitSpotConnector)
    await c._on_open(shard, ws)
    await c.handle_message(shard, "garbage", 1)
    await c.handle_message(shard, json.dumps({"op": "pong"}), 1)
    await c.handle_message(shard, book_msg("OTHERUSDT", "snapshot", 1, [["1", "1"]], [["2", "1"]]), 1)
    await c.handle_message(shard, book_msg("BTCUSDT", "snapshot", 1, [["abc", "1"]], [["2", "1"]]), 1)
    assert drain(c.test_books) == []
    await c.handle_message(shard, json.dumps({"success": False, "ret_msg": "handler not found", "op": "subscribe"}), 1)
    assert c.state is VenueState.DEGRADED


# -- funding ------------------------------------------------------------------------


async def test_linear_ticker_funding_merges_deltas() -> None:
    c, shard, ws = setup(BybitLinearConnector)
    c._funding_interval_s["BTCUSDT"] = 4 * 3600
    await c._on_open(shard, ws)
    frames = load("linear_tickers_ws.json")
    snap = frames[0]["data"]
    await c.handle_message(shard, json.dumps(frames[0]), 1_000_000_000)
    (f,) = drain(c.test_funding)
    assert isinstance(f, FundingUpdate)
    assert (f.venue, f.symbol, f.interval_s) == ("bybit_linear", "BTCUSDT", 4 * 3600)
    assert f.rate == Decimal(snap["fundingRate"])
    assert f.mark_price == Decimal(snap["markPrice"])
    assert f.index_price == Decimal(snap["indexPrice"])
    assert f.next_funding_ns == int(snap["nextFundingTime"]) * 1_000_000

    # A delta without funding fields is throttled (same rate within a second).
    await c.handle_message(shard, json.dumps(frames[1]), 1_100_000_000)
    assert drain(c.test_funding) == []
    # After the throttle window a mark-price delta is published with the merged rate and index.
    delta = {"topic": "tickers.BTCUSDT", "type": "delta", "data": {"symbol": "BTCUSDT", "markPrice": "61000.5"}}
    await c.handle_message(shard, json.dumps(delta), 3_000_000_000)
    (g,) = drain(c.test_funding)
    assert g.mark_price == Decimal("61000.5")
    assert g.rate == f.rate
    assert g.index_price == f.index_price
    # A changed funding rate is published immediately.
    delta = {"topic": "tickers.BTCUSDT", "type": "delta", "data": {"symbol": "BTCUSDT", "fundingRate": "-0.0002"}}
    await c.handle_message(shard, json.dumps(delta), 3_100_000_000)
    (h,) = drain(c.test_funding)
    assert h.rate == Decimal("-0.0002")


async def test_ticker_delta_without_snapshot_publishes_nothing() -> None:
    c, shard, ws = setup(BybitLinearConnector)
    await c._on_open(shard, ws)
    delta = {"topic": "tickers.BTCUSDT", "type": "delta", "data": {"symbol": "BTCUSDT", "markPrice": "1"}}
    await c.handle_message(shard, json.dumps(delta), 1)
    assert drain(c.test_funding) == []


# -- sockets ------------------------------------------------------------------------


class FakeSocket:
    instances: ClassVar[list[FakeSocket]] = []

    def __init__(self, name: str, url: str, **kw: Any) -> None:
        self.name, self.url, self.settings = name, url, kw["settings"]
        FakeSocket.instances.append(self)

    async def run(self) -> None:
        return None


async def test_socket_urls_and_app_ping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bybit, "ResilientWebSocket", FakeSocket)
    FakeSocket.instances = []
    c = make(BybitLinearConnector)
    n = bybit.SYMBOLS_PER_SOCKET + 1
    await c.stream([make_instrument("bybit_linear", f"A{i}USDT") for i in range(n)])
    assert len(FakeSocket.instances) == 2
    s = FakeSocket.instances[0]
    assert s.url == "wss://stream.bybit.com/v5/public/linear"
    assert s.settings.app_ping_payload == {"op": "ping"}
    assert s.settings.ping_interval_s is None
    FakeSocket.instances = []
    spot = make(BybitSpotConnector)
    await spot.stream([make_instrument("bybit", "BTCUSDT")])
    assert FakeSocket.instances[0].url == "wss://stream.bybit.com/v5/public/spot"


# -- live ---------------------------------------------------------------------------


async def run_live(
    connector: Any, seconds: float, want_funding: bool
) -> tuple[list[BookUpdate], list[FundingUpdate], float]:
    got_books: list[BookUpdate] = []
    got_funding: list[FundingUpdate] = []
    started = time.monotonic()
    first = -1.0
    task = asyncio.create_task(connector.run())
    try:
        while time.monotonic() - started < seconds:
            await asyncio.sleep(0.25)
            for b in drain(connector.test_books):
                if first < 0:
                    first = time.monotonic() - started
                got_books.append(b)
            got_funding.extend(drain(connector.test_funding))
            if got_books and (got_funding or not want_funding) and time.monotonic() - started > 8:
                break
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await connector.close()
    return got_books, got_funding, first


def live_connector(cls: type[Any], **cfg: Any) -> Any:
    bus = EventBus()
    ctx = ConnectorContext(bus=bus, clock=LiveClock(), config=VenueConfig(max_symbols=3, **cfg))
    c = cls(ctx)
    c.test_books = bus.subscribe(Topic.BOOK, "books")
    c.test_funding = bus.subscribe(Topic.FUNDING, "funding")
    return c


def assert_valid_books(books: list[BookUpdate]) -> None:
    assert books, "no book received"
    for b in books:
        assert b.bids
        assert b.asks
        assert b.bids[0][0] < b.asks[0][0], "crossed book published"


@pytest.mark.live
async def test_live_bybit_spot() -> None:
    books, _, first = await run_live(live_connector(BybitSpotConnector, quotes=["USDT"]), 15, False)
    assert_valid_books(books)
    assert 0 <= first <= 15
    print(f"bybit: first book after {first:.1f}s, {len(books)} books, symbols={sorted({b.symbol for b in books})}")


@pytest.mark.live
async def test_live_bybit_linear() -> None:
    c = live_connector(BybitLinearConnector, quotes=["USDT"], kinds=["perpetual"])
    books, funding, first = await run_live(c, 15, True)
    assert_valid_books(books)
    assert funding
    assert funding[0].mark_price
    print(f"bybit_linear: first book after {first:.1f}s, {len(books)} books, {len(funding)} funding updates")
