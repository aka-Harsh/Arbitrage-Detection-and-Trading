"""Bitget connector tests: parsing, snapshot/delta sync, checksum, gap handling and a live check."""

from __future__ import annotations

import asyncio
import json
import zlib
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
from arbiter.venues.crypto.bitget import BitgetConnector, book_checksum

FIX = Path(__file__).parent.parent / "fixtures" / "bitget"
SYM = "BTCUSDT"


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text())


def ws_lines() -> list[str]:
    return [line for line in (FIX / "ws_books.jsonl").read_text().splitlines() if line.strip()]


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
        self.conn = BitgetConnector(ctx)
        self.conn._books = {SYM: L2Book("bitget", SYM)}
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


def msg(
    action: str,
    bids: list[list[str]],
    asks: list[list[str]],
    seq: int,
    pseq: int,
    checksum: int | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {"bids": bids, "asks": asks, "ts": "1796188298049", "seq": seq, "pseq": pseq}
    if checksum is not None:
        data["checksum"] = checksum
    return {"action": action, "arg": {"instType": "SPOT", "channel": "books", "instId": SYM}, "data": [data]}


def reference_checksum(bids: list[list[str]], asks: list[list[str]]) -> int:
    """Independent implementation of the documented algorithm on raw strings."""
    parts: list[str] = []
    for i in range(25):
        if i < len(bids):
            parts += bids[i]
        if i < len(asks):
            parts += asks[i]
    value = zlib.crc32(":".join(parts).encode())
    return value - (1 << 32) if value >= 1 << 31 else value


def test_parse_symbols() -> None:
    rig = Rig()
    payload = load("symbols.json")
    payload["data"].append(dict(payload["data"][0], symbol="XXXUSDT", baseCoin="xxx", status="halt", areaSymbol="yes"))
    instruments = rig.conn.parse_symbols(payload)
    btc = next(i for i in instruments if i.symbol == "BTCUSDT")
    assert (btc.base, btc.quote) == ("BTC", "USDT")
    assert btc.tick_size == Decimal("0.01")
    assert btc.lot_size == Decimal("0.000001")
    assert btc.min_notional == Decimal(1)
    assert btc.active
    eth = next(i for i in instruments if i.symbol == "ETHBTC")
    assert eth.min_notional == Decimal(0)  # minTradeUSDT is not a BTC amount
    halted = instruments[-1]
    assert not halted.active
    assert halted.base == "XXX"
    assert halted.tags == ("innovation",)
    rig.conn._volumes = rig.conn.parse_tickers(load("tickers.json"))
    assert rig.conn.rank_key(btc) > 0
    assert rig.conn.rank_key(halted) == 0


async def test_load_instruments_uses_rest() -> None:
    rig = Rig()
    rig.conn._client = FakeHttp(  # type: ignore[assignment]
        {"/api/v2/spot/public/symbols": load("symbols.json"), "/api/v2/spot/market/tickers": load("tickers.json")}
    )
    instruments = await rig.conn.load_instruments()
    assert "BTCUSDT" in {i.symbol for i in instruments}
    assert rig.conn._volumes["BTCUSDT"] > 0


def test_book_checksum_matches_reference_on_unusual_numbers() -> None:
    bids = [["60000.10", "0.0000001"], ["59999", "1.50"]]
    asks = [["60001", "2"], ["60002.5", "0.00010"]]
    book = L2Book("bitget", SYM)
    book.apply_snapshot(
        [(Decimal(p), Decimal(s)) for p, s in bids],
        [(Decimal(p), Decimal(s)) for p, s in asks],
    )
    assert book_checksum(book) == reference_checksum(bids, asks)


async def test_real_session_snapshot_then_updates() -> None:
    rig = Rig()
    for line in ws_lines():
        await rig.feed(line)
    books = rig.published()
    assert len(books) == len(ws_lines())
    assert all(b.bids[0][0] < b.asks[0][0] for b in books)
    assert books[0].exchange_ts_ns is not None
    assert [b.seq for b in books] == sorted(b.seq for b in books if b.seq is not None)
    assert rig.conn.resync_count == 0
    await rig.feed("pong")
    assert rig.published() == []


async def test_snapshot_update_and_valid_checksum() -> None:
    rig = Rig()
    bids = [["100", "1"], ["99", "2"]]
    asks = [["101", "1.5"], ["102", "3"]]
    await rig.feed(msg("snapshot", bids, asks, seq=10, pseq=0, checksum=reference_checksum(bids, asks)))
    # Update: remove bid 100, add bid 98, change ask 101.
    new_bids = [["99", "2"], ["98", "4"]]
    new_asks = [["101", "0.5"], ["102", "3"]]
    await rig.feed(
        msg(
            "update",
            [["100", "0"], ["98", "4"]],
            [["101", "0.5"]],
            seq=15,
            pseq=10,
            checksum=reference_checksum(new_bids, new_asks),
        )
    )
    first, second = rig.published()
    assert first.bids[0] == (Decimal(100), Decimal(1))
    assert second.bids == ((Decimal(99), Decimal(2)), (Decimal(98), Decimal(4)))
    assert second.asks[0] == (Decimal(101), Decimal("0.5"))
    assert second.seq == 15
    assert rig.conn.resync_count == 0


async def test_checksum_mismatch_resyncs_and_suppresses_publishing() -> None:
    rig = Rig()
    bids = [["100", "1"]]
    asks = [["101", "1"]]
    await rig.feed(msg("snapshot", bids, asks, seq=10, pseq=0))
    rig.published()
    rig.states()
    await rig.feed(msg("update", [["99", "1"]], [], seq=11, pseq=10, checksum=12345))
    assert rig.published() == []
    assert rig.conn.resync_count == 1
    assert VenueState.DEGRADED in rig.states()
    assert [m["op"] for m in rig.ws.sent] == ["unsubscribe", "subscribe"]
    assert rig.conn._books[SYM].is_empty()
    # Stale updates before the fresh snapshot are ignored, then the snapshot recovers.
    await rig.feed(msg("update", [["98", "1"]], [], seq=12, pseq=11))
    assert rig.published() == []
    assert rig.conn.resync_count == 1
    await rig.feed(msg("snapshot", bids, asks, seq=20, pseq=0))
    assert len(rig.published()) == 1


async def test_sequence_gap_resyncs() -> None:
    rig = Rig()
    await rig.feed(msg("snapshot", [["100", "1"]], [["101", "1"]], seq=10, pseq=0))
    rig.published()
    await rig.feed(msg("update", [["99", "1"]], [], seq=30, pseq=25))  # pseq != 10
    assert rig.published() == []
    assert rig.conn.resync_count == 1
    assert rig.ws.sent[1]["args"] == [{"instType": "SPOT", "channel": "books", "instId": SYM}]


async def test_crossed_book_resyncs() -> None:
    rig = Rig()
    await rig.feed(msg("snapshot", [["100", "1"]], [["101", "1"]], seq=10, pseq=0))
    rig.published()
    await rig.feed(msg("update", [["105", "1"]], [], seq=11, pseq=10))
    assert rig.published() == []
    assert rig.conn.resync_count == 1


async def test_control_messages_ignored() -> None:
    rig = Rig()
    await rig.feed({"event": "subscribe", "arg": {"instType": "SPOT", "channel": "books", "instId": SYM}})
    await rig.feed({"event": "error", "code": 30003, "msg": "instType:SPOT,channel:books,instId:XXX doesn't exist"})
    await rig.feed("garbage")
    assert rig.published() == []


@pytest.mark.live
async def test_live_bitget_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "live")
    conn = BitgetConnector(ConnectorContext(bus=bus, clock=LiveClock(), config=VenueConfig(max_symbols=2, depth=10)))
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
