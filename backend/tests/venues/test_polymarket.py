# ruff: noqa: PT018
"""Polymarket connector tests using recorded fixtures (no network)."""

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
from arbiter.core.enums import AssetClass, InstrumentKind
from arbiter.core.errors import BookIntegrityError
from arbiter.core.events import Topic
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext
from arbiter.venues.prediction.polymarket import PolymarketConnector, normalise_outcome, parse_iso_ns, parse_market

FX = Path(__file__).parent.parent / "fixtures" / "polymarket"
T0 = 1_750_000_000_000_000_000


def load(name: str) -> Any:
    return json.loads((FX / name).read_text())


class FakeHttp:
    def __init__(self, pages: list[list[dict[str, Any]]]) -> None:
        self.pages = pages
        self.calls: list[dict[str, Any]] = []

    async def get_json(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        assert path == "markets" and params is not None
        self.calls.append(params)
        index = params["offset"] // 100
        return self.pages[index] if index < len(self.pages) else []


def make(clock: Any = None, **options: Any) -> tuple[PolymarketConnector, dict[str, Subscription]]:
    bus = EventBus()
    config = VenueConfig(kinds=["outcome"], quotes=["USDC"], options=options)
    conn = PolymarketConnector(ConnectorContext(bus=bus, clock=clock or SimulatedClock(T0), config=config))
    subs = {str(t): bus.subscribe(t, f"test-{t}") for t in (Topic.BOOK, Topic.VENUE_STATUS)}
    return conn, subs


def drain(sub: Subscription) -> list[Any]:
    out = []
    while (e := sub.get_nowait()) is not None:
        out.append(e)
    return out


def tokens() -> tuple[str, str]:
    raw = load("gamma_market.json")[0]
    yes, no = json.loads(raw["clobTokenIds"])
    return yes, no


def test_parse_binary_market() -> None:
    raw = load("gamma_market.json")[0]
    yes, no = parse_market(raw)
    ytok, ntok = tokens()
    assert (yes.symbol, no.symbol) == (ytok, ntok)
    assert (yes.outcome_key, no.outcome_key) == ("YES", "NO")
    for inst in (yes, no):
        assert inst.kind is InstrumentKind.OUTCOME and inst.asset_class is AssetClass.PREDICTION
        assert (inst.base, inst.quote) == ("OUTCOME", "USDC")
        assert inst.event_key == f"polymarket:{raw['conditionId']}"
        assert inst.display_name == raw["question"]
        assert inst.active
        assert inst.tick_size == Decimal(str(raw["orderPriceMinTickSize"]))
        assert inst.min_qty == Decimal(str(raw["orderMinSize"]))
        assert inst.expiry_ns == parse_iso_ns(raw["endDate"])
        assert f"closes:{raw['endDate']}" in inst.tags
        assert f"resolution:{raw['resolutionSource']}" in inst.tags
        assert "neg_risk" in inst.tags
        assert any(t.startswith("rules:") for t in inst.tags)
    assert yes.key != no.key


def test_parse_multi_outcome_and_inactive() -> None:
    raw = dict(load("gamma_market.json")[0])
    raw["outcomes"] = ["Lakers", "Celtics"]  # list form is accepted as well as the JSON string form
    raw["acceptingOrders"] = False
    a, b = parse_market(raw)
    assert (a.outcome_key, b.outcome_key) == ("Lakers", "Celtics")
    assert not a.active and not b.active


def test_parse_rejects_malformed_markets() -> None:
    raw = dict(load("gamma_market.json")[0])
    assert parse_market({**raw, "clobTokenIds": "[]"}) == []
    assert parse_market({**raw, "conditionId": None}) == []
    assert parse_market({**raw, "outcomes": '["Yes"]'}) == []


def test_helpers() -> None:
    assert normalise_outcome("Yes") == "YES" and normalise_outcome(" no ") == "NO"
    assert normalise_outcome("Draw") == "Draw"
    assert parse_iso_ns("2027-01-01T00:00:00Z") == 1_798_761_600 * 10**9
    assert parse_iso_ns("") is None and parse_iso_ns("garbage") is None


async def test_load_instruments_pages_and_ranks() -> None:
    raw = load("gamma_market.json")[0]
    big = {**raw, "volume24hr": 5000.0}
    small = {**raw, "conditionId": "0xabc", "clobTokenIds": '["111", "222"]', "volume24hr": 10.0}
    page1 = [big] + [{**small, "conditionId": f"0x{i}", "clobTokenIds": f'["a{i}", "b{i}"]'} for i in range(99)]
    page2 = [small]
    conn, _subs = make(max_markets=150)
    fake = FakeHttp([page1, page2])
    conn.http = lambda *a, **k: fake  # type: ignore[method-assign, assignment, return-value]
    instruments = await conn.load_instruments()
    assert len(instruments) == 2 * 101
    assert [c["offset"] for c in fake.calls] == [0, 100]
    assert fake.calls[0]["order"] == "volume24hr" and fake.calls[0]["closed"] == "false"
    ranked = sorted(instruments, key=conn.rank_key, reverse=True)
    assert {i.symbol for i in ranked[:2]} == set(tokens())


def sub_conn() -> tuple[PolymarketConnector, dict[str, Subscription]]:
    conn, subs = make()
    for tok in tokens():
        conn._books[tok] = L2Book("polymarket", tok)
    return conn, subs


def test_book_snapshot_publishes_asks_sorted_best_first() -> None:
    conn, subs = sub_conn()
    messages = load("ws_messages.json")
    snapshot = messages[0]  # a list of book events, one per token
    conn.handle_message(json.dumps(snapshot), T0)
    books = drain(subs["book"])
    assert len(books) == len(snapshot)
    event = snapshot[0]
    book = next(b for b in books if b.symbol == event["asset_id"])
    assert book.symbol == event["asset_id"]
    assert book.bids[0][0] == max(Decimal(level["price"]) for level in event["bids"])
    assert book.asks[0][0] == min(Decimal(level["price"]) for level in event["asks"])
    assert book.bids[0][0] < book.asks[0][0]
    assert all(Decimal(0) < p < Decimal(1) for p, _ in book.bids + book.asks)
    assert book.exchange_ts_ns == int(event["timestamp"]) * 1_000_000


def test_price_changes_update_levels_and_zero_removes() -> None:
    conn, subs = sub_conn()
    snapshot = load("ws_messages.json")[0]
    event = snapshot[0]
    conn.handle_message(json.dumps(snapshot), T0)
    drain(subs["book"])
    best_bid = max(event["bids"], key=lambda level: Decimal(level["price"]))
    change = {
        "market": "m",
        "event_type": "price_change",
        "timestamp": "1796188282161",
        "price_changes": [
            {"asset_id": event["asset_id"], "price": best_bid["price"], "size": "0", "side": "BUY"},
            {"asset_id": event["asset_id"], "price": "0.001", "size": "50", "side": "BUY"},
        ],
    }
    conn.handle_message(json.dumps(change), T0 + 1)
    (book,) = drain(subs["book"])
    prices = dict(book.bids)
    assert Decimal(best_bid["price"]) not in prices
    assert prices[Decimal("0.001")] == Decimal(50)
    assert book.exchange_ts_ns == 1796188282161 * 1_000_000


def test_recorded_price_changes_apply_to_both_tokens_with_one_publish_each() -> None:
    conn, subs = sub_conn()
    conn.handle_message(
        json.dumps(
            [
                {
                    "event_type": "book",
                    "asset_id": tok,
                    "timestamp": "1",
                    "bids": [{"price": "0.40", "size": "10"}],
                    "asks": [{"price": "0.60", "size": "10"}],
                }
                for tok in tokens()
            ]
        ),
        T0,
    )
    assert len(drain(subs["book"])) == 2
    message = load("ws_messages.json")[1]
    conn.handle_message(json.dumps(message), T0 + 1)
    updates = drain(subs["book"])
    assert len(updates) == len({c["asset_id"] for c in message["price_changes"]})


def test_price_change_before_snapshot_is_ignored() -> None:
    conn, subs = sub_conn()
    conn.handle_message(json.dumps(load("ws_messages.json")[1]), T0)
    assert drain(subs["book"]) == []


def test_crossed_book_forces_resync() -> None:
    conn, subs = sub_conn()
    tok = tokens()[0]
    conn.handle_message(
        json.dumps(
            [
                {
                    "event_type": "book",
                    "asset_id": tok,
                    "timestamp": "1",
                    "bids": [{"price": "0.40", "size": "10"}],
                    "asks": [{"price": "0.60", "size": "10"}],
                }
            ]
        ),
        T0,
    )
    drain(subs["book"])
    crossing = {
        "event_type": "price_change",
        "timestamp": "2",
        "price_changes": [{"asset_id": tok, "price": "0.70", "size": "5", "side": "BUY"}],
    }
    with pytest.raises(BookIntegrityError):
        conn.handle_message(json.dumps(crossing), T0 + 1)
    assert drain(subs["book"]) == []
    # after the forced reconnect, level changes are ignored until a new snapshot arrives
    conn.handle_message(
        json.dumps({**crossing, "price_changes": [{**crossing["price_changes"][0], "price": "0.45"}]}), T0 + 2
    )
    assert drain(subs["book"]) == []


def test_pong_and_other_events_are_ignored() -> None:
    conn, subs = sub_conn()
    conn.handle_message("PONG", T0)
    conn.handle_message(json.dumps({"event_type": "last_trade_price", "asset_id": tokens()[0], "price": "0.5"}), T0)
    conn.handle_message(json.dumps({"event_type": "tick_size_change", "asset_id": tokens()[0]}), T0)
    assert drain(subs["book"]) == []


@pytest.mark.live
async def test_live_polymarket() -> None:
    conn, subs = make(clock=LiveClock(), max_markets=100)
    instruments = await conn.load_instruments()
    assert len(instruments) >= 100
    assert all(i.event_key and i.event_key.startswith("polymarket:") for i in instruments)
    chosen = sorted((i for i in instruments if i.active), key=conn.rank_key, reverse=True)[:10]
    task = asyncio.create_task(conn.stream(chosen))
    try:
        await asyncio.sleep(15)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await conn.close()
    books = drain(subs["book"])
    assert books, "no books received"
    for b in books:
        assert b.bids or b.asks
        if b.bids and b.asks:
            assert b.bids[0][0] < b.asks[0][0]
        assert all(Decimal(0) < p < Decimal(1) for p, _ in b.bids + b.asks)
    print(
        "polymarket live:",
        len(instruments),
        "instruments,",
        len(books),
        "book updates,",
        len({b.symbol for b in books}),
        "tokens",
    )
