"""KuCoin connector tests: parsing, sequence sync, gap handling and a live check."""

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
from arbiter.core.enums import VenueState
from arbiter.core.events import Topic
from arbiter.core.models import BookUpdate, VenueStatusUpdate
from arbiter.venues.base import ConnectorContext
from arbiter.venues.crypto.kucoin import KucoinConnector, _SymbolSync

FIX = Path(__file__).parent.parent / "fixtures" / "kucoin"
SYM = "BTC-USDT"


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text())


class FakeWs:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, message: Any) -> None:
        self.sent.append(message)


class FakeHttp:
    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes

    async def get_json(self, path: str, params: Any = None, **kw: Any) -> Any:
        return self.routes[path]


class Rig:
    def __init__(self) -> None:
        self.bus = EventBus()
        self.books = self.bus.subscribe(Topic.BOOK, "t")
        self.status = self.bus.subscribe(Topic.VENUE_STATUS, "s")
        ctx = ConnectorContext(bus=self.bus, clock=SimulatedClock(1_750_000_000_000_000_000), config=VenueConfig())
        self.conn = KucoinConnector(ctx)
        self.snapshots: list[str] = []
        self.conn.start_snapshot = self.snapshots.append  # type: ignore[method-assign]
        from arbiter.marketdata.l2book import L2Book

        self.conn._books = {SYM: L2Book("kucoin", SYM)}
        self.conn._sync = {SYM: _SymbolSync()}

    def published(self) -> list[BookUpdate]:
        out = []
        while (e := self.books.get_nowait()) is not None:
            out.append(e)
        return out

    def states(self) -> list[VenueState]:
        out = []
        while (e := self.status.get_nowait()) is not None:
            assert isinstance(e, VenueStatusUpdate)
            out.append(e.state)
        return out

    def push(self, start: int, end: int, bids: list[list[str]], asks: list[list[str]]) -> dict[str, Any]:
        return {
            "sequenceStart": start,
            "sequenceEnd": end,
            "symbol": SYM,
            "changes": {"asks": asks, "bids": bids},
            "time": 1796188429000,
        }


def test_parse_symbols_and_ranking() -> None:
    rig = Rig()
    payload = load("symbols.json")
    payload["data"][-1]["enableTrading"] = False
    instruments = rig.conn.parse_symbols(payload)
    by_symbol = {i.symbol: i for i in instruments}
    btc = by_symbol["BTC-USDT"]
    assert (btc.base, btc.quote) == ("BTC", "USDT")
    assert btc.tick_size > 0
    assert btc.lot_size > 0
    assert btc.active
    assert not instruments[-1].active
    rig.conn._volumes = rig.conn.parse_volumes(load("tickers.json"))
    assert rig.conn.rank_key(btc) > rig.conn.rank_key(by_symbol["ETH-BTC"]) > 0


async def test_load_instruments_uses_rest() -> None:
    rig = Rig()
    rig.conn._client = FakeHttp(  # type: ignore[assignment]
        {"/api/v2/symbols": load("symbols.json"), "/api/v1/market/allTickers": load("tickers.json")}
    )
    instruments = await rig.conn.load_instruments()
    assert {i.symbol for i in instruments} >= {"BTC-USDT", "ETH-USDT"}
    assert rig.conn._volumes["BTC-USDT"] > 0


def test_snapshot_then_buffered_pushes_straddle() -> None:
    """Pushes at or below the snapshot sequence are dropped; the straddling one is applied."""
    rig = Rig()
    snap = load("snapshot.json")["data"]
    seq = int(snap["sequence"])
    # Arrives before the snapshot: buffered, not published.
    rig.conn.on_l2update(rig.push(seq - 10, seq - 5, [["60146.5", "99", str(seq - 6)]], []), 1)
    rig.conn.on_l2update(
        rig.push(
            seq - 2,
            seq + 3,
            [["60146.5", "0.5", str(seq + 1)], ["60100", "1", str(seq - 1)]],
            [["60146.6", "0", str(seq + 2)]],
        ),
        2,
    )
    assert rig.published() == []
    assert rig.conn.apply_snapshot(SYM, snap) is True
    (book,) = rig.published()
    assert book.bids[0] == (Decimal("60146.5"), Decimal("0.5"))  # change seq > snapshot
    assert (Decimal("60100"), Decimal("1")) not in book.bids  # change seq <= snapshot: ignored
    assert book.asks[0][0] == Decimal("60147.5")  # 60146.6 removed
    assert book.seq == seq + 3
    assert book.exchange_ts_ns == 1796188429000 * 1_000_000
    assert rig.snapshots == []


