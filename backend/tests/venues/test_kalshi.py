# ruff: noqa: PT018
"""Kalshi connector tests using recorded fixtures (no network)."""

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
from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.core.events import Topic
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext
from arbiter.venues.prediction.kalshi import (
    KalshiConnector,
    apply_orderbook,
    parse_market,
    parse_orderbook,
    tick_size_of,
)

FX = Path(__file__).parent.parent / "fixtures" / "kalshi"
T0 = 1_750_000_000_000_000_000
D = Decimal


def load(name: str) -> Any:
    return json.loads((FX / name).read_text())


def make(clock: Any = None, **options: Any) -> tuple[KalshiConnector, dict[str, Subscription]]:
    bus = EventBus()
    config = VenueConfig(kinds=["outcome"], quotes=["USD"], options=options, depth=20)
    conn = KalshiConnector(ConnectorContext(bus=bus, clock=clock or SimulatedClock(T0), config=config))
    subs = {str(t): bus.subscribe(t, f"test-{t}") for t in (Topic.BOOK, Topic.VENUE_STATUS)}
    return conn, subs


def drain(sub: Subscription) -> list[Any]:
    out = []
    while (e := sub.get_nowait()) is not None:
        out.append(e)
    return out


def test_parse_market_yields_yes_and_no() -> None:
    raw = load("market.json")
    yes, no = parse_market(raw)
    ticker = raw["ticker"]
    assert (yes.symbol, no.symbol) == (f"{ticker}:YES", f"{ticker}:NO")
    assert (yes.outcome_key, no.outcome_key) == ("YES", "NO")
    for inst in (yes, no):
        assert inst.kind is InstrumentKind.OUTCOME and inst.asset_class is AssetClass.PREDICTION
        assert (inst.base, inst.quote) == ("OUTCOME", "USD")
        assert inst.event_key == f"kalshi:{ticker}"
        assert inst.display_name is not None and raw["title"] in inst.display_name
        assert f"closes:{raw['close_time']}" in inst.tags
        assert f"event:{raw['event_ticker']}" in inst.tags
        assert inst.expiry_ns is not None and inst.active
    assert yes.tick_size == D("0.01")  # middle price range step of the fixture


def test_tick_size_defaults_and_inactive_status() -> None:
    assert tick_size_of({}) == D("0.01")
    raw = {**load("market.json"), "status": "closed"}
    assert not parse_market(raw)[0].active
    assert parse_market({**raw, "market_type": "scalar"}) == []


def test_parse_orderbook_dollar_format() -> None:
    ob = load("orderbook.json")
    yes, no = parse_orderbook(ob)
    assert yes[0] == (D("0.3200"), D("3658.68"))
    assert no[-1] == (D("0.6300"), D("11171.52"))


