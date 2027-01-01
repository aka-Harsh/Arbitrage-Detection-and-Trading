"""Betfair Exchange connector tests with documented betting API response shapes."""

from __future__ import annotations

import asyncio
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from arbiter.bus.bus import EventBus
from arbiter.config.schema import VenueConfig
from arbiter.core.clock import SimulatedClock
from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.errors import CredentialsMissingError, RateLimitedError, VenueError
from arbiter.core.events import Topic
from arbiter.venues.base import ConnectorContext
from arbiter.venues.sports.betfair import (
    BetfairConnector,
    parse_catalogue,
    parse_market_books,
    runner_outcome_key,
)

FIX = Path(__file__).parent.parent / "fixtures" / "betfair"
T0 = 1_750_000_000_000_000_000
ARSENAL = "1.230001001:47972"
CHELSEA = "1.230001001:55190"
DRAW = "1.230001001:58805"


def load(name: str) -> Any:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def make(monkeypatch: pytest.MonkeyPatch, **cfg: Any) -> tuple[BetfairConnector, EventBus]:
    monkeypatch.setenv("BF_APP_T", "app-key")
    monkeypatch.setenv("BF_SESSION_T", "session-token")
    bus = EventBus()
    config = VenueConfig(
        kinds=["outcome"],
        quotes=["GBP"],
        api_key_env="BF_APP_T",
        options={"session_token_env": "BF_SESSION_T"},
        **cfg,
    )
    return BetfairConnector(ConnectorContext(bus=bus, clock=SimulatedClock(T0), config=config)), bus


class FakeHttp:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.requests: list[tuple[str, str, Any, dict[str, str]]] = []

    async def request_json(
        self, method: str, path: str, *, json_body: Any = None, headers: Any = None, **kw: Any
    ) -> Any:
        self.requests.append((method, path, json_body, headers))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def drain(sub: Any) -> list[Any]:
    out = []
    while (item := sub.get_nowait()) is not None:
        out.append(item)
    return out


# -- parsing ---------------------------------------------------------------------


def test_runner_outcome_key() -> None:
    assert runner_outcome_key("The Draw") == "DRAW"
    assert runner_outcome_key("Arsenal") == "Arsenal"


def test_parse_catalogue() -> None:
    instruments = parse_catalogue("betfair", load("catalogue.json"), currency="GBP")
    assert len(instruments) == 6
    arsenal = next(i for i in instruments if i.symbol == ARSENAL)
    assert arsenal.kind is InstrumentKind.OUTCOME
    assert arsenal.asset_class is AssetClass.SPORTS
    assert (arsenal.base, arsenal.quote) == ("OUTCOME", "GBP")
    assert arsenal.event_key == "betfair:1.230001001"
    assert arsenal.outcome_key == "Arsenal"
    assert arsenal.display_name == "Arsenal v Chelsea - Arsenal"
    assert "closes:2030-09-10T14:00:00.000Z" in arsenal.tags
    assert "country:GB" in arsenal.tags
    assert arsenal.expiry_ns == 1915279200 * 10**9
    draw = next(i for i in instruments if i.symbol == DRAW)
    assert draw.outcome_key == "DRAW"
    # the same selection id in two markets stays distinct because the symbol includes the market
    assert len({i.symbol for i in instruments}) == 6


def test_parse_catalogue_ignores_broken_markets() -> None:
    assert parse_catalogue("betfair", [{"marketId": "1.1"}, {"marketStartTime": "x"}], currency="GBP") == []


def test_back_is_ask_and_lay_is_bid_in_payout_units() -> None:
    symbols = {s: s for s in (ARSENAL, CHELSEA, DRAW)}
    updates, delayed = parse_market_books("betfair", load("market_book.json")[:1], symbols, recv_ts_ns=5)
    assert delayed == []
    by = {u.symbol: u for u in updates}
    arsenal = by[ARSENAL]
    assert arsenal.asks == (
        (Decimal(1) / Decimal("2.5"), Decimal("250.0")),
        (Decimal(1) / Decimal("2.48"), Decimal("124.00")),
    )
    assert arsenal.bids[0] == (Decimal(1) / Decimal("2.52"), Decimal("100.80"))
    assert arsenal.bids[0][0] > arsenal.bids[1][0]
    assert arsenal.asks[0][0] < arsenal.asks[1][0]
    assert arsenal.best_bid is not None
    assert arsenal.best_ask is not None
    assert arsenal.best_bid[0] < arsenal.best_ask[0]
    assert arsenal.recv_ts_ns == 5
    assert by[DRAW].bids == ()
    assert len(by[DRAW].asks) == 1


