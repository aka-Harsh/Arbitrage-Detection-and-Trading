"""The Odds API connector tests with documented v4 response shapes."""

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
from arbiter.venues.sports.theoddsapi import (
    TheOddsApiConnector,
    odds_to_price,
    outcome_key,
    parse_events,
    parse_time_ns,
)

FIX = Path(__file__).parent.parent / "fixtures" / "theoddsapi"
T0 = 1_750_000_000_000_000_000
EVENT_ID = "bda33adca828c09dc3cac3a856aef176"


def events() -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = json.loads((FIX / "odds_soccer_epl.json").read_text(encoding="utf-8"))
    return data


def make(monkeypatch: pytest.MonkeyPatch, **options: Any) -> tuple[TheOddsApiConnector, EventBus]:
    monkeypatch.setenv("ODDS_KEY_T", "k")
    bus = EventBus()
    config = VenueConfig(
        kinds=["outcome"],
        quotes=["USD"],
        poll_interval_s=300,
        api_key_env="ODDS_KEY_T",
        options={"regions": "uk,eu", "sports": ["soccer_epl"], **options},
    )
    return TheOddsApiConnector(ConnectorContext(bus=bus, clock=SimulatedClock(T0), config=config)), bus


def serve(
    conn: TheOddsApiConnector, status: int = 200, body: Any = None, headers: dict[str, str] | None = None
) -> list[tuple[str, dict[str, str]]]:
    """Replace the network call with a canned response and return the recorded requests."""
    calls: list[tuple[str, dict[str, str]]] = []
    payload = json.dumps(events() if body is None else body).encode()

    async def fetch(path: str, params: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        calls.append((path, params))
        return status, headers or {"x-requests-remaining": "480", "x-requests-used": "20"}, payload

    conn.fetch = fetch  # type: ignore[method-assign]
    return calls


def drain(sub: Any) -> list[Any]:
    out = []
    while (item := sub.get_nowait()) is not None:
        out.append(item)
    return out


# -- conversion ------------------------------------------------------------------


def test_odds_to_price() -> None:
    assert odds_to_price(2.5) == Decimal("0.4")
    assert odds_to_price("2") == Decimal("0.5")
    assert odds_to_price(1.0) is None
    assert odds_to_price(0.5) is None
    assert odds_to_price(-3) is None
    assert odds_to_price("abc") is None
    assert odds_to_price(float("nan")) is None


def test_outcome_key_draw() -> None:
    assert outcome_key("Draw") == "DRAW"
    assert outcome_key(" draw ") == "DRAW"
    assert outcome_key("Arsenal") == "Arsenal"


def test_parse_time() -> None:
    assert parse_time_ns("2030-09-10T00:20:00Z") == 1915230000 * 10**9


def test_parse_events_builds_instruments_per_bookmaker() -> None:
    instruments, books = parse_events(events(), now_ns=T0, max_stake=Decimal(100))
    by_venue: dict[str, list[Any]] = {}
    for i in instruments:
        by_venue.setdefault(i.venue, []).append(i)
    assert set(by_venue) == {"theoddsapi.pinnacle", "theoddsapi.unibet_eu"}
    assert len(by_venue["theoddsapi.pinnacle"]) == 3
    assert len(by_venue["theoddsapi.unibet_eu"]) == 2  # odds of 1.0 rejected, totals market ignored

    arsenal = next(i for i in by_venue["theoddsapi.pinnacle"] if i.outcome_key == "Arsenal")
    assert arsenal.symbol == f"{EVENT_ID}:Arsenal"
    assert arsenal.kind is InstrumentKind.OUTCOME
    assert arsenal.asset_class is AssetClass.SPORTS
    assert (arsenal.base, arsenal.quote) == ("OUTCOME", "USD")
    assert arsenal.event_key == f"theoddsapi:{EVENT_ID}"
    assert arsenal.display_name == "Arsenal vs Chelsea - Arsenal (Pinnacle)"
    assert "closes:2030-09-10T00:20:00Z" in arsenal.tags
    assert "sport:soccer_epl" in arsenal.tags
    draw = next(i for i in by_venue["theoddsapi.unibet_eu"] if i.outcome_key == "DRAW")
    assert draw.symbol == f"{EVENT_ID}:DRAW"
    assert len(books) == len(instruments)


def test_parse_events_book_prices_and_sizes() -> None:
    _, books = parse_events(events(), now_ns=T0, max_stake=Decimal(100))
    book = next(b for b in books if b.venue == "theoddsapi.pinnacle" and b.symbol.endswith(":Arsenal"))
    assert book.bids == ()
    assert book.asks == ((Decimal("0.4"), Decimal(250)),)  # 1/2.5 per unit, 100 staked buys 250 units
    assert book.recv_ts_ns == T0
    assert book.exchange_ts_ns == parse_time_ns("2030-09-09T10:46:09Z")
    for b in books:
        price, size = b.asks[0]
        assert 0 < price < 1
        assert abs(price * size - 100) < Decimal("1e-20")  # filling the book costs exactly max_stake


def test_parse_events_skips_started_events_and_garbage() -> None:
    _, books = parse_events(events(), now_ns=T0, max_stake=Decimal(100))
    assert not any("0000001" in b.symbol for b in books)  # Everton v Fulham started in 2020
    assert parse_events([{"id": "x"}, {"id": "y", "commence_time": "nonsense"}], now_ns=T0, max_stake=Decimal(1)) == (
        [],
        [],
    )


def test_parse_events_dedupes_outcomes() -> None:
    data = events()[:1]
    outcomes = data[0]["bookmakers"][0]["markets"][0]["outcomes"]
    outcomes.append({"name": "Arsenal", "price": 9.0})
    instruments, _ = parse_events(data, now_ns=T0, max_stake=Decimal(100))
    assert len([i for i in instruments if i.venue == "theoddsapi.pinnacle"]) == 3


# -- connector -------------------------------------------------------------------


async def test_request_parameters_and_quota_tracking(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    calls = serve(conn)
    await conn.poll_once()
    path, params = calls[0]
    assert path == "/v4/sports/soccer_epl/odds"
    assert params["oddsFormat"] == "decimal"
    assert params["markets"] == "h2h"
    assert params["regions"] == "uk,eu"
    assert params["apiKey"] == "k"
    assert (conn.quota_remaining, conn.quota_used) == (480, 20)


async def test_load_instruments_publishes_per_bookmaker_updates_once(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, bus = make(monkeypatch)
    serve(conn)
    updates = bus.subscribe(Topic.INSTRUMENTS, "t")
    instruments = await conn.load_instruments()
    assert len(instruments) == 5
    first = drain(updates)
    assert {u.venue for u in first} == {"theoddsapi.pinnacle", "theoddsapi.unibet_eu"}
    assert {len(u.instruments) for u in first} == {3, 2}

    await conn.poll_once()
    assert drain(updates) == []  # unchanged lists are not republished


async def test_poll_publishes_books_and_bookmaker_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, bus = make(monkeypatch, max_stake=50)
    serve(conn)
    books = bus.subscribe(Topic.BOOK, "b")
    updates = bus.subscribe(Topic.INSTRUMENTS, "i")
    await conn.poll_once()
    published = drain(books)
    assert len(published) == 5
    assert {b.venue for b in published} == {"theoddsapi.pinnacle", "theoddsapi.unibet_eu"}
    assert (
        next(b for b in published if b.symbol.endswith(":Arsenal") and b.venue.endswith("pinnacle")).asks[0][1] == 125
    )
    drain(updates)

    only_pinnacle = events()[:1]
    only_pinnacle[0]["bookmakers"] = only_pinnacle[0]["bookmakers"][:1]
    serve(conn, body=only_pinnacle)
    await conn.poll_once()
    gone = drain(updates)
    assert [(u.venue, u.instruments) for u in gone] == [("theoddsapi.unibet_eu", ())]


async def test_errors_map_to_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    serve(conn, status=429, body={"message": "slow down"}, headers={"retry-after": "42"})
    with pytest.raises(RateLimitedError) as exc:
        await conn.fetch_sport("soccer_epl")
    assert exc.value.retry_after_s == 42
    serve(conn, status=401, body={"message": "bad key"})
    with pytest.raises(VenueError):
        await conn.fetch_sport("soccer_epl")
    serve(conn, status=422, body={"message": "invalid"})
    with pytest.raises(VenueError):
        await conn.fetch_sport("soccer_epl")
    serve(conn, status=404, body={"message": "unknown sport"})
    assert await conn.fetch_sport("nope") == []
    serve(conn, body={"not": "a list"})
    with pytest.raises(VenueError):
        await conn.fetch_sport("soccer_epl")


@pytest.mark.parametrize(
    ("remaining", "expected"),
    [(None, 300), (5000, 300), (99, 1200), (19, 6000), (0, 3600)],
)
def test_interval_slows_as_quota_shrinks(monkeypatch: pytest.MonkeyPatch, remaining: int | None, expected: int) -> None:
    conn, _ = make(monkeypatch)
    conn.quota_remaining = remaining
    assert conn.next_interval_s() == expected


async def test_stream_loop_polls_then_sleeps_by_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, bus = make(monkeypatch)
    clock: SimulatedClock = conn.ctx.clock  # type: ignore[assignment]
    serve(conn, headers={"x-requests-remaining": "50"})
    books = bus.subscribe(Topic.BOOK, "b")
    task = asyncio.create_task(conn.stream([]))
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(drain(books)) == 5
    assert conn.state is VenueState.HEALTHY
    clock.advance_to(T0 + 301 * 10**9)  # normal interval would have fired, quota says 4x slower
    for _ in range(10):
        await asyncio.sleep(0)
    assert drain(books) == []
    clock.advance_to(T0 + 1201 * 10**9)
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(drain(books)) == 5
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_exhausted_quota_reports_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    serve(conn, headers={"x-requests-remaining": "0"})
    task = asyncio.create_task(conn.stream([]))
    for _ in range(10):
        await asyncio.sleep(0)
    assert conn.state is VenueState.RATE_LIMITED
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_failed_poll_degrades_instead_of_crashing(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    serve(conn, status=500, body={"message": "oops"})
    task = asyncio.create_task(conn.stream([]))
    for _ in range(10):
        await asyncio.sleep(0)
    assert conn.state is VenueState.DEGRADED
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_run_without_key_disables(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _ = make(monkeypatch)
    monkeypatch.delenv("ODDS_KEY_T")
    with pytest.raises(CredentialsMissingError):
        await conn.run()
    assert conn.state is VenueState.DISABLED


def test_registry_entry() -> None:
    from arbiter.venues.registry import load_connector_class

    cls = load_connector_class("theoddsapi")
    assert cls is TheOddsApiConnector
    assert cls.requires_credentials


@pytest.mark.live
async def test_live_theoddsapi() -> None:
    """One real poll. Needs THE_ODDS_API_KEY; costs a few API credits."""
    key = os.environ.get("THE_ODDS_API_KEY")
    if not key:
        pytest.skip("THE_ODDS_API_KEY not set")
    from arbiter.core.clock import LiveClock

    bus = EventBus()
    config = VenueConfig(
        kinds=["outcome"],
        api_key_env="THE_ODDS_API_KEY",
        options={"regions": "uk", "sports": ["soccer_epl"]},
    )
    conn = TheOddsApiConnector(ConnectorContext(bus=bus, clock=LiveClock(), config=config))
    books = bus.subscribe(Topic.BOOK, "live")
    try:
        await conn.poll_once()
    finally:
        await conn.close()
    assert conn.quota_remaining is not None
    first = books.get_nowait()
    if first is not None:  # off-season leagues legitimately return nothing
        assert first.venue.startswith("theoddsapi.")
        assert 0 < first.asks[0][0] < 1
