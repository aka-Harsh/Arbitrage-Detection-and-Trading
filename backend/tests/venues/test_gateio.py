"""Gate.io connector tests: parsing, snapshot sync, gap handling and a live check."""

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
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext
from arbiter.venues.crypto.gateio import GateioConnector, _SymbolSync

FIX = Path(__file__).parent.parent / "fixtures" / "gateio"
SYM = "BTC_USDT"


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text())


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
        self.conn = GateioConnector(ctx)
        self.snapshots: list[str] = []
        self.conn.start_snapshot = self.snapshots.append  # type: ignore[method-assign]
        self.conn._books = {SYM: L2Book("gateio", SYM)}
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

    def message(self, first: int, last: int, bids: list[list[str]], asks: list[list[str]]) -> str:
        return json.dumps(
            {
                "time": 1796188430,
                "channel": "spot.order_book_update",
                "event": "update",
                "result": {
                    "t": 1796188430123,
                    "e": "depthUpdate",
                    "s": SYM,
                    "U": first,
                    "u": last,
                    "b": bids,
                    "a": asks,
                },
            }
        )


def test_parse_pairs_and_ranking() -> None:
    rig = Rig()
    rows = load("currency_pairs.json")
    rows[-1]["trade_status"] = "untradable"
    instruments = rig.conn.parse_pairs(rows)
    btc = next(i for i in instruments if i.symbol == "BTC_USDT")
    assert (btc.base, btc.quote) == ("BTC", "USDT")
    assert btc.tick_size == Decimal("0.1")
    assert btc.lot_size == Decimal("0.000001")
    assert btc.min_qty == Decimal("0.000001")
    assert btc.min_notional == Decimal(3)
    assert btc.active
    assert not instruments[-1].active
    rig.conn._volumes = rig.conn.parse_tickers(load("tickers.json"))
    assert rig.conn.rank_key(btc) > 0


async def test_load_instruments_uses_rest() -> None:
    rig = Rig()
    rig.conn._client = FakeHttp(  # type: ignore[assignment]
        {"/api/v4/spot/currency_pairs": load("currency_pairs.json"), "/api/v4/spot/tickers": load("tickers.json")}
    )
    instruments = await rig.conn.load_instruments()
    assert "BTC_USDT" in {i.symbol for i in instruments}
    assert rig.conn._volumes["BTC_USDT"] > 0


def test_snapshot_then_buffered_updates() -> None:
    """Updates with u <= id are dropped; the first applied one must satisfy U <= id+1 <= u."""
    rig = Rig()
    snap = load("order_book.json")
    sid = snap["id"]
    rig.conn.handle_message(rig.message(sid - 20, sid - 5, [["60132.5", "99"]], []), 1)
    rig.conn.handle_message(rig.message(sid - 4, sid + 6, [["60132.5", "0.7"]], [["60132.6", "0"]]), 2)
    rig.conn.handle_message(rig.message(sid + 7, sid + 9, [["60131", "1"]], []), 3)
    assert rig.published() == []
    assert rig.conn.apply_snapshot(SYM, snap) is True
    (book,) = rig.published()
    assert book.bids[0] == (Decimal("60132.5"), Decimal("0.7"))
    assert (Decimal("60131"), Decimal(1)) in book.bids
    assert book.asks[0][0] == Decimal("60132.7")
    assert book.seq == sid + 9
    assert book.exchange_ts_ns == 1796188430123 * 1_000_000
    assert rig.snapshots == []


def test_stale_snapshot_is_rejected_and_buffer_kept() -> None:
    rig = Rig()
    snap = load("order_book.json")
    sid = snap["id"]
    rig.conn.handle_message(rig.message(sid + 50, sid + 60, [["60132.5", "1"]], []), 1)
    assert rig.conn.apply_snapshot(SYM, snap) is False
    assert len(rig.conn._sync[SYM].buffer) == 1
    assert rig.published() == []
    assert rig.conn._books[SYM].is_empty()


def test_gap_suppresses_publishing_and_resyncs() -> None:
    rig = Rig()
    snap = load("order_book.json")
    sid = snap["id"]
    rig.conn.apply_snapshot(SYM, snap)
    rig.conn.handle_message(rig.message(sid + 1, sid + 4, [["60132.4", "1"]], []), 1)
    assert len(rig.published()) == 2
    rig.states()
    # U must equal previous u + 1; here ids sid+5 .. are skipped.
    rig.conn.handle_message(rig.message(sid + 8, sid + 9, [["60132.3", "1"]], []), 2)
    assert rig.published() == []
    assert rig.snapshots == [SYM]
    assert rig.conn.resync_count == 1
    assert VenueState.DEGRADED in rig.states()
    assert rig.conn._books[SYM].is_empty()
    # Contiguous updates are accepted again only after the next snapshot.
    rig.conn.handle_message(rig.message(sid + 10, sid + 11, [["60132.3", "1"]], []), 3)
    assert rig.published() == []
    newer = dict(snap, id=sid + 9)
    assert rig.conn.apply_snapshot(SYM, newer) is True
    assert rig.published()[-1].seq == sid + 11


def test_non_book_messages_are_ignored() -> None:
    rig = Rig()
    rig.conn.handle_message(json.dumps({"channel": "spot.pong", "event": "", "result": None}), 1)
    rig.conn.handle_message(
        json.dumps({"channel": "spot.order_book_update", "event": "subscribe", "result": {"status": "success"}}), 2
    )
    rig.conn.handle_message("garbage", 3)
    assert rig.published() == []


@pytest.mark.live
async def test_live_gateio_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "live")
    conn = GateioConnector(ConnectorContext(bus=bus, clock=LiveClock(), config=VenueConfig(max_symbols=2, depth=10)))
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