def test_suspended_market_yields_empty_books() -> None:
    symbols = {"1.230001002:1001": "1.230001002:1001"}
    updates, _ = parse_market_books("betfair", load("market_book.json")[1:], symbols, recv_ts_ns=1)
    assert len(updates) == 1
    assert updates[0].asks == ()
    assert updates[0].bids == ()


def test_inplay_removed_runner_and_delayed_data() -> None:
    rows = load("market_book.json")[:1]
    symbols = {ARSENAL: ARSENAL, CHELSEA: CHELSEA}
    rows[0]["runners"][1]["status"] = "REMOVED"
    updates, _ = parse_market_books("betfair", rows, symbols, recv_ts_ns=1)
    assert next(u for u in updates if u.symbol == CHELSEA).asks == ()
    rows[0]["inplay"] = True
    updates, _ = parse_market_books("betfair", rows, symbols, recv_ts_ns=1)
    assert all(not u.asks and not u.bids for u in updates)
    rows[0]["inplay"] = False
    rows[0]["isMarketDataDelayed"] = True
    updates, delayed = parse_market_books("betfair", rows, symbols, recv_ts_ns=1)
    assert updates == []
    assert delayed == ["1.230001001"]


def test_crossed_runner_is_skipped_and_bad_levels_ignored() -> None:
    rows = load("market_book.json")[:1]
    rows[0]["runners"][0]["ex"]["availableToLay"] = [{"price": 2.4, "size": 5}]  # lay below back: corrupt
    rows[0]["runners"][1]["ex"]["availableToBack"] = [{"price": 1.0, "size": 5}, {"price": "x", "size": 1}]
    updates, _ = parse_market_books("betfair", rows, {ARSENAL: ARSENAL, CHELSEA: CHELSEA}, recv_ts_ns=1)
    assert [u.symbol for u in updates] == [CHELSEA]
    assert updates[0].asks == ()


# -- connector -------------------------------------------------------------------


async def test_call_sends_credentials_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    fake = FakeHttp([])
    monkeypatch.setattr(conn, "http", lambda *a, **k: fake)
    await conn.call("listMarketBook", {"marketIds": ["1.1"]})
    method, path, body, headers = fake.requests[0]
    assert (method, path, body) == ("POST", "listMarketBook/", {"marketIds": ["1.1"]})
    assert headers["X-Application"] == "app-key"
    assert headers["X-Authentication"] == "session-token"


async def test_session_errors_stop_the_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    text = json.dumps(load("error_invalid_session.json"))
    monkeypatch.setattr(conn, "http", lambda *a, **k: FakeHttp(VenueError("betfair", f"HTTP 400 for x: {text}")))
    with pytest.raises(CredentialsMissingError):
        await conn.call("listMarketBook", {})
    assert conn.state is VenueState.FAILED


async def test_throttling_and_other_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    monkeypatch.setattr(conn, "http", lambda *a, **k: FakeHttp(VenueError("betfair", "TOO_MANY_REQUESTS")))
    with pytest.raises(RateLimitedError):
        await conn.call("listMarketBook", {})
    monkeypatch.setattr(conn, "http", lambda *a, **k: FakeHttp(VenueError("betfair", "INVALID_INPUT_DATA")))
    with pytest.raises(VenueError):
        await conn.call("listMarketBook", {})


async def test_load_instruments_request_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    fake = FakeHttp(load("catalogue.json"))
    monkeypatch.setattr(conn, "http", lambda *a, **k: fake)
    instruments = await conn.load_instruments()
    assert len(instruments) == 6
    _, path, body, _ = fake.requests[0]
    assert path == "listMarketCatalogue/"
    assert body["filter"]["marketTypeCodes"] == ["MATCH_ODDS"]
    assert body["filter"]["eventTypeIds"] == ["1"]
    assert body["filter"]["inPlayOnly"] is False
    assert body["filter"]["marketStartTime"]["from"] == "2025-06-15T15:06:40Z"
    assert set(body["marketProjection"]) == {"EVENT", "RUNNER_DESCRIPTION", "MARKET_START_TIME"}


async def test_selection_keeps_whole_markets_earliest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch, max_symbols=4)
    instruments = parse_catalogue("betfair", load("catalogue.json"), currency="GBP")
    chosen = conn.select_instruments(instruments)
    assert len(chosen) == 3
    assert {i.event_key for i in chosen} == {"betfair:1.230001002"}  # starts first; a 4-slot cap fits one market
    conn2, _ = make(monkeypatch, max_symbols=30)
    assert len(conn2.select_instruments(instruments)) == 6
    conn3, _ = make(monkeypatch, symbols=[ARSENAL])
    assert [i.symbol for i in conn3.select_instruments(instruments)] == [ARSENAL]


