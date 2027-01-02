"""Gemini connector tests: parsing, snapshot/update handling and resync (offline) plus a live check."""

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
from arbiter.venues.crypto.gemini import (
    GeminiConnector,
    GeminiFeed,
    choose_lookup_symbols,
    parse_symbol_details,
)

FIX = Path(__file__).parent.parent / "fixtures" / "gemini"
T0 = 1_750_000_000_000_000_000


class FakeWs:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, message: Any) -> None:
        self.sent.append(message)


class FakeHttp:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    async def get_json(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.calls.append(path)
        return self.responses[path]


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text())


def stream_lines() -> list[str]:
    return [ln for ln in (FIX / "l2_btcusd.jsonl").read_text().splitlines() if ln]


def make_connector(bus: EventBus | None = None, **config: Any) -> GeminiConnector:
    ctx = ConnectorContext(bus=bus or EventBus(), clock=SimulatedClock(start_ns=T0), config=VenueConfig(**config))
    return GeminiConnector(ctx)


def make_feed(connector: GeminiConnector) -> tuple[GeminiFeed, FakeWs]:
    info = parse_symbol_details(load("symbol_details.json")["btcusd"])
    assert info is not None
    feed = GeminiFeed(connector, [info])
    fake = FakeWs()
    feed.ws = fake  # type: ignore[assignment]
    return feed, fake


def drain(sub: Any) -> list[BookUpdate]:
    out: list[BookUpdate] = []
    while (e := sub.get_nowait()) is not None:
        out.append(e)
    return out


def l2(changes: list[list[str]], snapshot: bool = False, symbol: str = "BTCUSD") -> str:
    msg: dict[str, Any] = {"type": "l2_updates", "symbol": symbol, "changes": changes}
    if snapshot:
        msg.update({"auction_events": [], "trades": []})
    return json.dumps(msg)


def test_parse_symbol_details() -> None:
    details = load("symbol_details.json")
    btc = parse_symbol_details(details["btcusd"])
    assert btc is not None
    assert (btc.symbol, btc.base, btc.quote, btc.kind) == ("BTCUSD", "BTC", "USD", InstrumentKind.SPOT)
    assert btc.tick_size == Decimal("0.01")  # price tick comes from quote_increment
    assert btc.lot_size == Decimal("0.00000001")  # quantity step comes from tick_size
    assert btc.min_qty == Decimal("0.00001")
    assert btc.active is True
    eth = parse_symbol_details(details["ethusdc"])
    assert eth is not None
    assert eth.quote == "USDC"
    gusd = parse_symbol_details(details["ethgusd"])
    assert gusd is not None
    assert gusd.quote == "GUSD"  # not mistaken for USD
    assert parse_symbol_details(details["btcgusdperp"]) is None  # perpetuals are not covered


def test_closed_symbol_is_inactive() -> None:
    info = dict(load("symbol_details.json")["btcusd"], status="closed")
    parsed = parse_symbol_details(info)
    assert parsed is not None
    assert parsed.active is False


def test_choose_lookup_symbols_prefers_majors_and_respects_limits() -> None:
    symbols = load("symbols.json")
    chosen = choose_lookup_symbols(symbols, [], ["USD"], limit=3)
    assert chosen[0] == "BTCUSD"
    assert "BTCGUSDPERP" not in chosen
    assert len(chosen) == 3
    assert choose_lookup_symbols(symbols, ["ETHUSDC", "NOPE"], ["USD"], limit=1) == ["ETHUSDC"]


async def test_load_instruments_looks_up_selected_symbols() -> None:
    details = load("symbol_details.json")
    http = FakeHttp(
        {
            "/v1/symbols": load("symbols.json"),
            "/v1/symbols/details/btcusd": details["btcusd"],
            "/v1/symbols/details/ethusdc": details["ethusdc"],
        }
    )
    connector = make_connector(symbols=["BTCUSD", "ETHUSDC"])
    connector.http = lambda *a, **k: http  # type: ignore[method-assign,assignment,return-value]
    instruments = await connector.load_instruments()
    assert {i.symbol for i in instruments} == {"BTCUSD", "ETHUSDC"}
    assert sorted(http.calls) == ["/v1/symbols", "/v1/symbols/details/btcusd", "/v1/symbols/details/ethusdc"]
    btc = next(i for i in instruments if i.base == "BTC")
    eth = next(i for i in instruments if i.base == "ETH")
    assert connector.rank_key(btc) > connector.rank_key(eth) > 0


