"""Coinbase connector tests: parsing, sequence-gap resync (offline) plus a live check."""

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
from arbiter.core.enums import InstrumentKind, VenueState
from arbiter.core.events import Topic
from arbiter.core.models import BookUpdate
from arbiter.venues.base import ConnectorContext
from arbiter.venues.crypto.coinbase import (
    CoinbaseConnector,
    CoinbaseFeed,
    iso_to_ns,
    parse_advanced_products,
    parse_exchange_products,
)

FIX = Path(__file__).parent.parent / "fixtures" / "coinbase"
T0 = 1_750_000_000_000_000_000


class FakeWs:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, message: Any) -> None:
        self.sent.append(message)


class FakeHttp:
    def __init__(self, responses: dict[str, Any], fail: set[str] | None = None) -> None:
        self.responses = responses
        self.fail = fail or set()

    async def get_json(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        if path in self.fail:
            raise RuntimeError("boom")
        return self.responses[path]


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text())


def stream_lines() -> list[str]:
    return [ln for ln in (FIX / "btcusd_stream.jsonl").read_text().splitlines() if ln]


def make_connector(bus: EventBus | None = None) -> CoinbaseConnector:
    ctx = ConnectorContext(bus=bus or EventBus(), clock=SimulatedClock(start_ns=T0), config=VenueConfig())
    return CoinbaseConnector(ctx)


def make_feed(connector: CoinbaseConnector) -> tuple[CoinbaseFeed, FakeWs]:
    instruments, _ = parse_advanced_products(load("adv_products.json"))
    feed = CoinbaseFeed(connector, [i for i in instruments if i.symbol == "BTC-USD"])
    fake = FakeWs()
    feed.ws = fake  # type: ignore[assignment]
    return feed, fake


def drain(sub: Any) -> list[BookUpdate]:
    out: list[BookUpdate] = []
    while (e := sub.get_nowait()) is not None:
        out.append(e)
    return out


def test_parse_advanced_products() -> None:
    instruments, volumes = parse_advanced_products(load("adv_products.json"))
    by = {i.symbol: i for i in instruments}
    btc = by["BTC-USD"]
    assert (btc.base, btc.quote, btc.kind) == ("BTC", "USD", InstrumentKind.SPOT)
    assert btc.tick_size == Decimal("0.01")
    assert btc.lot_size == Decimal("0.00000001")
    assert btc.min_notional == Decimal("1")
    assert btc.active is True
    assert by["ETH-USDC"].quote == "USDC"
    assert by["ETH-EUR"].quote == "EUR"
    assert volumes["BTC-USD"] > 0
    inactive = [i for i in instruments if not i.active]
    assert inactive, "fixture should contain a disabled or restricted product"


def test_parse_exchange_products_fallback() -> None:
    instruments = parse_exchange_products(load("exchange_products.json"))
    by = {i.symbol: i for i in instruments}
    assert by["BTC-USD"].tick_size == Decimal("0.01")
    assert by["BTC-USD"].active is True
    assert any(not i.active for i in instruments)


def test_iso_nanosecond_timestamps() -> None:
    assert iso_to_ns("2026-12-02T05:10:34.005545385Z") == 1_796_188_234_005_545_000
    assert iso_to_ns("nope") is None


async def test_load_instruments_prefers_advanced_endpoint_and_falls_back() -> None:
    connector = make_connector()
    path = "/api/v3/brokerage/market/products"
    connector.http = lambda base, **k: FakeHttp({path: load("adv_products.json")})  # type: ignore[method-assign,assignment,return-value]
    instruments = await connector.load_instruments()
    btc = next(i for i in instruments if i.symbol == "BTC-USD")
    assert connector.rank_key(btc) > 0

    fallback = make_connector()
    fallback.http = lambda base, **k: FakeHttp(  # type: ignore[method-assign,assignment,return-value]
        {path: {}, "/products": load("exchange_products.json")}, fail={path}
    )
    instruments = await fallback.load_instruments()
    assert {i.symbol for i in instruments} >= {"BTC-USD", "ETH-EUR"}


async def test_snapshot_and_updates_publish_valid_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, fake = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    assert fake.sent[0] == {"type": "subscribe", "product_ids": ["BTC-USD"], "channel": "level2"}
    for i, line in enumerate(stream_lines()):
        await feed.on_message(line, T0 + i)
    books = drain(sub)
    assert len(books) >= 5
    for b in books:
        assert b.venue == "coinbase"
        assert b.symbol == "BTC-USD"
        assert b.best_bid is not None
        assert b.best_ask is not None
        assert b.best_bid[0] < b.best_ask[0]
    assert books[0].exchange_ts_ns is not None
    assert connector.gap_count == 0
    assert connector.state is VenueState.HEALTHY


