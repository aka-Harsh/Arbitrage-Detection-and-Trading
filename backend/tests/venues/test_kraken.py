"""Kraken connector tests: parsing, checksum, sync and resync (offline) plus a live check."""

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
from arbiter.core.clock import SimulatedClock
from arbiter.core.enums import InstrumentKind, VenueState
from arbiter.core.events import Topic
from arbiter.core.models import BookUpdate, VenueStatusUpdate
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext
from arbiter.venues.crypto.kraken import (
    KrakenConnector,
    KrakenFeed,
    book_checksum,
    iso_to_ns,
    parse_asset_pairs,
    parse_ticker_volumes,
)

FIX = Path(__file__).parent.parent / "fixtures" / "kraken"
T0 = 1_750_000_000_000_000_000


class FakeWs:
    """Stands in for ResilientWebSocket: records what the feed sends."""

    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, message: Any) -> None:
        self.sent.append(message)


class FakeHttp:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses

    async def get_json(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        return self.responses[path]


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text())


def make_connector(bus: EventBus | None = None) -> KrakenConnector:
    ctx = ConnectorContext(bus=bus or EventBus(), clock=SimulatedClock(start_ns=T0), config=VenueConfig(depth=10))
    return KrakenConnector(ctx)


def make_feed(connector: KrakenConnector) -> tuple[KrakenFeed, FakeWs]:
    instruments, precision = parse_asset_pairs(load("asset_pairs.json"))
    connector._precision = precision
    btc = [i for i in instruments if i.symbol == "BTC/USD"]
    feed = KrakenFeed(connector, btc, depth=10)
    fake = FakeWs()
    feed.ws = fake  # type: ignore[assignment]
    return feed, fake


def book_lines() -> list[str]:
    return [line for line in (FIX / "book_btcusd.jsonl").read_text().splitlines() if line]


def drain_books(bus: EventBus, sub: Any) -> list[BookUpdate]:
    out: list[BookUpdate] = []
    while (e := sub.get_nowait()) is not None:
        out.append(e)
    return out


def test_parse_asset_pairs_aliases_and_rules() -> None:
    instruments, precision = parse_asset_pairs(load("asset_pairs.json"))
    by_symbol = {i.symbol: i for i in instruments}
    btc = by_symbol["BTC/USD"]
    assert (btc.base, btc.quote, btc.kind) == ("BTC", "USD", InstrumentKind.SPOT)
    assert btc.tick_size == Decimal("0.1")
    assert btc.lot_size == Decimal("0.00000001")
    assert btc.min_qty == Decimal("0.00006")
    assert btc.min_notional == Decimal("0.5")
    assert precision["BTC/USD"] == (1, 8)
    assert by_symbol["DOGE/USD"].base == "DOGE"  # XDG alias
    assert by_symbol["BTC/USDT"].quote == "USDT"
    assert by_symbol["ETH/EUR"].quote == "EUR"
    assert by_symbol["ACA/EUR"].active is False  # cancel_only


def test_ticker_volume_ranks_btc_over_small_pair() -> None:
    volumes = parse_ticker_volumes(load("ticker.json"), load("asset_pairs.json"))
    assert volumes["BTC/USD"] > volumes["DOGE/USD"] > 0


def test_iso_to_ns() -> None:
    assert iso_to_ns("2026-12-02T05:10:32.699049Z") == 1_796_188_232_699_049_000
    assert iso_to_ns("garbage") is None


def test_checksum_string_format_hand_derived() -> None:
    """Asks ascending then bids descending; fixed precision, dot removed, leading zeros stripped."""
    book = L2Book("kraken", "BTC/USD")
    book.apply_snapshot(
        [(Decimal("0.5666"), Decimal("4")), (Decimal("0.5665"), Decimal("1.5"))],
        [(Decimal("0.5667"), Decimal("0.00001")), (Decimal("0.5668"), Decimal("0.00002"))],
    )
    expected_text = "5667" + "1000" + "5668" + "2000" + "5666" + "400000000" + "5665" + "150000000"
    assert book_checksum(book, 4, 8) == zlib.crc32(expected_text.encode())