async def test_on_open_subscribes_l2() -> None:
    connector = make_connector()
    feed, fake = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    assert fake.sent == [{"type": "subscribe", "subscriptions": [{"name": "l2", "symbols": ["BTCUSD"]}]}]


async def test_recorded_stream_publishes_valid_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, _ = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    for i, line in enumerate(stream_lines()):
        await feed.on_message(line, T0 + i)
    books = drain(sub)
    assert len(books) == len(stream_lines())
    for b in books:
        assert b.venue == "gemini"
        assert b.symbol == "BTCUSD"
        assert b.best_bid is not None
        assert b.best_ask is not None
        assert b.best_bid[0] < b.best_ask[0]
    assert connector.state is VenueState.HEALTHY


async def test_update_semantics_zero_removes_level() -> None:
    connector = make_connector()
    feed, _ = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    await feed.on_message(l2([["buy", "100", "1"], ["buy", "99", "2"], ["sell", "101", "3"]], snapshot=True), T0)
    await feed.on_message(l2([["buy", "100", "0"], ["sell", "101", "2"], ["sell", "102", "1"]]), T0)
    book = feed.books["BTCUSD"]
    assert book.top_bids(5) == ((Decimal("99"), Decimal("2")),)
    assert book.top_asks(5) == ((Decimal("101"), Decimal("2")), (Decimal("102"), Decimal("1")))


async def test_update_before_snapshot_is_ignored() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, _ = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    await feed.on_message(l2([["buy", "100", "1"], ["sell", "101", "1"]]), T0)
    assert drain(sub) == []
    assert feed.books["BTCUSD"].is_empty()


async def test_crossed_book_suppresses_publish_and_resyncs() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, fake = make_feed(connector)
    await feed.on_open(feed.ws)  # type: ignore[arg-type]
    await feed.on_message(l2([["buy", "100", "1"], ["sell", "101", "1"]], snapshot=True), T0)
    assert len(drain(sub)) == 1

    await feed.on_message(l2([["buy", "102", "1"]]), T0)  # bid above ask: corrupt
    assert drain(sub) == []
    assert connector.state is VenueState.DEGRADED
    assert feed.books["BTCUSD"].is_empty()
    assert [m["type"] for m in fake.sent[-2:]] == ["unsubscribe", "subscribe"]

    # in-flight update from the old subscription is ignored, the new snapshot restores publishing
    await feed.on_message(l2([["buy", "100.5", "1"]]), T0)
    assert drain(sub) == []
    await feed.on_message(l2([["buy", "100", "1"], ["sell", "101", "1"]], snapshot=True), T0)
    assert len(drain(sub)) == 1
    assert connector.state is VenueState.HEALTHY


async def test_junk_and_unknown_symbols_are_ignored() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t")
    connector = make_connector(bus)
    feed, _ = make_feed(connector)
    for raw in (
        "nope",
        "[]",
        '{"type":"heartbeat","timestamp":1}',
        '{"type":"error","reason":"InvalidSymbol","message":"x"}',
        l2([["buy", "1", "1"], ["sell", "2", "1"]], snapshot=True, symbol="ETHUSD"),
    ):
        await feed.on_message(raw, T0)
    assert drain(sub) == []


@pytest.mark.live
async def test_live_gemini_books() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "live")
    ctx = ConnectorContext(bus=bus, clock=LiveClock(), config=VenueConfig(symbols=["BTCUSD", "ETHUSD"]))
    connector = GeminiConnector(ctx)
    task = asyncio.create_task(connector.run())
    try:
        await asyncio.sleep(15)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await connector.close()
    books = drain(sub)
    assert books, "no books published"
    assert {b.symbol for b in books} >= {"BTCUSD", "ETHUSD"}
    for b in books:
        assert b.best_bid is not None
        assert b.best_ask is not None
        assert b.best_bid[0] < b.best_ask[0]
    assert connector.state is not VenueState.FAILED
