# ruff: noqa: PT018
"""Binance spot and USDⓈ-M connector tests: parsing, snapshot sync, gap resync, funding."""

from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import msgspec
import pytest

from arbiter.bus.bus import EventBus, Subscription
from arbiter.config.schema import VenueConfig
from arbiter.core.clock import LiveClock, SimulatedClock
from arbiter.core.enums import InstrumentKind, VenueState
from arbiter.core.events import Topic
from arbiter.core.models import BookUpdate, FundingUpdate, VenueStatusUpdate
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext, parse_decimal_pairs
from arbiter.venues.crypto import binance
from arbiter.venues.crypto.binance import (
    BinanceSpotConnector,
    BinanceUsdmConnector,
    DepthSync,
    EventResult,
    SnapshotResult,
    parse_depth_event,
)

FIXTURES = Path(__file__).parent.parent / "fixtures" / "binance"


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


class FakeHttp:
    """Stands in for ``HttpClient``. Routes map a path to a value or a callable."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def get_json(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.calls.append((path, params))
        value = self.routes[path]
        return value() if callable(value) else value


def make(cls: type[Any], routes: dict[str, Any] | None = None, **cfg: Any) -> Any:
    bus = EventBus()
    ctx = ConnectorContext(bus=bus, clock=SimulatedClock(1_750_000_000_000_000_000), config=VenueConfig(**cfg))
    connector = cls(ctx)
    connector._rest = FakeHttp(routes or {})
    connector.test_books = bus.subscribe(Topic.BOOK, "books")
    connector.test_funding = bus.subscribe(Topic.FUNDING, "funding")
    connector.test_status = bus.subscribe(Topic.VENUE_STATUS, "status")
    return connector


def drain(sub: Subscription) -> list[Any]:
    out = []
    while (event := sub.get_nowait()) is not None:
        out.append(event)
    return out


def depth_msg(symbol: str, first: int, last: int, bids: Any, asks: Any, prev: int | None = None) -> bytes:
    data: dict[str, Any] = {
        "e": "depthUpdate",
        "E": 1_750_000_000_000,
        "s": symbol,
        "U": first,
        "u": last,
        "b": bids,
        "a": asks,
    }
    if prev is not None:
        data["pu"] = prev
    return msgspec.json.encode({"stream": f"{symbol.lower()}@depth@100ms", "data": data})


# -- instruments --------------------------------------------------------------------


async def test_spot_instruments_parse_trading_rules_and_volume() -> None:
    c = make(
        BinanceSpotConnector,
        {"/api/v3/exchangeInfo": load("spot_exchange_info.json"), "/api/v3/ticker/24hr": load("spot_ticker24h.json")},
    )
    instruments = {i.symbol: i for i in await c.load_instruments()}
    btc = instruments["BTCUSDT"]
    assert (btc.base, btc.quote, btc.kind) == ("BTC", "USDT", InstrumentKind.SPOT)
    assert btc.venue == "binance" and btc.active
    assert btc.tick_size == Decimal("0.01") and btc.lot_size == Decimal("0.00001")
    assert btc.min_qty == Decimal("0.00001") and btc.min_notional > 0
    assert instruments["ETHBTC"].quote == "BTC"
    halted = [i for i in instruments.values() if i.symbol not in ("BTCUSDT", "ETHBTC")]
    assert halted and not any(i.active for i in halted)
    assert c.rank_key(btc) > c.rank_key(instruments["ETHBTC"]) > 0


async def test_spot_ticker_failure_does_not_break_instruments() -> None:
    from arbiter.core.errors import VenueError

    def boom() -> Any:
        raise VenueError("binance", "HTTP 500")

    c = make(
        BinanceSpotConnector, {"/api/v3/exchangeInfo": load("spot_exchange_info.json"), "/api/v3/ticker/24hr": boom}
    )
    assert await c.load_instruments()
    assert c.rank_key((await c.load_instruments())[0]) == 0.0


async def test_usdm_instruments_only_crypto_perpetuals_with_funding_interval() -> None:
    funding_info = [*load("usdm_funding_info.json"), {"symbol": "ETHUSDT", "fundingIntervalHours": 4}]
    c = make(
        BinanceUsdmConnector,
        {
            "/fapi/v1/exchangeInfo": load("usdm_exchange_info.json"),
            "/fapi/v1/ticker/24hr": load("usdm_ticker24h.json"),
            "/fapi/v1/fundingInfo": funding_info,
        },
    )
    instruments = {i.symbol: i for i in await c.load_instruments()}
    assert set(instruments) == {"BTCUSDT", "ETHUSDT"}  # TradFi perpetuals are skipped
    btc = instruments["BTCUSDT"]
    assert (btc.base, btc.quote, btc.settle, btc.kind) == ("BTC", "USDT", "USDT", InstrumentKind.PERPETUAL)
    assert btc.tick_size == Decimal("0.1") and btc.min_notional == Decimal("50") and not btc.is_inverse
    assert c._funding_interval_s["ETHUSDT"] == 4 * 3600
    assert c.rank_key(btc) > 1e9


# -- DepthSync ----------------------------------------------------------------------


def ev(first: int, last: int, bids: Any = (), asks: Any = (), prev: int | None = None) -> Any:
    data: dict[str, Any] = {
        "U": first,
        "u": last,
        "b": [list(b) for b in bids],
        "a": [list(a) for a in asks],
        "E": 1_000,
    }
    if prev is not None:
        data["pu"] = prev
    return parse_depth_event(data)


def new_sync(futures: bool = False) -> DepthSync:
    return DepthSync(L2Book("binance", "BTCUSDT"), futures=futures)


SNAP_BIDS = parse_decimal_pairs([["100", "1"], ["99", "2"]])
SNAP_ASKS = parse_decimal_pairs([["101", "1"], ["102", "2"]])


def test_spot_sync_drops_old_events_and_bridges_snapshot() -> None:
    s = new_sync()
    assert s.on_event(ev(80, 90, bids=[("100", "9")])) is EventResult.BUFFERED  # older than snapshot
    assert s.on_event(ev(91, 100, bids=[("100", "8")])) is EventResult.BUFFERED  # u == lastUpdateId, old
    assert s.on_event(ev(101, 110, bids=[("100", "3")], asks=[("101", "0")])) is EventResult.BUFFERED
    assert s.on_event(ev(111, 115, bids=[("98", "5")])) is EventResult.BUFFERED
    assert s.on_snapshot(100, SNAP_BIDS, SNAP_ASKS) is SnapshotResult.OK
    assert s.synced and s.last_id == 115 and s.book.seq == 115
    assert s.book.best_bid() == (Decimal("100"), Decimal("3"))
    assert s.book.best_ask() == (Decimal("102"), Decimal("2"))  # 101 removed by the delta
    assert s.on_event(ev(116, 120, asks=[("101.5", "1")])) is EventResult.APPLIED
    assert s.book.best_ask() == (Decimal("101.5"), Decimal("1"))


def test_spot_sync_first_event_may_straddle_snapshot() -> None:
    s = new_sync()
    s.on_event(ev(95, 105, bids=[("100", "7")]))
    assert s.on_snapshot(100, SNAP_BIDS, SNAP_ASKS) is SnapshotResult.OK
    assert s.book.best_bid() == (Decimal("100"), Decimal("7"))


def test_spot_sync_snapshot_older_than_buffer_is_stale() -> None:
    s = new_sync()
    s.on_event(ev(150, 160))
    assert s.on_snapshot(100, SNAP_BIDS, SNAP_ASKS) is SnapshotResult.STALE
    assert not s.synced


def test_spot_sync_gap_after_snapshot_is_detected_and_resets() -> None:
    s = new_sync()
    assert s.on_snapshot(100, SNAP_BIDS, SNAP_ASKS) is SnapshotResult.OK
    assert s.on_event(ev(101, 105, bids=[("100", "2")])) is EventResult.APPLIED
    assert s.on_event(ev(107, 110)) is EventResult.GAP  # 106 missing
    assert not s.synced and s.book.is_empty() and s.buffer == []


def test_spot_sync_buffered_gap_fails_snapshot() -> None:
    s = new_sync()
    s.on_event(ev(101, 105))
    s.on_event(ev(110, 115))  # gap inside the buffer
    assert s.on_snapshot(100, SNAP_BIDS, SNAP_ASKS) is SnapshotResult.GAP
    assert not s.synced


def test_spot_sync_first_event_after_snapshot_must_not_skip() -> None:
    s = new_sync()
    s.on_snapshot(100, SNAP_BIDS, SNAP_ASKS)
    assert s.on_event(ev(105, 110)) is EventResult.GAP


def test_futures_sync_uses_pu_chain() -> None:
    s = new_sync(futures=True)
    s.on_event(ev(80, 99, prev=70))  # entirely before the snapshot
    s.on_event(ev(95, 105, prev=99, bids=[("100", "4")]))  # U <= 100 <= u
    s.on_event(ev(106, 110, prev=105, bids=[("99", "6")]))
    assert s.on_snapshot(100, SNAP_BIDS, SNAP_ASKS) is SnapshotResult.OK
    assert s.last_id == 110 and s.book.bids[Decimal("99")] == Decimal("6")
    assert s.on_event(ev(111, 112, prev=110)) is EventResult.APPLIED
    assert s.on_event(ev(113, 114, prev=111)) is EventResult.GAP  # pu does not match


def test_futures_first_event_must_cover_snapshot_id() -> None:
    s = new_sync(futures=True)
    s.on_snapshot(100, SNAP_BIDS, SNAP_ASKS)
    assert s.on_event(ev(102, 105, prev=101)) is EventResult.GAP


def test_futures_snapshot_older_than_buffer_is_stale() -> None:
    s = new_sync(futures=True)
    s.on_event(ev(102, 105, prev=101))
    assert s.on_snapshot(100, SNAP_BIDS, SNAP_ASKS) is SnapshotResult.STALE


def test_recorded_spot_stream_is_contiguous_and_applies() -> None:
    frames = load("spot_ws_depth.json")
    events = [parse_depth_event(f["data"]) for f in frames]
    s = new_sync()
    assert s.on_snapshot(events[0].first_id - 1, SNAP_BIDS, SNAP_ASKS) is SnapshotResult.OK
    assert [s.on_event(e) for e in events] == [EventResult.APPLIED] * len(events)
    assert s.book.seq == events[-1].last_id
    assert s.book.exchange_ts_ns == events[-1].exchange_ts_ns == frames[-1]["data"]["E"] * 1_000_000


def test_recorded_futures_stream_is_contiguous_and_applies() -> None:
    events = [parse_depth_event(f["data"]) for f in load("usdm_ws.json")]
    s = new_sync(futures=True)
    assert s.on_snapshot(events[0].first_id, SNAP_BIDS, SNAP_ASKS) is SnapshotResult.OK
    assert [s.on_event(e) for e in events] == [EventResult.APPLIED] * len(events)


def test_book_is_truncated_to_cap() -> None:
    s = new_sync()
    s.on_snapshot(1, [(Decimal(1000 - i), Decimal(1)) for i in range(binance.BOOK_CAP)], [(Decimal(2000), Decimal(1))])
    s.on_event(ev(2, 2, bids=[("999.5", "1"), ("1001", "1")]))
    assert len(s.book.bids) == binance.BOOK_CAP
    assert min(s.book.bids) > Decimal(1000 - binance.BOOK_CAP)


# -- connector: sync, publish, gap resync -------------------------------------------


def snapshot_payload(last_id: int) -> dict[str, Any]:
    return {"lastUpdateId": last_id, "bids": [["100", "1"], ["99", "2"]], "asks": [["101", "1"], ["102", "2"]]}


async def test_connector_buffers_then_syncs_and_publishes() -> None:
    c = make(BinanceSpotConnector, {"/api/v3/depth": lambda: snapshot_payload(100)})
    c._prepare(["BTCUSDT"])
    shard = c._shards[0]
    await c._on_open(shard)
    assert c.state is VenueState.SYNCING
    await c.handle_message(shard, depth_msg("BTCUSDT", 90, 100, [["100", "9"]], []), 1)  # dropped later
    await c.handle_message(shard, depth_msg("BTCUSDT", 101, 103, [["100", "4"]], []), 2)
    assert drain(c.test_books) == []  # nothing published before the snapshot is applied
    await shard.tasks["BTCUSDT"]
    books: list[BookUpdate] = drain(c.test_books)
    assert len(books) == 1 and books[0].seq == 103
    assert books[0].bids[0] == (Decimal("100"), Decimal("4"))
    assert books[0].asks[0] == (Decimal("101"), Decimal("1"))
    assert c.state is VenueState.HEALTHY
    assert c._rest.calls == [("/api/v3/depth", {"symbol": "BTCUSDT", "limit": 1000})]

    await c.handle_message(shard, depth_msg("BTCUSDT", 104, 105, [], [["101", "5"]]), 3)
    books = drain(c.test_books)
    assert len(books) == 1 and books[0].asks[0] == (Decimal("101"), Decimal("5"))
    assert books[0].recv_ts_ns == 3 and books[0].exchange_ts_ns == 1_750_000_000_000 * 1_000_000


async def test_connector_gap_suppresses_publishing_and_resyncs() -> None:
    state = {"id": 100}
    c = make(BinanceSpotConnector, {"/api/v3/depth": lambda: snapshot_payload(state["id"])})
    c._prepare(["BTCUSDT"])
    shard = c._shards[0]
    await c._on_open(shard)
    await shard.tasks["BTCUSDT"]
    drain(c.test_books)
    await c.handle_message(shard, depth_msg("BTCUSDT", 101, 102, [["100", "2"]], []), 1)
    assert len(drain(c.test_books)) == 1

    await c.handle_message(shard, depth_msg("BTCUSDT", 110, 111, [["100", "3"]], []), 2)  # gap
    assert drain(c.test_books) == []
    assert c.gap_count == 1 and "BTCUSDT" in c._unsynced
    assert c.state is VenueState.DEGRADED
    reasons = [e.reason for e in drain(c.test_status) if isinstance(e, VenueStatusUpdate)]
    assert any(r and "gap" in r for r in reasons)
    # While resyncing, further events are buffered and nothing is published.
    state["id"] = 112
    await c.handle_message(shard, depth_msg("BTCUSDT", 112, 113, [["100", "6"]], []), 3)
    assert drain(c.test_books) == []
    await shard.tasks["BTCUSDT"]
    books = drain(c.test_books)
    assert len(books) == 1 and books[0].seq == 113 and books[0].bids[0] == (Decimal("100"), Decimal("6"))
    assert c.state is VenueState.HEALTHY


async def test_connector_retries_stale_snapshot() -> None:
    ids = iter([50, 200])
    c = make(BinanceSpotConnector, {"/api/v3/depth": lambda: snapshot_payload(next(ids))})
    c._prepare(["BTCUSDT"])
    shard = c._shards[0]
    await c._on_open(shard)
    await c.handle_message(shard, depth_msg("BTCUSDT", 150, 160, [], []), 1)
    task = shard.tasks["BTCUSDT"]
    for _ in range(5):  # first snapshot (50) is older than the buffer, so the loop sleeps and refetches
        await asyncio.sleep(0)
    c.ctx.clock.advance_to(c.now_ns() + 1_000_000_000)  # type: ignore[attr-defined]
    await task
    assert [call[0] for call in c._rest.calls] == ["/api/v3/depth"] * 2
    assert c._syncs["BTCUSDT"].synced


async def test_reconnect_clears_books_and_resyncs() -> None:
    c = make(BinanceSpotConnector, {"/api/v3/depth": lambda: snapshot_payload(100)})
    c._prepare(["BTCUSDT"])
    shard = c._shards[0]
    await c._on_open(shard)
    await shard.tasks["BTCUSDT"]
    drain(c.test_books)
    first_generation = shard.generation
    await c._on_open(shard)  # the socket reconnected
    assert shard.generation == first_generation + 1
    assert c._books["BTCUSDT"].is_empty() and "BTCUSDT" in c._unsynced
    await shard.tasks["BTCUSDT"]
    assert len(drain(c.test_books)) == 1


async def test_ignores_garbage_and_unknown_symbols() -> None:
    c = make(BinanceSpotConnector, {})
    c._prepare(["BTCUSDT"])
    shard = c._shards[0]
    await c.handle_message(shard, b"not json", 1)
    await c.handle_message(shard, b'{"result": null, "id": 1}', 1)
    await c.handle_message(shard, depth_msg("DOGEUSDT", 1, 2, [["1", "1"]], []), 1)
    assert drain(c.test_books) == []


async def test_bad_depth_event_triggers_resync() -> None:
    c = make(BinanceSpotConnector, {"/api/v3/depth": lambda: snapshot_payload(100)})
    c._prepare(["BTCUSDT"])
    shard = c._shards[0]
    await c._on_open(shard)
    await shard.tasks["BTCUSDT"]
    drain(c.test_books)
    await c.handle_message(shard, depth_msg("BTCUSDT", 101, 102, [["abc", "1"]], []), 1)
    assert c.gap_count == 1 and drain(c.test_books) == []


async def test_crossed_book_is_never_published() -> None:
    c = make(BinanceSpotConnector, {"/api/v3/depth": lambda: snapshot_payload(100)})
    c._prepare(["BTCUSDT"])
    shard = c._shards[0]
    await c._on_open(shard)
    await shard.tasks["BTCUSDT"]
    drain(c.test_books)
    await c.handle_message(shard, depth_msg("BTCUSDT", 101, 102, [["105", "1"]], []), 1)  # bid above ask
    assert drain(c.test_books) == []


# -- funding ------------------------------------------------------------------------


async def test_usdm_markprice_publishes_funding() -> None:
    c = make(BinanceUsdmConnector, {})
    c._prepare(["BTCUSDT"])
    c._funding_interval_s["ETHUSDT"] = 4 * 3600
    mark_shard = next(s for s in c._shards if not s.depth)
    frame = load("usdm_markprice.json")[0]
    await c.handle_message(mark_shard, json.dumps(frame), 42)
    (funding,) = drain(c.test_funding)
    assert isinstance(funding, FundingUpdate)
    data = frame["data"]
    assert funding.symbol == "BTCUSDT" and funding.venue == "binance_usdm"
    assert funding.rate == Decimal(data["r"]) and funding.interval_s == 8 * 3600
    assert funding.mark_price == Decimal(data["p"]) and funding.index_price == Decimal(data["i"])
    assert funding.next_funding_ns == data["T"] * 1_000_000 and funding.recv_ts_ns == 42


async def test_usdm_funding_uses_symbol_interval_and_skips_missing_rate() -> None:
    c = make(BinanceUsdmConnector, {})
    c._prepare(["BTCUSDT", "ETHUSDT"])
    c._funding_interval_s["ETHUSDT"] = 4 * 3600
    shard = next(s for s in c._shards if not s.depth)
    base = {"e": "markPriceUpdate", "E": 1, "p": "10", "i": "10", "T": 1_800_000_000_000}
    await c.handle_message(shard, json.dumps({"data": {**base, "s": "ETHUSDT", "r": "-0.0001"}}), 1)
    await c.handle_message(shard, json.dumps({"data": {**base, "s": "BTCUSDT", "r": ""}}), 1)
    await c.handle_message(shard, json.dumps({"data": {**base, "s": "OTHERUSDT", "r": "0.1"}}), 1)
    (funding,) = drain(c.test_funding)
    assert funding.symbol == "ETHUSDT" and funding.interval_s == 14400 and funding.rate == Decimal("-0.0001")


# -- sockets ------------------------------------------------------------------------


class FakeSocket:
    instances: ClassVar[list[FakeSocket]] = []

    def __init__(self, name: str, url: str, **kw: Any) -> None:
        self.name, self.url, self.settings = name, url, kw["settings"]
        FakeSocket.instances.append(self)

    async def run(self) -> None:
        return None


async def test_sockets_use_documented_urls_and_proactive_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(binance, "ResilientWebSocket", FakeSocket)
    FakeSocket.instances = []
    c = make(BinanceUsdmConnector, {})
    from tests.conftest import make_instrument

    await c.stream([make_instrument("binance_usdm", "BTCUSDT"), make_instrument("binance_usdm", "ETHUSDT")])
    urls = sorted(s.url for s in FakeSocket.instances)
    assert urls == [
        "wss://fstream.binance.com/market/stream?streams=btcusdt@markPrice/ethusdt@markPrice",
        "wss://fstream.binance.com/public/stream?streams=btcusdt@depth@100ms/ethusdt@depth@100ms",
    ]
    assert all(23 * 3600 <= s.settings.max_session_s <= 24 * 3600 for s in FakeSocket.instances)

    FakeSocket.instances = []
    spot = make(BinanceSpotConnector, {})
    await spot.stream([make_instrument("binance", "BTCUSDT")])
    assert [s.url for s in FakeSocket.instances] == ["wss://stream.binance.com:9443/stream?streams=btcusdt@depth@100ms"]


async def test_many_symbols_are_split_across_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(binance, "ResilientWebSocket", FakeSocket)
    FakeSocket.instances = []
    c = make(BinanceSpotConnector, {})
    from tests.conftest import make_instrument

    n = binance.SYMBOLS_PER_SOCKET * 2 + 1
    await c.stream([make_instrument("binance", f"A{i}USDT") for i in range(n)])
    assert len(FakeSocket.instances) == 3


# -- live ---------------------------------------------------------------------------


async def run_live(
    connector: Any, seconds: float, want_funding: bool
) -> tuple[list[BookUpdate], list[FundingUpdate], float]:
    books = connector.test_books
    funding = connector.test_funding
    got_books: list[BookUpdate] = []
    got_funding: list[FundingUpdate] = []
    started = time.monotonic()
    first_book_s = -1.0
    task = asyncio.create_task(connector.run())
    try:
        while time.monotonic() - started < seconds:
            await asyncio.sleep(0.25)
            for b in drain(books):
                if first_book_s < 0:
                    first_book_s = time.monotonic() - started
                got_books.append(b)
            got_funding.extend(drain(funding))
            if got_books and (got_funding or not want_funding) and time.monotonic() - started > 8:
                break
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await connector.close()
    return got_books, got_funding, first_book_s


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
        assert b.bids and b.asks
        assert b.bids[0][0] < b.asks[0][0], "crossed book published"
        assert all(x[0] > y[0] for x, y in zip(b.bids, b.bids[1:], strict=False))
        assert all(x[0] < y[0] for x, y in zip(b.asks, b.asks[1:], strict=False))


@pytest.mark.live
async def test_live_binance_spot() -> None:
    c = live_connector(BinanceSpotConnector, quotes=["USDT"])
    books, _, first = await run_live(c, 15, want_funding=False)
    assert_valid_books(books)
    assert 0 <= first <= 15
    print(f"binance: first book after {first:.1f}s, {len(books)} books, symbols={sorted({b.symbol for b in books})}")


@pytest.mark.live
async def test_live_binance_usdm() -> None:
    c = live_connector(BinanceUsdmConnector, quotes=["USDT"], kinds=["perpetual"])
    books, funding, first = await run_live(c, 15, want_funding=True)
    assert_valid_books(books)
    assert funding and funding[0].rate.is_finite() and funding[0].mark_price
    print(f"binance_usdm: first book after {first:.1f}s, {len(books)} books, {len(funding)} funding updates")