def test_parse_orderbook_legacy_cents_and_invalid_levels() -> None:
    yes, no = parse_orderbook({"orderbook": {"yes": [[40, 10], [0, 5], [100, 5]], "no": [[55, 7], [30, 0]]}})
    assert yes == [(D("0.4"), D(10))]
    assert no == [(D("0.55"), D(7))]
    assert parse_orderbook({"orderbook": {"yes": None, "no": None}}) == ([], [])
    assert parse_orderbook({"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}) == ([], [])


def test_yes_asks_come_from_no_bids_and_vice_versa() -> None:
    yes_bids = [(D("0.40"), D(10)), (D("0.38"), D(5))]
    no_bids = [(D("0.55"), D(7)), (D("0.50"), D(3))]
    yb, nb = L2Book("kalshi", "T:YES"), L2Book("kalshi", "T:NO")
    apply_orderbook(yb, nb, yes_bids, no_bids, depth=20)
    assert yb.top_bids(5) == ((D("0.40"), D(10)), (D("0.38"), D(5)))
    assert yb.top_asks(5) == ((D("0.45"), D(7)), (D("0.50"), D(3)))  # 1 - 0.55, 1 - 0.50
    assert nb.top_bids(5) == ((D("0.55"), D(7)), (D("0.50"), D(3)))
    assert nb.top_asks(5) == ((D("0.60"), D(10)), (D("0.62"), D(5)))  # 1 - 0.40, 1 - 0.38


def test_apply_orderbook_truncates_depth() -> None:
    yb, nb = L2Book("kalshi", "T:YES"), L2Book("kalshi", "T:NO")
    levels = [(D(i) / 100, D(1)) for i in range(1, 30)]
    apply_orderbook(yb, nb, levels, levels, depth=5)
    assert len(yb.bids) == 5 and len(yb.asks) == 5
    assert yb.best_bid() == (D("0.29"), D(1))


def prepared(raw: dict[str, Any] | None = None) -> tuple[KalshiConnector, dict[str, Subscription], str]:
    conn, subs = make()
    ticker = load("market.json")["ticker"]
    conn._books = {ticker: (L2Book("kalshi", f"{ticker}:YES"), L2Book("kalshi", f"{ticker}:NO"))}
    return conn, subs, ticker


def test_process_orderbook_publishes_both_outcomes() -> None:
    conn, subs, ticker = prepared()
    conn.process_orderbook(ticker, load("orderbook.json"), T0)
    books = {b.symbol: b for b in drain(subs["book"])}
    assert set(books) == {f"{ticker}:YES", f"{ticker}:NO"}
    yes, no = books[f"{ticker}:YES"], books[f"{ticker}:NO"]
    assert yes.best_bid == (D("0.3600"), D("5213.36"))
    assert yes.best_ask == (D("0.37"), D("11171.52"))  # 1 - best NO bid 0.63
    assert no.best_bid == (D("0.63"), D("11171.52"))
    assert no.best_ask == (D("0.64"), D("5213.36"))  # 1 - best YES bid 0.36
    for book in (yes, no):
        assert book.best_bid is not None and book.best_ask is not None and book.best_bid[0] < book.best_ask[0]
        assert book.recv_ts_ns == T0


def test_crossed_market_is_not_published() -> None:
    conn, subs, ticker = prepared()
    payload = {"orderbook_fp": {"yes_dollars": [["0.60", "10"]], "no_dollars": [["0.50", "10"]]}}  # 0.60 + 0.50 > 1
    conn.process_orderbook(ticker, payload, T0)
    assert drain(subs["book"]) == []


def test_one_sided_book_publishes_bids_only_for_the_side_that_has_them() -> None:
    conn, subs, ticker = prepared()
    conn.process_orderbook(ticker, {"orderbook_fp": {"yes_dollars": [["0.40", "10"]], "no_dollars": []}}, T0)
    books = {b.symbol.split(":")[1]: b for b in drain(subs["book"])}
    assert books["YES"].bids == ((D("0.40"), D(10)),) and books["YES"].asks == ()
    assert books["NO"].bids == () and books["NO"].asks == ((D("0.60"), D(10)),)


def test_empty_orderbook_publishes_nothing_and_unknown_ticker_ignored() -> None:
    conn, subs, ticker = prepared()
    conn.process_orderbook(ticker, {"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}, T0)
    conn.process_orderbook("OTHER", load("orderbook.json"), T0)
    assert drain(subs["book"]) == []


class FakeRest:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail: dict[str, Exception] = {}

    async def get_json(self, path: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        params = params or {}
        self.calls.append((path, params))
        for ticker, exc in self.fail.items():
            if ticker in path:
                raise exc
        if path == "series":
            return {
                "series": [
                    {"ticker": "LOW", "volume_fp": "10"},
                    {"ticker": "HIGH", "volume_fp": "1000"},
                    {"ticker": "MID", "volume_fp": "500"},
                ]
            }
        if path == "markets":
            base = load("market.json")
            series = params["series_ticker"]
            vol = {"HIGH": "900.00", "MID": "50.00", "LOW": "1.00"}[series]
            return {"markets": [{**base, "ticker": f"{series}-M1", "volume_24h_fp": vol}], "cursor": ""}
        return load("orderbook.json")


async def test_load_instruments_uses_top_series_and_ranks_markets() -> None:
    conn, _subs = make(series_limit=2, max_markets=10)
    fake = FakeRest()
    conn.http = lambda *a, **k: fake  # type: ignore[method-assign, assignment, return-value]
    conn._rest = fake  # type: ignore[assignment]
    instruments = await conn.load_instruments()
    asked = [p["series_ticker"] for path, p in fake.calls if path == "markets"]
    assert asked == ["HIGH", "MID"]  # LOW is below the series limit
    assert all(p["mve_filter"] == "exclude" and p["status"] == "open" for path, p in fake.calls if path == "markets")
    assert [i.symbol for i in instruments] == ["HIGH-M1:YES", "HIGH-M1:NO", "MID-M1:YES", "MID-M1:NO"]
    ranked = sorted(instruments, key=conn.rank_key, reverse=True)
    assert ranked[0].symbol.startswith("HIGH")


async def test_max_markets_caps_instruments() -> None:
    conn, _subs = make(series_limit=3, max_markets=1)
    fake = FakeRest()
    conn.http = lambda *a, **k: fake  # type: ignore[method-assign, assignment, return-value]
    conn._rest = fake  # type: ignore[assignment]
    instruments = await conn.load_instruments()
    assert [i.symbol for i in instruments] == ["HIGH-M1:YES", "HIGH-M1:NO"]


async def test_poll_once_polls_each_market_and_tolerates_partial_failures() -> None:
    conn, subs = make()
    fake = FakeRest()
    conn._rest = fake  # type: ignore[assignment]
    conn._books = {t: (L2Book("kalshi", f"{t}:YES"), L2Book("kalshi", f"{t}:NO")) for t in ("A", "B")}
    fake.fail["markets/B/"] = VenueError("kalshi", "HTTP 404")
    await conn._poll_once()
    assert {b.symbol for b in drain(subs["book"])} == {"A:YES", "A:NO"}
    assert any("depth" in p for _path, p in fake.calls)


async def test_poll_once_raises_when_everything_fails_or_rate_limited() -> None:
    conn, _subs = make()
    fake = FakeRest()
    conn._rest = fake  # type: ignore[assignment]
    conn._books = {t: (L2Book("kalshi", f"{t}:YES"), L2Book("kalshi", f"{t}:NO")) for t in ("A", "B")}
    fake.fail["markets/"] = VenueError("kalshi", "boom")
    with pytest.raises(VenueError):
        await conn._poll_once()
    fake.fail["markets/"] = RateLimitedError("kalshi", 5.0)
    with pytest.raises(RateLimitedError):
        await conn._poll_once()


@pytest.mark.live
async def test_live_kalshi() -> None:
    conn, subs = make(clock=LiveClock(), series_limit=15, max_markets=20)
    instruments = await conn.load_instruments()
    assert len(instruments) >= 20
    assert all(i.event_key and i.event_key.startswith("kalshi:") for i in instruments)
    chosen = sorted((i for i in instruments if i.active), key=conn.rank_key, reverse=True)[:10]
    conn.config = VenueConfig(kinds=["outcome"], quotes=["USD"], poll_interval_s=5, depth=20)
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
        if b.bids and b.asks:
            assert b.bids[0][0] < b.asks[0][0]
        assert all(Decimal(0) < p < Decimal(1) for p, _ in b.bids + b.asks)
    print(
        "kalshi live:",
        len(instruments),
        "instruments,",
        len(books),
        "book updates,",
        len({b.symbol for b in books}),
        "symbols",
    )