def test_live_pushes_must_be_contiguous() -> None:
    rig = Rig()
    snap = load("snapshot.json")["data"]
    seq = int(snap["sequence"])
    rig.conn.apply_snapshot(SYM, snap)
    rig.published()
    rig.conn.on_l2update(rig.push(seq + 1, seq + 1, [["60146.55", "2", str(seq + 1)]], []), 3)
    (book,) = rig.published()
    assert book.bids[0][0] == Decimal("60146.55")
    # Duplicate (already applied) push is ignored silently.
    rig.conn.on_l2update(rig.push(seq + 1, seq + 1, [["60146.8", "2", str(seq + 1)]], []), 4)
    assert rig.published() == []
    assert rig.snapshots == []


def test_sequence_gap_suppresses_publishing_and_resyncs() -> None:
    rig = Rig()
    snap = load("snapshot.json")["data"]
    seq = int(snap["sequence"])
    rig.conn.apply_snapshot(SYM, snap)
    rig.published()
    rig.states()
    rig.conn.on_l2update(rig.push(seq + 5, seq + 6, [["60146.7", "2", str(seq + 5)]], []), 5)
    assert rig.published() == []
    assert rig.snapshots == [SYM]
    assert rig.conn.resync_count == 1
    assert VenueState.DEGRADED in rig.states()
    assert rig.conn._books[SYM].is_empty()
    # Pushes during the resync are buffered, never published.
    rig.conn.on_l2update(rig.push(seq + 7, seq + 7, [], [["60150", "1", str(seq + 7)]]), 6)
    assert rig.published() == []
    # The new snapshot is older than the buffered push, so it is rejected and the buffer kept.
    assert rig.conn.apply_snapshot(SYM, snap) is False
    assert len(rig.conn._sync[SYM].buffer) == 1
    # A newer snapshot syncs and replays the buffer.
    newer = dict(snap, sequence=str(seq + 6))
    assert rig.conn.apply_snapshot(SYM, newer) is True
    assert rig.published()
    rig.conn.on_l2update(rig.push(seq + 8, seq + 8, [], []), 7)
    assert [b.seq for b in rig.published()] == [seq + 8]


def test_crossed_book_triggers_resync() -> None:
    rig = Rig()
    snap = load("snapshot.json")["data"]
    seq = int(snap["sequence"])
    rig.conn.apply_snapshot(SYM, snap)
    rig.published()
    rig.conn.on_l2update(rig.push(seq + 1, seq + 1, [["70000", "1", str(seq + 1)]], []), 3)
    assert rig.published() == []
    assert rig.snapshots == [SYM]


async def test_welcome_subscribes_level2_and_starts_snapshot() -> None:
    rig = Rig()
    ws = FakeWs()
    msg = json.dumps({"id": "x", "type": "welcome"})
    await rig.conn.handle_message(ws, msg, 1, [SYM])  # type: ignore[arg-type]
    assert ws.sent[0]["topic"] == f"/market/level2:{SYM}"
    assert ws.sent[0]["type"] == "subscribe"
    assert rig.snapshots == [SYM]
    # Ack and pong are ignored without error.
    await rig.conn.handle_message(ws, json.dumps({"type": "ack", "id": "x"}), 2, [SYM])  # type: ignore[arg-type]
    await rig.conn.handle_message(ws, "not json", 3, [SYM])  # type: ignore[arg-type]


async def test_ws_url_factory_fetches_token() -> None:
    rig = Rig()

    class Post:
        async def request_json(self, method: str, path: str, **kw: Any) -> Any:
            assert (method, path) == ("POST", "/api/v1/bullet-public")
            return load("bullet.json")

    rig.conn._client = Post()  # type: ignore[assignment]
    url = await rig.conn._fetch_ws_url()
    assert url.startswith("wss://ws-api-spot.kucoin.com/?token=REDACTED&connectId=")


@pytest.mark.live
async def test_live_kucoin_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "live")
    conn = KucoinConnector(ConnectorContext(bus=bus, clock=LiveClock(), config=VenueConfig(max_symbols=2, depth=10)))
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
