"""Crypto.com connector tests: parsing, snapshot/delta sync, gap handling and a live check."""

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
from arbiter.venues.crypto.cryptocom import CryptocomConnector

FIX = Path(__file__).parent.parent / "fixtures" / "cryptocom"
SYM = "BTC_USDT"


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text())


def ws_lines() -> list[str]:
    return [line for line in (FIX / "ws_book.jsonl").read_text().splitlines() if line.strip()]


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
        self.conn = CryptocomConnector(ctx)
        self.conn._books = {SYM: L2Book("cryptocom", SYM)}
        self.ws = FakeWs()

    async def feed(self, message: str | dict[str, Any], ts: int = 1) -> None:
        text = message if isinstance(message, str) else json.dumps(message)
        await self.conn.handle_message(self.ws, text, ts)  # type: ignore[arg-type]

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


def update_msg(u: int, pu: int, bids: list[list[str]], asks: list[list[str]]) -> dict[str, Any]:
    return {
        "id": -1,
        "method": "subscribe",
        "code": 0,
        "result": {
            "instrument_name": SYM,
            "subscription": f"book.{SYM}.50",
            "channel": "book.update",
            "depth": 50,
            "data": [{"update": {"bids": bids, "asks": asks}, "t": 1796188443551, "u": u, "pu": pu}],
        },
    }


def test_parse_instruments_keeps_only_spot() -> None:
    rig = Rig()
    payload = load("instruments.json")
    payload["result"]["data"][-1]["tradable"] = False
    instruments = rig.conn.parse_instruments(payload)
    assert all(i.symbol != "BTCUSD-PERP" for i in instruments)
    btc = next(i for i in instruments if i.symbol == "BTC_USDT")
    assert (btc.base, btc.quote) == ("BTC", "USDT")
    assert btc.tick_size == Decimal("0.01")
    assert btc.lot_size == Decimal("0.00001")
    assert btc.active
    assert not instruments[-1].active
    rig.conn._volumes = rig.conn.parse_tickers(load("tickers.json"))
    assert rig.conn.rank_key(btc) > 0


async def test_load_instruments_uses_rest() -> None:
    rig = Rig()
    rig.conn._client = FakeHttp(  # type: ignore[assignment]
        {
            "/exchange/v1/public/get-instruments": load("instruments.json"),
            "/exchange/v1/public/get-tickers": load("tickers.json"),
        }
    )
    instruments = await rig.conn.load_instruments()
    assert "BTC_USDT" in {i.symbol for i in instruments}
    assert rig.conn._volumes["BTC_USDT"] > 0


async def test_real_session_snapshot_then_updates() -> None:
    """Replay a captured session: heartbeat answered, snapshot published, deltas applied in order."""
    rig = Rig()
    for line in ws_lines():
        await rig.feed(line)
    assert rig.ws.sent == [{"id": json.loads(ws_lines()[0])["id"], "method": "public/respond-heartbeat"}]
    books = rig.published()
    assert len(books) == 4  # snapshot + three updates
    assert all(b.bids[0][0] < b.asks[0][0] for b in books)
    assert books[0].exchange_ts_ns is not None
    assert books[-1].seq is not None
    assert books[-1].seq > books[0].seq  # type: ignore[operator]
    assert rig.conn.resync_count == 0


async def test_delta_semantics() -> None:
    rig = Rig()
    snapshot = {
        "id": -1,
        "method": "subscribe",
        "code": 0,
        "result": {
            "instrument_name": SYM,
            "channel": "book",
            "data": [
                {
                    "bids": [["99", "1", "1"], ["98", "2", "1"]],
                    "asks": [["101", "1", "1"], ["102", "2", "1"]],
                    "t": 1796188443000,
                    "u": 100,
                }
            ],
        },
    }
    await rig.feed(snapshot)
    rig.published()
    await rig.feed(update_msg(110, 100, [["99", "0", "0"], ["97", "5", "1"]], [["101", "3", "2"]]))
    (book,) = rig.published()
    assert book.bids == ((Decimal(98), Decimal(2)), (Decimal(97), Decimal(5)))
    assert book.asks[0] == (Decimal(101), Decimal(3))
    assert book.seq == 110


async def test_sequence_gap_resyncs_and_suppresses_publishing() -> None:
    rig = Rig()
    lines = ws_lines()
    for line in lines[:3]:  # heartbeat, ack, snapshot
        await rig.feed(line)
    rig.published()
    rig.states()
    rig.ws.sent.clear()
    last_u = rig.conn._last_u[SYM]
    await rig.feed(update_msg(last_u + 50, last_u + 40, [["1", "1", "1"]], []))  # pu does not match
    assert rig.published() == []
    assert rig.conn.resync_count == 1
    assert VenueState.DEGRADED in rig.states()
    assert [m["method"] for m in rig.ws.sent] == ["unsubscribe", "subscribe"]
    assert rig.ws.sent[1]["params"]["channels"] == [f"book.{SYM}.50"]
    assert rig.conn._books[SYM].is_empty()
    # Deltas that arrive before the new snapshot are ignored.
    await rig.feed(update_msg(last_u + 60, last_u + 50, [["1", "1", "1"]], []))
    assert rig.published() == []
    assert rig.conn.resync_count == 1


async def test_crossed_book_resyncs() -> None:
    rig = Rig()
    for line in ws_lines()[:3]:
        await rig.feed(line)
    rig.published()
    last_u = rig.conn._last_u[SYM]
    await rig.feed(update_msg(last_u + 1, last_u, [["999999", "1", "1"]], []))
    assert rig.published() == []
    assert rig.conn.resync_count == 1


async def test_errors_and_unknown_messages_are_ignored() -> None:
    rig = Rig()
    await rig.feed({"id": 1, "method": "subscribe", "code": 10004, "message": "BAD_REQUEST"})
    await rig.feed("not json")
    await rig.feed(update_msg(5, 4, [], []))  # delta before any snapshot
    assert rig.published() == []
    assert rig.conn.resync_count == 0


@pytest.mark.live
async def test_live_cryptocom_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "live")
    conn = CryptocomConnector(ConnectorContext(bus=bus, clock=LiveClock(), config=VenueConfig(max_symbols=2, depth=10)))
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
