"""OKX spot and swap connector tests: parsing, checksum, sequence resync, funding."""

from __future__ import annotations

import asyncio
import copy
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
from arbiter.venues.crypto import okx
from arbiter.venues.crypto.okx import BookResult, OkxBook, OkxSpotConnector, OkxSwapConnector, crc32_signed
from tests.conftest import make_instrument

FIXTURES = Path(__file__).parent.parent / "fixtures" / "okx"


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


class FakeHttp:
    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def get_json(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.calls.append((path, params))
        return self.routes[path]


class FakeWs:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, message: Any) -> None:
        self.sent.append(message)


def make(cls: type[Any], routes: dict[str, Any] | None = None, **cfg: Any) -> Any:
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


def book_frames() -> list[dict[str, Any]]:
    return [m for m in load("spot_ws_books.json") if "action" in m]


def setup(cls: type[Any], symbol: str = "BTC-USDT") -> tuple[Any, Any, FakeWs]:
    c = make(cls)
    c._prepare([symbol])
    shard = c._shards[0]
    ws = FakeWs()
    shard.ws = ws
    return c, shard, ws


# -- instruments --------------------------------------------------------------------


async def test_spot_instruments() -> None:
    c = make(
        OkxSpotConnector,
        {
            "/api/v5/public/instruments": load("spot_instruments.json"),
            "/api/v5/market/tickers": load("spot_tickers.json"),
        },
    )
    instruments = {i.symbol: i for i in await c.load_instruments()}
    btc = instruments["BTC-USDT"]
    assert (btc.base, btc.quote, btc.kind, btc.venue) == ("BTC", "USDT", InstrumentKind.SPOT, "okx")
    assert btc.tick_size == Decimal("0.1")
    assert btc.lot_size == Decimal("0.00000001")
    assert btc.min_qty == Decimal("0.00001")
    assert btc.active
    assert instruments["ETH-BTC"].quote == "BTC"
    assert c.rank_key(btc) > c.rank_key(instruments["ETH-BTC"]) > 0
    assert c._rest.calls[0] == ("/api/v5/public/instruments", {"instType": "SPOT"})


async def test_swap_instruments_linear_only_with_contract_size() -> None:
    c = make(
        OkxSwapConnector,
        {
            "/api/v5/public/instruments": load("swap_instruments.json"),
            "/api/v5/market/tickers": load("swap_tickers.json"),
        },
    )
    instruments = {i.symbol: i for i in await c.load_instruments()}
    assert set(instruments) == {"BTC-USDT-SWAP"}  # the coin-margined BTC-USD swap is skipped
    s = instruments["BTC-USDT-SWAP"]
    assert (s.base, s.quote, s.settle, s.kind) == ("BTC", "USDT", "USDT", InstrumentKind.PERPETUAL)
    assert s.contract_size == Decimal("0.01")
    assert not s.is_inverse
    assert s.lot_size == Decimal("0.01")
    assert s.min_qty == Decimal("0.01")
    assert c.rank_key(s) > 1e9  # base volume scaled to quote


async def test_api_errors() -> None:
    c = make(OkxSpotConnector, {"/api/v5/public/instruments": {"code": "51001", "msg": "bad", "data": []}})
    with pytest.raises(VenueError):
        await c.load_instruments()
    c = make(OkxSpotConnector, {"/api/v5/public/instruments": {"code": "50011", "msg": "Too many", "data": []}})
    with pytest.raises(RateLimitedError):
        await c.load_instruments()


# -- checksum and OkxBook -----------------------------------------------------------


def test_crc32_is_signed() -> None:
    assert crc32_signed("") == 0
    assert crc32_signed("abc") == 891568578  # 0x352441C2
    assert crc32_signed("The quick brown fox jumps over the lazy dog") == 1095738169  # 0x414FA339
    assert crc32_signed("a") == -390611389  # 0xE8B7BE43 has the top bit set


