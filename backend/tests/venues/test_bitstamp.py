"""Bitstamp connector tests: parsing, snapshot handling and resilience (offline) plus a live check."""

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
from arbiter.venues.crypto.bitstamp import (
    BitstampConnector,
    BitstampFeed,
    parse_ticker_volumes,
    parse_trading_pairs,
)

FIX = Path(__file__).parent.parent / "fixtures" / "bitstamp"
T0 = 1_750_000_000_000_000_000


class FakeWs:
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


def stream_lines() -> list[str]:
    return [ln for ln in (FIX / "order_book_btcusd.jsonl").read_text().splitlines() if ln]


def make_connector(bus: EventBus | None = None) -> BitstampConnector:
    ctx = ConnectorContext(bus=bus or EventBus(), clock=SimulatedClock(start_ns=T0), config=VenueConfig())
    return BitstampConnector(ctx)


def make_feed(connector: BitstampConnector) -> tuple[BitstampFeed, FakeWs]:
    instruments = [i for i in parse_trading_pairs(load("trading_pairs.json")) if i.symbol == "btcusd"]
    feed = BitstampFeed(connector, instruments)
    fake = FakeWs()
    feed.ws = fake  # type: ignore[assignment]
    return feed, fake


def drain(sub: Any) -> list[BookUpdate]:
    out: list[BookUpdate] = []
    while (e := sub.get_nowait()) is not None:
        out.append(e)
    return out


def message(micro: int, bids: list[list[str]], asks: list[list[str]], symbol: str = "btcusd") -> str:
    return json.dumps(
        {
            "data": {"timestamp": str(micro // 1_000_000), "microtimestamp": str(micro), "bids": bids, "asks": asks},
            "channel": f"order_book_{symbol}",
            "event": "data",
        }
    )


def test_parse_trading_pairs() -> None:
    instruments = parse_trading_pairs(load("trading_pairs.json"))
    by = {i.symbol: i for i in instruments}
    assert "eurusd" not in by  # fiat/fiat pair skipped
    btc = by["btcusd"]
    assert (btc.base, btc.quote, btc.kind) == ("BTC", "USD", InstrumentKind.SPOT)
    assert btc.tick_size == Decimal("0.01")
    assert btc.lot_size == Decimal("0.00000001")
    assert btc.min_notional == Decimal("10")
    assert btc.active is True
    assert by["etheur"].quote == "EUR"


def test_disabled_pair_is_inactive() -> None:
    payload = load("trading_pairs.json")
    for p in payload:
        if p["url_symbol"] == "btcusd":
            p["trading"] = "Disabled"
    btc = next(i for i in parse_trading_pairs(payload) if i.symbol == "btcusd")
    assert btc.active is False


def test_ticker_volumes_rank() -> None:
    volumes = parse_ticker_volumes(load("ticker.json"))
    assert volumes["btcusd"] > volumes["etheur"] > 0


async def test_load_instruments() -> None:
    connector = make_connector()
    http = FakeHttp({"/api/v2/trading-pairs-info/": load("trading_pairs.json"), "/api/v2/ticker/": load("ticker.json")})
    connector.http = lambda *a, **k: http  # type: ignore[method-assign,assignment,return-value]
    instruments = await connector.load_instruments()
    btc = next(i for i in instruments if i.symbol == "btcusd")
    eth = next(i for i in instruments if i.symbol == "etheur")
    assert connector.rank_key(btc) > connector.rank_key(eth)


async def test_on_open_subscribes_each_channel() -> None:
    connector = make_connector()
    feed, fake = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    assert fake.sent == [{"event": "bts:subscribe", "data": {"channel": "order_book_btcusd"}}]


async def test_snapshots_publish_valid_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, _ = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    for i, line in enumerate(stream_lines()):
        await feed.on_message(line, T0 + i)
    books = drain(sub)
    assert len(books) == len(stream_lines()) - 1  # first line is the subscription ack
    last = books[-1]
    assert last.venue == "bitstamp"
    assert last.symbol == "btcusd"
    assert last.best_bid is not None
    assert last.best_ask is not None
    assert last.best_bid[0] < last.best_ask[0]
    assert last.exchange_ts_ns is not None
    assert last.exchange_ts_ns % 1_000 == 0
    assert connector.state is VenueState.HEALTHY


async def test_removed_levels_disappear_between_snapshots() -> None:
    connector = make_connector()
    feed, _ = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    await feed.on_message(message(10, [["100", "1"], ["99", "2"]], [["101", "1"]]), T0)
    await feed.on_message(message(11, [["99", "2"]], [["101", "1"], ["102", "1"]]), T0)
    book = feed.books["btcusd"]
    assert book.top_bids(5) == ((Decimal("99"), Decimal("2")),)
    assert len(book.top_asks(5)) == 2


async def test_out_of_order_message_is_dropped() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, _ = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    await feed.on_message(message(20, [["100", "1"]], [["101", "1"]]), T0)
    await feed.on_message(message(19, [["50", "1"]], [["51", "1"]]), T0)
    books = drain(sub)
    assert len(books) == 1
    assert feed.books["btcusd"].best_bid() == (Decimal("100"), Decimal("1"))


async def test_crossed_snapshot_not_published_and_recovers() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, _ = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    await feed.on_message(message(30, [["102", "1"]], [["101", "1"]]), T0)
    assert drain(sub) == []
    assert connector.state is VenueState.DEGRADED
    await feed.on_message(message(31, [["100", "1"]], [["101", "1"]]), T0)
    assert len(drain(sub)) == 1
    assert connector.state is VenueState.HEALTHY


async def test_reconnect_request_raises_so_socket_reconnects() -> None:
    connector = make_connector()
    feed, _ = make_feed(connector)
    with pytest.raises(ConnectionError):
        await feed.on_message(json.dumps({"event": "bts:request_reconnect", "channel": "", "data": ""}), T0)


async def test_junk_messages_are_ignored() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, _ = make_feed(connector)
    for raw in ("nope", "[]", '{"event":"bts:error","data":{"code":1}}', message(5, [["1", "1"]], [["2", "1"]], "xyz")):
        await feed.on_message(raw, T0)
    assert drain(sub) == []


@pytest.mark.live
async def test_live_bitstamp_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "live")
    ctx = ConnectorContext(bus=bus, clock=LiveClock(), config=VenueConfig(symbols=["btcusd", "etheur"]))
    connector = BitstampConnector(ctx)
    task = asyncio.create_task(connector.run())
    try:
        await asyncio.sleep(15)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await connector.close()
    books = drain(sub)
    assert books, "no books published"
    assert {b.symbol for b in books} >= {"btcusd", "etheur"}
    for b in books:
        assert b.best_bid is not None
        assert b.best_ask is not None
        assert b.best_bid[0] < b.best_ask[0]
    assert connector.state is not VenueState.FAILED
