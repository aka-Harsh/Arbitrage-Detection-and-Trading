# ruff: noqa: PT018
"""Hyperliquid connector tests using recorded fixtures (no network)."""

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
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext
from arbiter.venues.crypto.hyperliquid import HyperliquidConnector, next_funding_ns, parse_universe

FX = Path(__file__).parent.parent / "fixtures" / "hyperliquid"
T0 = 1_750_000_000_000_000_000
HOUR_NS = 3600 * 1_000_000_000


def load(name: str) -> Any:
    return json.loads((FX / name).read_text())


class FakeHttp:
    def __init__(self, payload: Any) -> None:
        self.payload = payload

    async def request_json(self, method: str, path: str, **kw: Any) -> Any:
        assert (method, path) == ("POST", "info")
        assert kw["json_body"] == {"type": "metaAndAssetCtxs"}
        return self.payload


def make(clock: Any = None) -> tuple[HyperliquidConnector, dict[str, Subscription]]:
    bus = EventBus()
    config = VenueConfig(kinds=["perpetual"], quotes=["USDC"])
    conn = HyperliquidConnector(ConnectorContext(bus=bus, clock=clock or SimulatedClock(T0), config=config))
    subs = {str(t): bus.subscribe(t, f"test-{t}") for t in (Topic.BOOK, Topic.FUNDING, Topic.VENUE_STATUS)}
    return conn, subs


def drain(sub: Subscription) -> list[Any]:
    out = []
    while (e := sub.get_nowait()) is not None:
        out.append(e)
    return out


def test_parse_universe() -> None:
    meta, _ctxs = load("meta_and_ctxs.json")
    by_name = {i.symbol: i for i in parse_universe(meta)}
    btc = by_name["BTC"]
    assert (btc.kind, btc.base, btc.quote, btc.settle) == (InstrumentKind.PERPETUAL, "BTC", "USDC", "USDC")
    assert btc.lot_size == Decimal("0.00001")  # szDecimals 5
    assert btc.tick_size == Decimal("0.1")  # at most 6 - szDecimals price decimals (5 significant figures also apply)
    assert btc.min_notional == Decimal(10)
    assert btc.is_inverse is False and btc.contract_size == 1 and btc.active
    pepe = by_name["kPEPE"]
    assert pepe.base == "PEPE" and pepe.contract_size == Decimal(1000)
    assert by_name["MATIC"].active is False  # delisted


async def test_load_instruments_ranks_by_volume() -> None:
    conn, _subs = make()
    conn.http = lambda *a, **k: FakeHttp(load("meta_and_ctxs.json"))  # type: ignore[method-assign, assignment, return-value]
    instruments = await conn.load_instruments()
    ranked = sorted(instruments, key=conn.rank_key, reverse=True)
    assert ranked[0].symbol == "BTC"
    assert conn.rank_key(ranked[0]) > conn.rank_key(ranked[-1])


def test_l2book_snapshot_publishes_book() -> None:
    conn, subs = make()
    conn._books = {"BTC": L2Book("hyperliquid", "BTC")}
    msg = load("l2book_btc.json")
    conn.handle_message(json.dumps(msg), T0)
    (book,) = drain(subs["book"])
    levels = msg["data"]["levels"]
    assert book.bids[0] == (Decimal(levels[0][0]["px"]), Decimal(levels[0][0]["sz"]))
    assert book.asks[0] == (Decimal(levels[1][0]["px"]), Decimal(levels[1][0]["sz"]))
    assert len(book.bids) == 5 and len(book.asks) == 5
    assert book.bids[0][0] > book.bids[-1][0] and book.asks[0][0] < book.asks[-1][0]
    assert book.exchange_ts_ns == msg["data"]["time"] * 1_000_000
    assert conn.state is VenueState.HEALTHY