async def test_poll_publishes_books_and_marks_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, bus = make(monkeypatch)
    instruments = parse_catalogue("betfair", load("catalogue.json"), currency="GBP")
    fake = FakeHttp(load("market_book.json"))
    monkeypatch.setattr(conn, "http", lambda *a, **k: fake)
    books = bus.subscribe(Topic.BOOK, "t")
    await conn.poll_once(instruments)
    _, path, body, _ = fake.requests[0]
    assert path == "listMarketBook/"
    assert body["marketIds"] == ["1.230001001", "1.230001002"]
    assert body["priceProjection"]["priceData"] == ["EX_BEST_OFFERS"]
    published = drain(books)
    assert len(published) == 6  # live market: 3 priced, suspended market: 3 emptied
    assert sum(1 for b in published if b.asks) == 3
    assert conn.state is VenueState.HEALTHY


async def test_poll_chunks_markets_and_flags_delayed_data(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    catalogue = []
    for n in range(30):
        item = json.loads(json.dumps(load("catalogue.json")[0]))
        item["marketId"] = f"1.{n}"
        catalogue.append(item)
    instruments = parse_catalogue("betfair", catalogue, currency="GBP")
    delayed = [{"marketId": "1.0", "isMarketDataDelayed": True, "status": "OPEN", "runners": []}]
    fake = FakeHttp(delayed)
    monkeypatch.setattr(conn, "http", lambda *a, **k: fake)
    await conn.poll_once(instruments)
    assert [len(r[2]["marketIds"]) for r in fake.requests] == [25, 5]
    assert conn.state is VenueState.DEGRADED


async def test_stream_degrades_on_failure_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    instruments = parse_catalogue("betfair", load("catalogue.json"), currency="GBP")
    conn._next_refresh_ns = T0 * 2  # no catalogue refresh during this test
    fake = FakeHttp(VenueError("betfair", "HTTP 500"))
    monkeypatch.setattr(conn, "http", lambda *a, **k: fake)
    task = asyncio.create_task(conn.stream(instruments))
    for _ in range(10):
        await asyncio.sleep(0)
    assert conn.state is VenueState.DEGRADED
    fake.result = load("market_book.json")
    clock: SimulatedClock = conn.ctx.clock  # type: ignore[assignment]
    clock.advance_to(T0 + 6 * 10**9)
    for _ in range(10):
        await asyncio.sleep(0)
    assert conn.state is VenueState.HEALTHY
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_stream_refreshes_catalogue_when_due(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, bus = make(monkeypatch)
    updates = bus.subscribe(Topic.INSTRUMENTS, "t")
    calls: list[str] = []

    async def call(operation: str, body: dict[str, Any]) -> Any:
        calls.append(operation)
        return load("catalogue.json") if operation == "listMarketCatalogue" else []

    conn.call = call  # type: ignore[method-assign]
    task = asyncio.create_task(conn.stream([]))  # _next_refresh_ns is 0, so it refreshes immediately
    for _ in range(10):
        await asyncio.sleep(0)
    assert calls[:2] == ["listMarketCatalogue", "listMarketBook"]
    assert len(updates.get_nowait().instruments) == 6
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_run_without_session_token_disables(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    monkeypatch.delenv("BF_SESSION_T")
    with pytest.raises(CredentialsMissingError):
        await conn.run()
    assert conn.state is VenueState.DISABLED


def test_registry_entry() -> None:
    from arbiter.venues.registry import load_connector_class

    cls = load_connector_class("betfair")
    assert cls is BetfairConnector
    assert cls.requires_credentials


@pytest.mark.live
async def test_live_betfair() -> None:
    """Run for ~15 s against the real exchange. Needs BETFAIR_APP_KEY and BETFAIR_SESSION_TOKEN."""
    if not (os.environ.get("BETFAIR_APP_KEY") and os.environ.get("BETFAIR_SESSION_TOKEN")):
        pytest.skip("BETFAIR_APP_KEY / BETFAIR_SESSION_TOKEN not set")
    from arbiter.core.clock import LiveClock

    bus = EventBus()
    config = VenueConfig(kinds=["outcome"], quotes=["GBP"], api_key_env="BETFAIR_APP_KEY", poll_interval_s=3)
    conn = BetfairConnector(ConnectorContext(bus=bus, clock=LiveClock(), config=config))
    books = bus.subscribe(Topic.BOOK, "live")
    task = asyncio.create_task(conn.run())
    try:
        await asyncio.sleep(15)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await conn.close()
    priced = [b for b in drain(books) if b.asks]
    assert priced, "no priced runner received"
    assert all(0 < b.asks[0][0] < 1 for b in priced)
    assert all(not b.bids or b.bids[0][0] < b.asks[0][0] for b in priced)
