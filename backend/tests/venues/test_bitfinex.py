"""Bitfinex connector tests: parsing, checksum, resync and a live check."""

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
from arbiter.venues.crypto.bitfinex import BitfinexConnector, book_checksum, js_number_str, split_pair

FIX = Path(__file__).parent.parent / "fixtures" / "bitfinex"
SYM = "tBTCUSD"


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text())


def ws_lines() -> list[str]:
    return [line for line in (FIX / "ws_book.jsonl").read_text().splitlines() if line.strip()]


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
        self.conn = BitfinexConnector(ctx)
        self.conn._books = {SYM: L2Book("bitfinex", SYM)}
        self.conn._unsynced.add(SYM)
        self.sent: list[dict[str, Any]] = []

    async def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    async def feed(self, line: str, ts: int = 1) -> None:
        await self.conn.handle_message(self.send, line, ts)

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


def test_js_number_str_matches_javascript() -> None:
    assert js_number_str(Decimal("60114")) == "60114"
    assert js_number_str(Decimal("60114.0")) == "60114"
    assert js_number_str(Decimal("-0.00009688")) == "-0.00009688"
    assert js_number_str(Decimal("0.1000")) == "0.1"
    assert js_number_str(Decimal("0.000001")) == "0.000001"
    assert js_number_str(Decimal("0.0000001")) == "1e-7"
    assert js_number_str(Decimal("0.00000012")) == "1.2e-7"
    assert js_number_str(Decimal("1E+3")) == "1000"
    assert js_number_str(Decimal("0")) == "0"


def test_split_pair() -> None:
    assert split_pair("BTCUSD") == ("BTC", "USD")
    assert split_pair("AVAX:USD") == ("AVAX", "USD")
    assert split_pair("ABCDEFGH") is None


def test_parse_instruments_aliases_and_rules() -> None:
    rig = Rig()
    instruments = rig.conn.parse_instruments(load("pairs.json"), load("info.json"))
    by_symbol = {i.symbol: i for i in instruments}
    assert "tTESTBTC:TESTUSD" not in by_symbol  # paper-trading pairs are dropped
    btcust = by_symbol["tBTCUST"]
    assert (btcust.base, btcust.quote) == ("BTC", "USDT")  # UST -> USDT
    assert by_symbol["tAVAX:USD"].base == "AVAX"
    assert by_symbol["tBTCUSD"].min_qty == Decimal("0.00004")
    assert by_symbol["tBTCUSD"].lot_size == Decimal("0.00000001")
    rig.conn._volumes = rig.conn.parse_tickers(load("tickers.json"))
    assert rig.conn.rank_key(by_symbol["tBTCUSD"]) > 0
    assert rig.conn.rank_key(by_symbol["tAVAX:USD"]) > 0


async def test_load_instruments_uses_rest() -> None:
    rig = Rig()
    rig.conn._client = FakeHttp(  # type: ignore[assignment]
        {
            "/v2/conf/pub:list:pair:exchange": load("pairs.json"),
            "/v2/conf/pub:info:pair": load("info.json"),
            "/v2/tickers": load("tickers.json"),
        }
    )
    instruments = await rig.conn.load_instruments()
    assert {"tBTCUSD", "tBTCUST"} <= {i.symbol for i in instruments}


async def test_real_feed_replays_with_valid_checksums() -> None:
    """A captured live session: every ``cs`` message must match our local book."""
    rig = Rig()
    for line in ws_lines():
        await rig.feed(line)
    assert rig.conn.checksum_mismatches == 0
    assert rig.sent == []  # no resync was needed
    books = rig.published()
    assert len(books) > 20
    last = books[-1]
    assert last.bids[0][0] < last.asks[0][0]
    assert len(last.bids) <= 25
    assert len(last.asks) <= 25
    assert book_checksum(rig.conn._books[SYM]) == 757588993  # the last captured checksum