async def test_snapshot_then_deltas_publish_valid_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    status = bus.subscribe(Topic.VENUE_STATUS, "s")
    connector = make_connector(bus)
    feed, _ = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    for i, line in enumerate(book_lines()):
        await feed.on_message(line, T0 + i)
    books = drain_books(bus, sub)
    assert len(books) == len(book_lines())
    last = books[-1]
    assert last.venue == "kraken"
    assert last.symbol == "BTC/USD"
    assert last.best_bid
    assert last.best_ask
    assert last.best_bid[0] < last.best_ask[0]
    assert len(last.bids) <= 10
    assert len(last.asks) <= 10
    assert last.exchange_ts_ns is not None
    assert connector.checksum_failures == 0
    states = [e.state for e in iter(lambda: status.get_nowait(), None) if isinstance(e, VenueStatusUpdate)]
    assert states[-1] is VenueState.HEALTHY


async def test_on_open_subscribes_with_depth_and_symbols() -> None:
    connector = make_connector()
    feed, fake = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    assert fake.sent == [{"method": "subscribe", "params": {"channel": "book", "symbol": ["BTC/USD"], "depth": 10}}]


async def test_checksum_mismatch_suppresses_publish_and_resyncs() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, fake = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    lines = book_lines()
    await feed.on_message(lines[0], T0)
    assert len(drain_books(bus, sub)) == 1

    corrupted = json.loads(lines[1])
    corrupted["data"][0]["checksum"] = (corrupted["data"][0]["checksum"] + 1) % 2**32
    await feed.on_message(json.dumps(corrupted), T0 + 1)
    assert drain_books(bus, sub) == []  # nothing published for the bad update
    assert connector.checksum_failures == 1
    assert connector.state is VenueState.DEGRADED
    assert "BTC/USD" not in feed.synced
    assert feed.books["BTC/USD"].is_empty()
    assert fake.sent[-2]["method"] == "unsubscribe"
    assert fake.sent[-1]["method"] == "subscribe"

    # Further deltas are ignored until a fresh snapshot arrives
    await feed.on_message(lines[2], T0 + 2)
    assert drain_books(bus, sub) == []
    await feed.on_message(lines[0], T0 + 3)
    assert len(drain_books(bus, sub)) == 1
    assert connector.state is VenueState.HEALTHY


async def test_junk_and_unknown_symbols_are_ignored() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, _ = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    for raw in (
        "not json",
        "[]",
        '{"channel":"heartbeat"}',
        '{"method":"subscribe","success":false,"error":"Currency pair not supported XX/YY","symbol":"XX/YY"}',
        '{"channel":"book","type":"snapshot","data":[{"symbol":"ZZZ/USD","bids":[],"asks":[]}]}',
    ):
        await feed.on_message(raw, T0)
    assert drain_books(bus, sub) == []


async def test_load_instruments_uses_rest_payloads() -> None:
    connector = make_connector()
    http = FakeHttp({"/0/public/AssetPairs": load("asset_pairs.json"), "/0/public/Ticker": load("ticker.json")})
    connector.http = lambda *a, **k: http  # type: ignore[method-assign,assignment,return-value]
    instruments = await connector.load_instruments()
    assert {i.symbol for i in instruments} >= {"BTC/USD", "ETH/EUR"}
    btc = next(i for i in instruments if i.symbol == "BTC/USD")
    eth = next(i for i in instruments if i.symbol == "ETH/EUR")
    assert connector.rank_key(btc) > connector.rank_key(eth) > 0


@pytest.mark.live
async def test_live_kraken_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "live")
    from arbiter.core.clock import LiveClock

    ctx = ConnectorContext(bus=bus, clock=LiveClock(), config=VenueConfig(symbols=["BTC/USD", "ETH/EUR"], depth=10))
    connector = KrakenConnector(ctx)
    task = asyncio.create_task(connector.run())
    try:
        await asyncio.sleep(15)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await connector.close()
    books = drain_books(bus, sub)
    assert books, "no books published"
    symbols = {b.symbol for b in books}
    assert {"BTC/USD", "ETH/EUR"} <= symbols
    for b in books:
        assert b.best_bid
        assert b.best_ask
        assert b.best_bid[0] < b.best_ask[0]
    assert connector.checksum_failures == 0
    assert connector.state is not VenueState.FAILED
