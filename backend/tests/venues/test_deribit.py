# ruff: noqa: PT018
"""Deribit connector tests using recorded fixtures (no network)."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from arbiter.bus.bus import EventBus, Subscription
from arbiter.config.schema import VenueConfig
from arbiter.core.clock import LiveClock, SimulatedClock
from arbiter.core.enums import InstrumentKind, VenueState
from arbiter.core.events import Topic
from arbiter.core.models import BookUpdate, FundingUpdate, VenueStatusUpdate
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext
from arbiter.venues.crypto.deribit import DeribitConnector, parse_instrument

FX = Path(__file__).parent.parent / "fixtures" / "deribit"
T0 = 1_750_000_000_000_000_000
SEC = 1_000_000_000


def load(name: str) -> Any:
    return json.loads((FX / name).read_text())


class FakeWs:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)


class FakeHttp:
    def __init__(self, responses: dict[tuple[str, str], Any]) -> None:
        self.responses = responses

    async def get_json(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        assert params is not None
        return self.responses[(path.split("/")[-1], params["currency"])]


def make(clock: Any = None) -> tuple[DeribitConnector, dict[str, Subscription]]:
    bus = EventBus()
    config = VenueConfig(kinds=["perpetual", "future"])
    conn = DeribitConnector(ConnectorContext(bus=bus, clock=clock or SimulatedClock(T0), config=config))
    subs = {str(t): bus.subscribe(t, f"test-{t}") for t in (Topic.BOOK, Topic.FUNDING, Topic.VENUE_STATUS)}
    return conn, subs


def drain(sub: Subscription) -> list[Any]:
    out = []
    while (e := sub.get_nowait()) is not None:
        out.append(e)
    return out


def prepared(symbols: tuple[str, ...] = ("BTC-PERPETUAL",)) -> tuple[DeribitConnector, dict[str, Subscription], FakeWs]:
    conn, subs = make()
    conn._books = {s: L2Book("deribit", s) for s in symbols}
    conn._perps = {s for s in symbols if "PERPETUAL" in s}
    ws = FakeWs()
    conn._ws = ws  # type: ignore[assignment]
    return conn, subs, ws


def by_kind(kind: str) -> list[dict[str, Any]]:
    out = []
    for m in load("ws_messages.json"):
        data = m["params"]["data"]
        is_ticker = kind == "ticker" and m["params"]["channel"].startswith("ticker")
        if is_ticker or data.get("type") == kind:
            out.append(m)
    return out


def test_parse_inverse_perpetual() -> None:
    raw = next(i for i in load("instruments_BTC.json")["result"] if i["instrument_name"] == "BTC-PERPETUAL")
    inst = parse_instrument(raw)
    assert inst is not None
    assert (inst.venue, inst.symbol, inst.kind) == ("deribit", "BTC-PERPETUAL", InstrumentKind.PERPETUAL)
    assert (inst.base, inst.quote, inst.settle) == ("BTC", "USD", "BTC")
    assert inst.is_inverse is True
    assert inst.contract_size == Decimal(10)
    assert inst.tick_size == Decimal("0.5")
    assert inst.lot_size == Decimal(10)
    assert inst.expiry_ns is None
    assert inst.active


def test_parse_dated_future_has_expiry() -> None:
    raw = next(i for i in load("instruments_BTC.json")["result"] if i["instrument_name"] == "BTC-26MAR27")
    inst = parse_instrument(raw)
    assert inst is not None
    assert inst.kind is InstrumentKind.FUTURE
    assert inst.expiry_ns == int(raw["expiration_timestamp"]) * 1_000_000
    assert inst.expiry_ns > 1_700_000_000 * SEC


def test_parse_linear_usdc() -> None:
    raw = next(i for i in load("instruments_USDC.json")["result"] if i["instrument_name"] == "BTC_USDC-PERPETUAL")
    inst = parse_instrument(raw)
    assert inst is not None
    assert (inst.base, inst.quote, inst.settle) == ("BTC", "USDC", "USDC")
    assert inst.is_inverse is False
    assert inst.contract_size == Decimal(1)


def test_parse_ignores_non_futures() -> None:
    assert parse_instrument({"kind": "option", "instrument_name": "BTC-1JAN27-100000-C"}) is None


def test_inactive_instrument() -> None:
    raw = dict(load("instruments_ETH.json")["result"][0], state="closed", is_active=False)
    inst = parse_instrument(raw)
    assert inst is not None and inst.active is False


async def test_load_instruments_filters_bases_and_ranks_by_volume() -> None:
    conn, _subs = make()
    responses: dict[tuple[str, str], Any] = {}
    for cur in ("BTC", "ETH", "USDC"):
        responses[("get_instruments", cur)] = load(f"instruments_{cur}.json")
        responses[("get_book_summary_by_currency", cur)] = load(f"summary_{cur}.json")
    conn.http = lambda *a, **k: FakeHttp(responses)  # type: ignore[method-assign, assignment, return-value]
    instruments = await conn.load_instruments()
    symbols = {i.symbol for i in instruments}
    assert {"BTC-PERPETUAL", "ETH-PERPETUAL", "BTC_USDC-PERPETUAL", "BTC-26MAR27"} <= symbols
    assert all(i.base in ("BTC", "ETH") for i in instruments)  # the non-BTC/ETH USDC perp was dropped
    top = max(instruments, key=conn.rank_key)
    assert conn.rank_key(top) > 0


async def test_snapshot_then_changes_publish_valid_books() -> None:
    conn, subs, _ws = prepared()
    snapshot = by_kind("snapshot")[0]
    data = snapshot["params"]["data"]
    await conn.handle_message(json.dumps(snapshot), T0)
    books = drain(subs["book"])
    assert len(books) == 1
    book: BookUpdate = books[0]
    assert book.symbol == "BTC-PERPETUAL" and book.seq == data["change_id"]
    assert book.best_bid is not None and book.best_ask is not None and book.best_bid[0] < book.best_ask[0]
    assert book.exchange_ts_ns == data["timestamp"] * 1_000_000
    assert conn.state is VenueState.HEALTHY

    changes = by_kind("change")
    for m in changes:
        await conn.handle_message(json.dumps(m), T0 + 1)
    updates = drain(subs["book"])
    assert len(updates) == len(changes)
    assert updates[-1].seq == changes[-1]["params"]["data"]["change_id"]
    levels = {p for p, _ in updates[-1].bids + updates[-1].asks}
    last = changes[-1]["params"]["data"]
    for action, price, _amount in last["bids"] + last["asks"]:
        if action == "delete":
            assert Decimal(str(price)) not in levels


async def test_change_applies_exact_amounts() -> None:
    conn, subs, _ws = prepared()
    snapshot = by_kind("snapshot")[0]
    data = snapshot["params"]["data"]
    await conn.handle_message(json.dumps(snapshot), T0)
    best_bid_price = Decimal(str(data["bids"][0][1]))
    second_bid_price = Decimal(str(data["bids"][1][1]))
    change = {
        "jsonrpc": "2.0",
        "method": "subscription",
        "params": {
            "channel": "book.BTC-PERPETUAL.100ms",
            "data": {
                "timestamp": data["timestamp"] + 100,
                "type": "change",
                "change_id": data["change_id"] + 5,
                "prev_change_id": data["change_id"],
                "instrument_name": "BTC-PERPETUAL",
                "bids": [["change", float(best_bid_price), 123.0], ["delete", float(second_bid_price), 0.0]],
                "asks": [["new", 99999.5, 7.0]],
            },
        },
    }
    drain(subs["book"])
    await conn.handle_message(json.dumps(change), T0 + 1)
    (book,) = drain(subs["book"])
    assert book.bids[0] == (best_bid_price, Decimal(123))
    assert second_bid_price not in dict(book.bids)
    assert (Decimal("99999.5"), Decimal(7)) in book.asks


async def test_gap_suppresses_publishing_and_resubscribes() -> None:
    conn, subs, ws = prepared()
    snapshot = by_kind("snapshot")[0]
    await conn.handle_message(json.dumps(snapshot), T0)
    drain(subs["book"])
    bad = json.loads(json.dumps(by_kind("change")[0]))
    bad["params"]["data"]["prev_change_id"] -= 7  # chain broken
    await conn.handle_message(json.dumps(bad), T0 + 1)
    assert drain(subs["book"]) == []
    assert conn.gap_count == 1
    assert conn.state is VenueState.DEGRADED
    sent = [(m["method"], m["params"]["channels"]) for m in ws.sent]
    assert sent == [
        ("public/unsubscribe", ["book.BTC-PERPETUAL.100ms"]),
        ("public/subscribe", ["book.BTC-PERPETUAL.100ms"]),
    ]
    # further deltas are dropped until a snapshot arrives
    await conn.handle_message(json.dumps(by_kind("change")[1]), T0 + 2)
    assert drain(subs["book"]) == []
    await conn.handle_message(json.dumps(snapshot), T0 + 3)
    assert len(drain(subs["book"])) == 1
    assert conn.state is VenueState.HEALTHY


async def test_change_before_snapshot_is_ignored() -> None:
    conn, subs, ws = prepared()
    await conn.handle_message(json.dumps(by_kind("change")[0]), T0)
    assert drain(subs["book"]) == []
    assert ws.sent == []


async def test_reset_books_requires_new_snapshot() -> None:
    conn, subs, _ws = prepared()
    await conn.handle_message(json.dumps(by_kind("snapshot")[0]), T0)
    drain(subs["book"])
    conn.reset_books()  # what on_open does after a reconnect
    await conn.handle_message(json.dumps(by_kind("change")[0]), T0 + 1)
    assert drain(subs["book"]) == []


async def test_funding_from_ticker_is_throttled() -> None:
    conn, subs, _ws = prepared()
    ticker = by_kind("ticker")[0]
    data = ticker["params"]["data"]
    await conn.handle_message(json.dumps(ticker), T0)
    await conn.handle_message(json.dumps(ticker), T0 + SEC)  # inside the throttle window
    updates: list[FundingUpdate] = drain(subs["funding"])
    assert len(updates) == 1
    f = updates[0]
    assert f.symbol == "BTC-PERPETUAL" and f.interval_s == 8 * 3600
    assert f.rate == Decimal(str(data["funding_8h"]))
    assert f.predicted_rate == Decimal(str(data["current_funding"]))
    assert f.mark_price == Decimal(str(data["mark_price"]))
    assert f.index_price == Decimal(str(data["index_price"]))
    await conn.handle_message(json.dumps(ticker), T0 + 6 * SEC)
    assert len(drain(subs["funding"])) == 1


async def test_ticker_for_dated_future_publishes_no_funding() -> None:
    conn, subs, _ws = prepared(("BTC-PERPETUAL", "BTC-26MAR27"))
    ticker = json.loads(json.dumps(by_kind("ticker")[0]))
    ticker["params"]["data"]["instrument_name"] = "BTC-26MAR27"
    await conn.handle_message(json.dumps(ticker), T0)
    assert drain(subs["funding"]) == []


async def test_test_request_heartbeat_gets_a_reply() -> None:
    conn, _subs, ws = prepared()
    msg = {"jsonrpc": "2.0", "method": "heartbeat", "params": {"type": "test_request"}}
    await conn.handle_message(json.dumps(msg), T0)
    assert [m["method"] for m in ws.sent] == ["public/test"]


async def test_crossed_snapshot_is_not_published() -> None:
    conn, subs, _ws = prepared()
    snap = json.loads(json.dumps(by_kind("snapshot")[0]))
    data = snap["params"]["data"]
    data["asks"] = [["new", data["bids"][0][1], 1.0]]  # ask equal to best bid
    await conn.handle_message(json.dumps(snap), T0)
    assert drain(subs["book"]) == []


def test_status_events_are_venue_status() -> None:
    conn, subs = make()
    conn.set_state(VenueState.SYNCING, "x")
    events = drain(subs["venue_status"])
    assert isinstance(events[0], VenueStatusUpdate) and events[0].venue == "deribit"


@pytest.mark.live
async def test_live_deribit() -> None:
    conn, subs = make(clock=LiveClock())
    instruments = await conn.load_instruments()
    assert any(i.symbol == "BTC-PERPETUAL" and i.is_inverse for i in instruments)
    ranked = sorted(instruments, key=conn.rank_key, reverse=True)
    chosen = [i for i in ranked if i.kind is InstrumentKind.PERPETUAL][:2] + [
        i for i in ranked if i.kind is InstrumentKind.FUTURE
    ][:1]
    task = asyncio.create_task(conn.stream(chosen))
    try:
        await asyncio.sleep(15)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    books = drain(subs["book"])
    funding = drain(subs["funding"])
    assert books, "no books received"
    for b in books:
        if b.bids and b.asks:
            assert b.bids[0][0] < b.asks[0][0]
    assert funding, "no funding received"
    await conn.close()
    print("deribit live:", len(books), "books,", len(funding), "funding updates, gaps:", conn.gap_count)