def test_second_snapshot_replaces_first_and_stale_levels_vanish() -> None:
    conn, subs = make()
    conn._books = {"BTC": L2Book("hyperliquid", "BTC")}
    msg = load("l2book_btc.json")
    conn.handle_message(json.dumps(msg), T0)
    msg2 = json.loads(json.dumps(msg))
    msg2["data"]["levels"][0] = msg2["data"]["levels"][0][:1]
    conn.handle_message(json.dumps(msg2), T0 + 1)
    updates = drain(subs["book"])
    assert len(updates[-1].bids) == 1


def test_crossed_or_empty_snapshot_is_not_published() -> None:
    conn, subs = make()
    conn._books = {"BTC": L2Book("hyperliquid", "BTC")}
    msg = load("l2book_btc.json")
    crossed = json.loads(json.dumps(msg))
    crossed["data"]["levels"][1] = [{"px": crossed["data"]["levels"][0][0]["px"], "sz": "1", "n": 1}]
    conn.handle_message(json.dumps(crossed), T0)
    empty = json.loads(json.dumps(msg))
    empty["data"]["levels"] = [[], []]
    conn.handle_message(json.dumps(empty), T0)
    assert drain(subs["book"]) == []


def test_other_channels_and_unknown_coins_are_ignored() -> None:
    conn, subs = make()
    conn._books = {"BTC": L2Book("hyperliquid", "BTC")}
    conn.handle_message('{"channel":"pong"}', T0)
    conn.handle_message('{"channel":"subscriptionResponse","data":{}}', T0)
    msg = load("l2book_btc.json")
    msg["data"]["coin"] = "DOGE"
    conn.handle_message(json.dumps(msg), T0)
    assert drain(subs["book"]) == []


def test_funding_updates_hourly_with_next_funding() -> None:
    conn, _subs = make()
    meta, ctxs = load("meta_and_ctxs.json")
    updates = conn.funding_updates({"BTC", "kPEPE"}, meta, ctxs, T0)
    by_symbol = {u.symbol: u for u in updates}
    assert set(by_symbol) == {"BTC", "kPEPE"}
    btc_ctx = ctxs[[u["name"] for u in meta["universe"]].index("BTC")]
    u = by_symbol["BTC"]
    assert u.rate == Decimal(btc_ctx["funding"])
    assert u.interval_s == 3600
    assert u.mark_price == Decimal(btc_ctx["markPx"]) and u.index_price == Decimal(btc_ctx["oraclePx"])
    assert u.next_funding_ns is not None and u.next_funding_ns > T0 and u.next_funding_ns % HOUR_NS == 0


def test_next_funding_is_next_top_of_hour() -> None:
    assert next_funding_ns(0) == HOUR_NS
    assert next_funding_ns(HOUR_NS - 1) == HOUR_NS
    assert next_funding_ns(HOUR_NS) == 2 * HOUR_NS


async def test_poll_funding_publishes_for_subscribed_symbols_only() -> None:
    conn, subs = make()
    conn._books = {"BTC": L2Book("hyperliquid", "BTC")}
    conn.http = lambda *a, **k: FakeHttp(load("meta_and_ctxs.json"))  # type: ignore[method-assign, assignment, return-value]
    await conn._poll_funding()
    assert [u.symbol for u in drain(subs["funding"])] == ["BTC"]


@pytest.mark.live
async def test_live_hyperliquid() -> None:
    conn, subs = make(clock=LiveClock())
    instruments = await conn.load_instruments()
    assert any(i.symbol == "BTC" for i in instruments)
    chosen = sorted((i for i in instruments if i.active), key=conn.rank_key, reverse=True)[:3]
    task = asyncio.create_task(conn.stream(chosen))
    try:
        await asyncio.sleep(15)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await conn.close()
    books = drain(subs["book"])
    funding = drain(subs["funding"])
    assert books, "no books received"
    for b in books:
        assert b.bids and b.asks and b.bids[0][0] < b.asks[0][0]
    assert funding and all(f.interval_s == 3600 for f in funding)
    print("hyperliquid live:", len(books), "books,", len(funding), "funding updates")