async def test_updates_change_levels_and_zero_quantity_removes() -> None:
    connector = make_connector()
    feed, _ = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]

    def msg(seq: int, kind: str, updates: list[tuple[str, str, str]]) -> str:
        return json.dumps(
            {
                "channel": "l2_data",
                "sequence_num": seq,
                "events": [
                    {
                        "type": kind,
                        "product_id": "BTC-USD",
                        "updates": [
                            {"side": s, "event_time": "2026-12-02T05:00:00Z", "price_level": p, "new_quantity": q}
                            for s, p, q in updates
                        ],
                    }
                ],
            }
        )

    await feed.on_message(msg(0, "snapshot", [("bid", "100", "1"), ("bid", "99", "2"), ("offer", "101", "3")]), T0)
    await feed.on_message(msg(1, "update", [("bid", "100", "0"), ("offer", "101", "2.5"), ("offer", "102", "1")]), T0)
    book = feed.books["BTC-USD"]
    assert book.top_bids(5) == ((Decimal("99"), Decimal("2")),)
    assert book.top_asks(5) == ((Decimal("101"), Decimal("2.5")), (Decimal("102"), Decimal("1")))


async def test_sequence_gap_suppresses_publish_and_resyncs() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, fake = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    lines = stream_lines()
    await feed.on_message(lines[0], T0)  # seq 0, snapshot
    await feed.on_message(lines[1], T0)  # seq 1
    assert len(drain(sub)) == 2

    # Skip lines[2] and lines[3]: the next l2 message has a gap in sequence_num
    gap_line = next(ln for ln in lines[4:] if json.loads(ln)["channel"] == "l2_data")
    await feed.on_message(gap_line, T0)
    assert drain(sub) == []
    assert connector.gap_count == 1
    assert connector.state is VenueState.DEGRADED
    assert feed.books["BTC-USD"].is_empty()
    assert [m["type"] for m in fake.sent[-2:]] == ["unsubscribe", "subscribe"]

    # An update arriving before the new snapshot is ignored
    next_seq = json.loads(gap_line)["sequence_num"] + 1
    update = json.loads(gap_line)
    update["sequence_num"] = next_seq
    await feed.on_message(json.dumps(update), T0)
    assert drain(sub) == []

    # A new snapshot restores publishing
    snapshot = json.loads(lines[0])
    snapshot["sequence_num"] = next_seq + 1
    await feed.on_message(json.dumps(snapshot), T0)
    assert len(drain(sub)) == 1
    assert connector.state is VenueState.HEALTHY


async def test_reconnect_resets_sequence_and_books() -> None:
    connector = make_connector()
    feed, _ = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    lines = stream_lines()
    await feed.on_message(lines[0], T0)
    await feed.on_message(lines[1], T0)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    assert feed.last_seq is None
    assert feed.books["BTC-USD"].is_empty()
    await feed.on_message(lines[0], T0)  # sequence_num 0 again is fine after reconnect
    assert connector.gap_count == 0


async def test_crossed_book_is_never_published() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, _ = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    crossed = {
        "channel": "l2_data",
        "sequence_num": 0,
        "events": [
            {
                "type": "snapshot",
                "product_id": "BTC-USD",
                "updates": [
                    {"side": "bid", "event_time": "2026-12-02T05:00:00Z", "price_level": "101", "new_quantity": "1"},
                    {"side": "offer", "event_time": "2026-12-02T05:00:00Z", "price_level": "100", "new_quantity": "1"},
                ],
            }
        ],
    }
    await feed.on_message(json.dumps(crossed), T0)
    assert drain(sub) == []
    assert connector.state is VenueState.DEGRADED


@pytest.mark.live
async def test_live_coinbase_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "live")
    ctx = ConnectorContext(bus=bus, clock=LiveClock(), config=VenueConfig(symbols=["BTC-USD", "ETH-USD"]))
    connector = CoinbaseConnector(ctx)
    task = asyncio.create_task(connector.run())
    try:
        await asyncio.sleep(15)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await connector.close()
    books = drain(sub)
    assert books, "no books published"
    assert {b.symbol for b in books} >= {"BTC-USD", "ETH-USD"}
    for b in books:
        assert b.best_bid is not None
        assert b.best_ask is not None
        assert b.best_bid[0] < b.best_ask[0]
    assert connector.gap_count == 0
    assert connector.state is not VenueState.FAILED