def with_checksum(entry: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``entry`` carrying the checksum of the book it produces, computed independently."""
    probe = OkxBook(L2Book("okx", "X"))
    probe.apply("snapshot", {**entry, "checksum": 0})
    return {**entry, "checksum": probe.checksum()}


def test_recorded_okx_stream_chains_and_ignores_zero_checksum() -> None:
    frames = book_frames()
    assert len(frames) >= 3
    assert {f["data"][0]["checksum"] for f in frames} == {0}  # OKX has deprecated the books checksum
    b = OkxBook(L2Book("okx", "BTC-USDT"))
    results = [b.apply(f["action"], f["data"][0]) for f in frames]
    assert results[0] is BookResult.SNAPSHOT
    assert set(results[1:]) == {BookResult.UPDATE}
    assert not b.book.is_crossed()
    assert b.seq_id == int(frames[-1]["data"][0]["seqId"])


def test_recorded_book_checksums_verify_when_present() -> None:
    """Replay the recorded stream with checksums computed over the strings OKX sent."""
    frames = copy.deepcopy(book_frames())
    reference = OkxBook(L2Book("okx", "BTC-USDT"))
    b = OkxBook(L2Book("okx", "BTC-USDT"))
    for f in frames:
        entry = f["data"][0]
        reference.apply(f["action"], entry)
        entry["checksum"] = reference.checksum()
        assert entry["checksum"] != 0
        assert b.apply(f["action"], entry) in (BookResult.SNAPSHOT, BookResult.UPDATE)


def test_corrupted_checksum_is_detected() -> None:
    frames = copy.deepcopy(book_frames())
    b = OkxBook(L2Book("okx", "BTC-USDT"))
    b.apply(frames[0]["action"], frames[0]["data"][0])
    reference = OkxBook(L2Book("okx", "BTC-USDT"))
    reference.apply(frames[0]["action"], frames[0]["data"][0])
    reference.apply("update", frames[1]["data"][0])
    frames[1]["data"][0]["checksum"] = reference.checksum() + 1
    assert b.apply("update", frames[1]["data"][0]) is BookResult.CHECKSUM_MISMATCH
    assert not b.synced
    assert b.book.is_empty()


def test_lost_level_is_detected_by_checksum() -> None:
    frames = copy.deepcopy(book_frames())
    b = OkxBook(L2Book("okx", "BTC-USDT"))
    b.apply(frames[0]["action"], frames[0]["data"][0])
    reference = OkxBook(L2Book("okx", "BTC-USDT"))
    reference.apply(frames[0]["action"], frames[0]["data"][0])
    reference.apply("update", frames[1]["data"][0])
    good = reference.checksum()
    # The venue's checksum covers a level that our copy of the update lost.
    frames[1]["data"][0]["asks"] = frames[1]["data"][0]["asks"][1:]
    frames[1]["data"][0]["checksum"] = good
    assert b.apply("update", frames[1]["data"][0]) is BookResult.CHECKSUM_MISMATCH


def test_prev_seq_id_break_is_a_gap() -> None:
    frames = book_frames()
    b = OkxBook(L2Book("okx", "BTC-USDT"))
    b.apply(frames[0]["action"], frames[0]["data"][0])
    skipped = copy.deepcopy(frames[2]["data"][0])  # prevSeqId points at the update we skipped
    assert b.apply("update", skipped) is BookResult.SEQUENCE_GAP
    assert not b.synced


def test_update_before_snapshot_is_ignored() -> None:
    b = OkxBook(L2Book("okx", "BTC-USDT"))
    assert b.apply("update", book_frames()[1]["data"][0]) is BookResult.IGNORED


def test_sequence_reset_after_maintenance_resyncs() -> None:
    frames = book_frames()
    b = OkxBook(L2Book("okx", "BTC-USDT"))
    snap = frames[0]["data"][0]
    b.apply("snapshot", snap)
    reset = copy.deepcopy(frames[1]["data"][0])
    reset["prevSeqId"], reset["seqId"] = snap["seqId"], "5"  # chains correctly, but seqId < prevSeqId
    assert b.apply("update", reset) is BookResult.SEQUENCE_GAP
    assert not b.synced


def test_heartbeat_update_with_equal_ids_is_accepted() -> None:
    frames = book_frames()
    b = OkxBook(L2Book("okx", "BTC-USDT"))
    snap = frames[0]["data"][0]
    b.apply("snapshot", snap)
    beat = {
        "asks": [],
        "bids": [],
        "ts": snap["ts"],
        "checksum": snap["checksum"],
        "seqId": snap["seqId"],
        "prevSeqId": snap["seqId"],
    }
    assert b.apply("update", beat) is BookResult.UPDATE


def test_checksum_uses_original_strings_and_interleaves() -> None:
    b = OkxBook(L2Book("okx", "X"))
    entry = {
        "bids": [["3366.8", "9", "0", "1"], ["3366.1", "7", "0", "1"]],
        "asks": [["3368.5", "2.00", "0", "1"], ["3368.6", "1", "0", "1"], ["3369", "5", "0", "1"]],
        "seqId": 1,
        "prevSeqId": -1,
        "ts": "1",
    }
    b.apply("snapshot", entry)
    expected = "3366.8:9:3368.5:2.00:3366.1:7:3368.6:1:3369:5"
    assert b.checksum() == crc32_signed(expected)


def test_crossed_book_is_rejected() -> None:
    b = OkxBook(L2Book("okx", "X"))
    entry = {"bids": [["101", "1", "0", "1"]], "asks": [["100", "1", "0", "1"]], "seqId": 1, "prevSeqId": -1}
    assert b.apply("snapshot", entry) is BookResult.CROSSED


def test_book_truncated_to_400_levels_and_raw_pruned() -> None:
    b = OkxBook(L2Book("okx", "X"))
    bids = [[str(1000 - i), "1", "0", "1"] for i in range(405)]
    b.apply("snapshot", {"bids": bids, "asks": [["2000", "1", "0", "1"]], "seqId": 1, "prevSeqId": -1})
    assert len(b.book.bids) == 400
    assert len(b._raw_bids) == 400


# -- connector ----------------------------------------------------------------------


async def test_connector_publishes_recorded_stream_with_checksums() -> None:
    c, shard, ws = setup(OkxSpotConnector)
    await c._on_open(shard, ws)
    assert ws.sent == [{"op": "subscribe", "args": [{"channel": "books", "instId": "BTC-USDT"}]}]
    assert c.state is VenueState.SYNCING
    frames = book_frames()
    for i, frame in enumerate(frames):
        await c.handle_message(shard, json.dumps(frame), 10 + i)
    books: list[BookUpdate] = drain(c.test_books)
    assert len(books) == len(frames)
    assert books[-1].seq == int(frames[-1]["data"][0]["seqId"])
    assert books[-1].exchange_ts_ns == int(frames[-1]["data"][0]["ts"]) * 1_000_000
    assert len(books[-1].bids) == 20
    assert c.state is VenueState.HEALTHY
    assert c.checksum_failures == 0


async def test_checksum_mismatch_suppresses_publishing_and_resubscribes() -> None:
    c, shard, ws = setup(OkxSpotConnector)
    await c._on_open(shard, ws)
    frames = copy.deepcopy(book_frames())
    await c.handle_message(shard, json.dumps(frames[0]), 1)
    ws.sent.clear()
    drain(c.test_books)
    frames[1]["data"][0]["checksum"] = 123456789  # OKX sent a checksum our book does not match
    await c.handle_message(shard, json.dumps(frames[1]), 2)
    assert drain(c.test_books) == []
    assert c.checksum_failures == 1
    assert c.state is VenueState.DEGRADED
    arg = {"channel": "books", "instId": "BTC-USDT"}
    assert ws.sent == [{"op": "unsubscribe", "args": [arg]}, {"op": "subscribe", "args": [arg]}]
    # The following update (valid on its own) is ignored until a new snapshot arrives.
    await c.handle_message(shard, json.dumps(frames[2]), 3)
    assert drain(c.test_books) == []
    await c.handle_message(shard, json.dumps(frames[0]), 4)
    assert len(drain(c.test_books)) == 1
    assert c.state is VenueState.HEALTHY


async def test_sequence_gap_resubscribes() -> None:
    c, shard, ws = setup(OkxSpotConnector)
    await c._on_open(shard, ws)
    frames = book_frames()
    await c.handle_message(shard, json.dumps(frames[0]), 1)
    drain(c.test_books)
    await c.handle_message(shard, json.dumps(frames[2]), 2)  # frames[1] lost
    assert drain(c.test_books) == []
    assert c.resync_count == 1
    assert c.state is VenueState.DEGRADED
    assert len(ws.sent) == 3  # subscribe on open, then unsubscribe and subscribe


async def test_pong_events_and_garbage_are_ignored() -> None:
    c, shard, ws = setup(OkxSpotConnector)
    await c._on_open(shard, ws)
    await c.handle_message(shard, "pong", 1)
    await c.handle_message(shard, "not json", 1)
    await c.handle_message(shard, json.dumps({"event": "subscribe", "arg": {"channel": "books"}}), 1)
    await c.handle_message(shard, json.dumps({"event": "notice", "code": "64010", "msg": "port"}), 1)
    assert drain(c.test_books) == []
    await c.handle_message(shard, json.dumps({"event": "error", "code": "60012", "msg": "bad request"}), 1)
    assert c.state is VenueState.DEGRADED


async def test_upgrade_notice_forces_reconnect() -> None:
    c, shard, _ws = setup(OkxSpotConnector)
    with pytest.raises(ConnectionError):
        await c.handle_message(shard, json.dumps({"event": "notice", "code": "64008", "msg": "closing"}), 1)


async def test_reconnect_resets_state() -> None:
    c, shard, ws = setup(OkxSpotConnector)
    await c._on_open(shard, ws)
    frames = book_frames()
    await c.handle_message(shard, json.dumps(frames[0]), 1)
    drain(c.test_books)
    await c._on_open(shard, ws)
    assert c._books["BTC-USDT"].book.is_empty()
    await c.handle_message(shard, json.dumps(frames[1]), 2)  # update with no snapshot
    assert drain(c.test_books) == []


async def test_subscription_batches_are_paced() -> None:
    c = make(OkxSpotConnector)
    c._prepare([f"A{i}-USDT" for i in range(45)])
    ws = FakeWs()
    task = asyncio.create_task(c._on_open(c._shards[0], ws))
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(ws.sent) == 1  # waiting on the clock before the second batch
    for step in range(1, 4):
        c.ctx.clock.advance_to(c.now_ns() + int(okx.SUBSCRIBE_PAUSE_S * 1e9) + 1)
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(ws.sent) == min(step + 1, 3)
    await task
    assert [len(m["args"]) for m in ws.sent] == [20, 20, 5]


# -- funding ------------------------------------------------------------------------


def swap_connector() -> tuple[Any, Any, FakeWs]:
    c = make(OkxSwapConnector)
    c._index_id["BTC-USDT-SWAP"] = "BTC-USDT"
    c._prepare(["BTC-USDT-SWAP"])
    shard = c._shards[0]
    ws = FakeWs()
    shard.ws = ws
    return c, shard, ws


async def test_swap_subscribes_books_funding_mark_and_index() -> None:
    c, shard, ws = swap_connector()
    await c._on_open(shard, ws)
    (msg,) = ws.sent
    assert msg["args"] == [
        {"channel": "books", "instId": "BTC-USDT-SWAP"},
        {"channel": "funding-rate", "instId": "BTC-USDT-SWAP"},
        {"channel": "mark-price", "instId": "BTC-USDT-SWAP"},
        {"channel": "index-tickers", "instId": "BTC-USDT"},
    ]


async def test_swap_funding_from_recorded_messages() -> None:
    c, shard, ws = swap_connector()
    await c._on_open(shard, ws)
    frames = [m for m in load("swap_ws_funding.json") if "data" in m]
    index = {
        "arg": {"channel": "index-tickers", "instId": "BTC-USDT"},
        "data": [{"instId": "BTC-USDT", "idxPx": "60100.5", "ts": "1"}],
    }
    for i, frame in enumerate([index, *frames]):
        await c.handle_message(shard, json.dumps(frame), 500 + i)
    (f,) = drain(c.test_funding)
    raw = next(m for m in frames if m["arg"]["channel"] == "funding-rate")["data"][0]
    mark = next(m for m in frames if m["arg"]["channel"] == "mark-price")["data"][0]
    assert isinstance(f, FundingUpdate)
    assert (f.venue, f.symbol) == ("okx_swap", "BTC-USDT-SWAP")
    assert f.rate == Decimal(raw["fundingRate"])
    assert f.interval_s == 8 * 3600
    assert f.next_funding_ns == int(raw["fundingTime"]) * 1_000_000
    assert f.mark_price == Decimal(mark["markPx"])
    assert f.index_price == Decimal("60100.5")
    assert f.predicted_rate is None  # OKX leaves nextFundingRate empty


async def test_swap_funding_predicted_rate_and_unknown_symbol() -> None:
    c, _shard, _ws = swap_connector()
    entry = {
        "instId": "BTC-USDT-SWAP",
        "fundingRate": "-0.0001",
        "nextFundingRate": "0.0002",
        "fundingTime": "1796198400000",
        "nextFundingTime": "1796212800000",
    }
    f = c.parse_funding(entry, 1)
    assert f.predicted_rate == Decimal("0.0002")
    assert f.interval_s == 4 * 3600
    assert c.parse_funding({**entry, "instId": "ETH-USDT-SWAP"}, 1) is None


async def test_swap_books_publish_like_spot() -> None:
    c, shard, ws = swap_connector()
    await c._on_open(shard, ws)
    msg = {
        "arg": {"channel": "books", "instId": "BTC-USDT-SWAP"},
        "action": "snapshot",
        "data": [
            {
                "asks": [["101", "5", "0", "1"]],
                "bids": [["100", "7", "0", "1"]],
                "ts": "1750000000000",
                "seqId": 9,
                "prevSeqId": -1,
            }
        ],
    }
    # Compute the checksum the way OKX does for this tiny book.
    msg["data"][0]["checksum"] = crc32_signed("100:7:101:5")
    await c.handle_message(shard, json.dumps(msg), 5)
    (book,) = drain(c.test_books)
    assert book.symbol == "BTC-USDT-SWAP"
    assert book.bids[0] == (Decimal("100"), Decimal("7"))


# -- sockets ------------------------------------------------------------------------


class FakeSocket:
    instances: ClassVar[list[FakeSocket]] = []

    def __init__(self, name: str, url: str, **kw: Any) -> None:
        self.name, self.url, self.settings = name, url, kw["settings"]
        FakeSocket.instances.append(self)

    async def run(self) -> None:
        return None


async def test_sockets_split_and_use_app_ping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(okx, "ResilientWebSocket", FakeSocket)
    FakeSocket.instances = []
    c = make(OkxSwapConnector)
    await c.stream(
        [make_instrument("okx_swap", f"A{i}-USDT-SWAP") for i in range(OkxSwapConnector.symbols_per_socket + 1)]
    )
    assert len(FakeSocket.instances) == 2
    s = FakeSocket.instances[0]
    assert s.url == "wss://ws.okx.com:8443/ws/v5/public"
    assert s.settings.app_ping_payload == "ping"
    assert s.settings.ping_interval_s is None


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
async def test_live_okx_spot() -> None:
    c = live_connector(OkxSpotConnector, quotes=["USDT"])
    books, _, first = await run_live(c, 15, False)
    assert_valid_books(books)
    assert 0 <= first <= 15
    assert c.checksum_failures == 0
    print(f"okx: first book after {first:.1f}s, {len(books)} books, symbols={sorted({b.symbol for b in books})}")


@pytest.mark.live
async def test_live_okx_swap() -> None:
    c = live_connector(OkxSwapConnector, quotes=["USDT"], kinds=["perpetual"])
    books, funding, first = await run_live(c, 15, True)
    assert_valid_books(books)
    assert funding
    assert funding[0].mark_price
    assert c.checksum_failures == 0
    print(f"okx_swap: first book after {first:.1f}s, {len(books)} books, {len(funding)} funding updates")
