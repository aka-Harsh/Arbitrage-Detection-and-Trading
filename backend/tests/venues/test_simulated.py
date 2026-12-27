"""Simulated venues: determinism, valid books and arbitrage dislocations."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from arbiter.bus.bus import EventBus
from arbiter.config.schema import VenueConfig
from arbiter.core.clock import SimulatedClock
from arbiter.core.enums import VenueState
from arbiter.core.events import Topic
from arbiter.core.models import BookUpdate, Instrument
from arbiter.venues.base import ConnectorContext
from arbiter.venues.registry import load_connector_class
from arbiter.venues.simulated import (
    SharedPath,
    SimAlphaConnector,
    SimBetaConnector,
    _SimConnector,
    reset_shared_paths,
)


@pytest.fixture(autouse=True)
def _fresh_paths() -> None:
    reset_shared_paths()


def make(cls: type[_SimConnector], bus: EventBus, clock: SimulatedClock | None = None, **opts: object) -> _SimConnector:
    cfg = VenueConfig(symbols=["BTCUSDT", "ETHUSDT"], options={"seed": 7, **opts}, poll_interval_s=0.5)
    return cls(ConnectorContext(bus=bus, clock=clock or SimulatedClock(1_000), config=cfg))


async def run_steps(cls: type[_SimConnector], steps: int, **opts: object) -> list[BookUpdate]:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t", maxsize=100_000)
    conn = make(cls, bus, **opts)
    insts = conn.select_instruments(await conn.load_instruments())
    for _ in range(steps):
        conn.publish_step(insts)
    out: list[BookUpdate] = []
    while (item := sub.get_nowait()) is not None:
        out.append(item)
    return out


def test_registry_resolves_both() -> None:
    assert load_connector_class("sim_alpha") is SimAlphaConnector
    assert load_connector_class("sim_beta") is SimBetaConnector


async def test_instruments_and_selection() -> None:
    conn = make(SimAlphaConnector, EventBus())
    insts = await conn.load_instruments()
    assert {i.symbol for i in insts} == {"BTCUSDT", "ETHUSDT"}
    btc = next(i for i in insts if i.symbol == "BTCUSDT")
    assert (btc.base, btc.quote, btc.venue) == ("BTC", "USDT", "sim_alpha")
    assert btc.tick_size > 0
    assert btc.lot_size > 0
    assert len(conn.select_instruments(insts)) == 2


async def test_books_are_valid_sorted_and_uncrossed() -> None:
    books = await run_steps(SimAlphaConnector, 50)
    assert len(books) == 100
    for b in books:
        assert b.bids
        assert b.asks
        assert b.bids[0][0] < b.asks[0][0]
        assert [p for p, _ in b.bids] == sorted((p for p, _ in b.bids), reverse=True)
        assert [p for p, _ in b.asks] == sorted(p for p, _ in b.asks)
        assert all(s > 0 for _, s in b.bids + b.asks)
        assert all(isinstance(p, Decimal) for p, _ in b.bids + b.asks)


async def test_deterministic_for_seed() -> None:
    first = await run_steps(SimBetaConnector, 40)
    reset_shared_paths()
    second = await run_steps(SimBetaConnector, 40)
    assert first == second
    reset_shared_paths()
    other = await run_steps(SimBetaConnector, 40, seed=8)
    assert other != first


async def test_venues_stay_close_without_dislocations() -> None:
    alpha = await run_steps(SimAlphaConnector, 100, dislocation_prob=0.0)
    beta = await run_steps(SimBetaConnector, 100, dislocation_prob=0.0)
    for a, b in zip(alpha, beta, strict=True):
        assert a.symbol == b.symbol
        assert a.mid is not None
        assert b.mid is not None
        assert abs(a.mid - b.mid) / a.mid < Decimal("0.0005")


async def test_dislocations_are_real_arbitrage_after_fees() -> None:
    alpha = await run_steps(SimAlphaConnector, 600, dislocation_prob=0.05)
    beta = await run_steps(SimBetaConnector, 600, dislocation_prob=0.05)
    fee = Decimal("0.001")  # 10 bps per side
    profitable = 0
    for a, b in zip(alpha, beta, strict=True):
        assert a.best_bid
        assert a.best_ask
        assert b.best_bid
        assert b.best_ask
        for buy, sell in ((a, b), (b, a)):
            cost = buy.best_ask[0] * (1 + fee)  # type: ignore[index]
            proceeds = sell.best_bid[0] * (1 - fee)  # type: ignore[index]
            if proceeds > cost:
                profitable += 1
    assert profitable > 0


async def test_no_arbitrage_when_dislocations_off() -> None:
    alpha = await run_steps(SimAlphaConnector, 300, dislocation_prob=0.0)
    beta = await run_steps(SimBetaConnector, 300, dislocation_prob=0.0)
    for a, b in zip(alpha, beta, strict=True):
        assert a.best_bid
        assert a.best_ask
        assert b.best_bid
        assert b.best_ask
        assert a.best_bid[0] < b.best_ask[0]
        assert b.best_bid[0] < a.best_ask[0]


def test_shared_path_is_reproducible_and_lazy() -> None:
    p1, p2 = SharedPath(1, "BTCUSDT"), SharedPath(1, "BTCUSDT")
    assert p1.at(50) == p2.at(50)
    assert p1.at(10) == p2.at(10)


async def test_stream_uses_clock_and_marks_healthy() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.BOOK, "t", maxsize=1000)
    clock = SimulatedClock(1_000)
    conn = make(SimAlphaConnector, bus, clock)
    insts: list[Instrument] = conn.select_instruments(await conn.load_instruments())
    task = asyncio.create_task(conn.stream(insts))
    await asyncio.sleep(0)
    assert len(sub) == 2
    assert conn.state is VenueState.HEALTHY
    clock.advance_to(clock.now_ns() + 500_000_000)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(sub) == 4
    first = sub.get_nowait()
    assert first is not None
    assert first.recv_ts_ns == 1_000
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