async def test_checksum_mismatch_resyncs_and_stops_publishing() -> None:
    rig = Rig()
    lines = ws_lines()
    first_cs = next(i for i, line in enumerate(lines) if '"cs"' in line)
    for line in lines[:first_cs]:
        await rig.feed(line)
    rig.published()
    rig.states()
    chan = json.loads(lines[1])["chanId"]
    # A corrupted update: the venue's checksum can no longer match.
    best_bid = rig.conn._books[SYM].best_bid()
    assert best_bid is not None
    await rig.feed(json.dumps([chan, [int(best_bid[0]), 1, 9.99]]))
    await rig.feed(lines[first_cs])
    assert rig.conn.checksum_mismatches == 1
    assert [m["event"] for m in rig.sent] == ["unsubscribe", "subscribe"]
    assert rig.sent[0]["chanId"] == chan
    assert rig.conn._books[SYM].is_empty()
    assert VenueState.DEGRADED in rig.states()
    published_before = len(rig.published())
    assert published_before == 1  # only the corrupted update, published before cs could be checked
    # Updates for the dropped channel and updates before a snapshot never publish.
    await rig.feed(json.dumps([chan, [60051, 1, 1.0]]))
    assert rig.published() == []
    # The resubscribe is acknowledged with a new channel id and a fresh snapshot.
    await rig.feed(json.dumps({"event": "subscribed", "channel": "book", "chanId": 777, "symbol": SYM}))
    await rig.feed(json.dumps([777, [60049, 1, 1.0]]))  # update before snapshot: ignored
    assert rig.published() == []
    await rig.feed(json.dumps([777, [[60100, 1, 0.5], [60101, 1, -0.5]]]))
    (book,) = rig.published()
    assert book.bids == ((Decimal("60100"), Decimal("0.5")),)
    assert book.asks == ((Decimal("60101"), Decimal("0.5")),)


async def test_row_semantics_and_truncation() -> None:
    rig = Rig()
    chan = 5
    rig.conn._chan_symbol[chan] = SYM
    snapshot = [[100 - i, 1, 1.0] for i in range(25)] + [[101 + i, 1, -1.0] for i in range(25)]
    await rig.feed(json.dumps([chan, snapshot]))
    book = rig.conn._books[SYM]
    assert len(book.bids) == 25
    await rig.feed(json.dumps([chan, [100, 0, 1]]))  # count 0, amount 1: delete bid
    assert Decimal(100) not in book.bids
    await rig.feed(json.dumps([chan, [101, 0, -1]]))  # count 0, amount -1: delete ask
    assert Decimal(101) not in book.asks
    await rig.feed(json.dumps([chan, [110, 2, -0.25]]))  # ask update, count 2
    assert book.asks[Decimal(110)] == Decimal("0.25")
    await rig.feed(json.dumps([chan, [150, 1, -3.0]]))  # 25th ask level: kept
    assert Decimal(150) in book.asks
    await rig.feed(json.dumps([chan, [151, 1, -3.0]]))  # 26th level: truncated away
    assert Decimal(151) not in book.asks
    await rig.feed(json.dumps([chan, "hb"]))


async def test_crossed_book_resyncs_without_publishing() -> None:
    rig = Rig()
    chan = 5
    rig.conn._chan_symbol[chan] = SYM
    await rig.feed(json.dumps([chan, [[100, 1, 1.0], [101, 1, -1.0]]]))
    assert len(rig.published()) == 1
    await rig.feed(json.dumps([chan, [105, 1, 1.0]]))  # bid above the best ask
    assert rig.published() == []
    assert [m["event"] for m in rig.sent] == ["unsubscribe", "subscribe"]
    assert rig.conn._books[SYM].is_empty()


@pytest.mark.live
async def test_live_bitfinex_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "live")
    conn = BitfinexConnector(ConnectorContext(bus=bus, clock=LiveClock(), config=VenueConfig(max_symbols=2, depth=10)))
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
    assert conn.checksum_mismatches == 0
    for b in books:
        assert b.bids
        assert b.asks
        assert b.bids[0][0] < b.asks[0][0]
