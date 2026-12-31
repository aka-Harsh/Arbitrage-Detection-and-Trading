from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from pathlib import Path

import pytest

from arbiter.bus.bus import EventBus
from arbiter.core.clock import SimulatedClock
from arbiter.core.enums import ExecutionStatus, OpportunityStatus, StrategyKind
from arbiter.core.events import topic_for
from arbiter.core.models import Event, RiskDecision
from arbiter.storage.db import Database
from arbiter.storage.repository import EquityPoint, PersistenceService, Repository
from tests.conftest import T0, make_book
from tests.storage.factories import make_alert, make_fill, make_opp, make_report


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'sub' / 'test.db'}")
    await database.start()
    yield database
    await database.stop()


@pytest.fixture
def repo(db: Database) -> Repository:
    return Repository(db)


async def test_upsert_keeps_latest_state(repo: Repository) -> None:
    await repo.upsert_opportunity(make_opp("a", status=OpportunityStatus.DETECTED, updated_ns=T0 + 10))
    await repo.upsert_opportunity(make_opp("a", status=OpportunityStatus.EXECUTED, updated_ns=T0 + 20))
    await repo.upsert_opportunity(make_opp("a", status=OpportunityStatus.REJECTED, updated_ns=T0 + 15))  # stale
    got = await repo.get_opportunity("a")
    assert got is not None
    assert got.status is OpportunityStatus.EXECUTED
    assert len(await repo.list_opportunities()) == 1
    assert await repo.get_opportunity("missing") is None


async def test_decimal_precision_preserved(repo: Repository) -> None:
    opp = make_opp("a", net="0.123456789012345678")
    await repo.upsert_opportunity(opp)
    assert await repo.get_opportunity("a") == opp


async def test_list_opportunities_filters_and_order(repo: Repository) -> None:
    await repo.save_events(
        [
            make_opp("o1", detected_ns=T0 + 1, status=OpportunityStatus.EXECUTED),
            make_opp("o2", detected_ns=T0 + 2, status=OpportunityStatus.REJECTED, strategy=StrategyKind.TRIANGULAR),
            make_opp("o3", detected_ns=T0 + 3, status=OpportunityStatus.EXECUTED, venues=("beta", "gamma")),
        ]
    )
    assert [o.id for o in await repo.list_opportunities()] == ["o3", "o2", "o1"]
    assert [o.id for o in await repo.list_opportunities(status="executed")] == ["o3", "o1"]
    assert [o.id for o in await repo.list_opportunities(strategy="triangular")] == ["o2"]
    assert [o.id for o in await repo.list_opportunities(venue="gamma")] == ["o3"]
    assert [o.id for o in await repo.list_opportunities(venue="beta")] == ["o3", "o2", "o1"]
    assert await repo.list_opportunities(venue="gam") == []
    assert [o.id for o in await repo.list_opportunities(since_ns=T0 + 2)] == ["o3", "o2"]
    assert [o.id for o in await repo.list_opportunities(limit=1, offset=1)] == ["o2"]


async def test_batch_deduplicates_and_keeps_newest(repo: Repository) -> None:
    await repo.save_events(
        [
            make_opp("a", status=OpportunityStatus.EXECUTED, updated_ns=T0 + 9),
            make_opp("a", status=OpportunityStatus.DETECTED, updated_ns=T0 + 1),
            make_book(ts=T0),  # market data is ignored
        ]
    )
    got = await repo.get_opportunity("a")
    assert got is not None
    assert got.status is OpportunityStatus.EXECUTED


async def test_executions_fills_and_idempotency(repo: Repository) -> None:
    f1 = make_fill("f1", "o1", venue="alpha", ts=T0 + 1)
    f2 = make_fill("f2", "o1", venue="beta", leg=1, ts=T0 + 2)
    report = make_report("o1", fills=(f1, f2), finished_ns=T0 + 100)
    await repo.save_events([report, f1])
    await repo.save_events([report, f1, f2])  # replayed: no duplicates
    assert [f.id for f in await repo.list_fills()] == ["f2", "f1"]
    assert [f.id for f in await repo.list_fills(opportunity_id="o1")] == ["f2", "f1"]
    assert await repo.list_fills(opportunity_id="nope") == []
    assert await repo.get_execution("o1") == report
    assert [r.opportunity_id for r in await repo.list_executions()] == ["o1"]
    await repo.save_execution(make_report("o1", realized="9", finished_ns=T0 + 50))  # older: ignored
    stored = await repo.get_execution("o1")
    assert stored is not None
    assert stored.realized_net == Decimal("1.0")
    await repo.save_fill(f1)
    assert len(await repo.list_fills()) == 2


async def test_alerts(repo: Repository) -> None:
    await repo.save_alert(make_alert("a", ts=T0 + 1))
    await repo.save_alert(make_alert("b", ts=T0 + 2))
    assert [a.code for a in await repo.list_alerts()] == ["b", "a"]
    assert len(await repo.list_alerts(limit=1)) == 1
    assert await repo.list_alerts(severity="critical") == []


async def test_risk_round_trip(repo: Repository) -> None:
    decision = RiskDecision(approved=False, checks={"kill_switch": True, "max_notional": False}, reasons=("too big",))
    await repo.save_risk("o1", decision)
    await repo.save_risk("o1", decision)
    assert await repo.get_risk("o1") == decision
    assert await repo.get_risk("zzz") is None


async def test_equity_points_thinned_oldest_first(repo: Repository) -> None:
    for i in range(1200):
        await repo.add_equity_point(EquityPoint(T0 + i, Decimal(100000 + i), Decimal(i), "USD"))
    pts = await repo.equity_points(max_points=500)
    assert len(pts) <= 500
    assert pts[0].ts_ns == T0
    assert pts[-1].ts_ns == T0 + 1199
    assert [p.ts_ns for p in pts] == sorted(p.ts_ns for p in pts)
    window = await repo.equity_points(since_ns=T0 + 1100, until_ns=T0 + 1104)
    assert [p.ts_ns for p in window] == [T0 + 1100 + i for i in range(5)]
    assert await repo.purge_equity_before(T0 + 1000) == 1000


async def test_pnl_aggregates(repo: Repository) -> None:
    fills_o1 = (
        make_fill("a", "o1", venue="alpha", qty="1", price="100"),
        make_fill("b", "o1", venue="beta", qty="1", price="300"),
    )
    await repo.save_events(
        [
            make_opp("o1", status=OpportunityStatus.EXECUTED),
            make_report("o1", realized="10", fills=fills_o1, finished_ns=T0 + 1000),
            make_report(
                "o2", strategy=StrategyKind.TRIANGULAR, realized="-4", status=ExecutionStatus.FAILED, finished_ns=T0 + 5
            ),
            make_report("o3", realized="2", fills=(make_fill("c", "o3", venue="alpha"),), finished_ns=T0 + 6),
        ]
    )
    assert await repo.pnl_by_strategy() == {"cross_venue": Decimal("12.0"), "triangular": Decimal("-4")}
    assert await repo.pnl_by_venue() == {"alpha": Decimal("4.5"), "beta": Decimal("7.5")}
    costs = await repo.cost_totals()
    assert costs.fees == Decimal("2")
    assert costs.latency_penalty == Decimal("0.5")
    assert costs.failed_legs == Decimal("4")
    assert await repo.count_executions() == 3
    assert await repo.count_executions(since_ns=T0 + 6) == 2
    assert await repo.realized_since(T0 + 6) == Decimal("12")


async def test_persistence_service_batches_from_bus(repo: Repository) -> None:
    bus, clock = EventBus(), SimulatedClock(T0)
    points = iter([EquityPoint(T0 + 60, Decimal("100"), Decimal("0"), "USD")])
    svc = PersistenceService(
        bus, clock, repo, batch_size=50, equity_provider=lambda: next(points, None), equity_interval_s=60
    )
    await svc.start()
    for i in range(120):
        opp = make_opp(f"o{i}", detected_ns=T0 + i)
        bus.publish(topic_for(opp), opp)
    bus.publish("book", make_book(ts=T0))
    bus.publish("alert", make_alert(ts=T0))
    await svc.flush()
    assert svc.persisted == 121  # opportunities + alert; the book is not persisted
    assert len(await repo.list_opportunities(limit=500)) == 120
    clock.advance_to(T0 + 61_000_000_000)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if await repo.equity_points():
            break
    assert len(await repo.equity_points()) == 1
    bus.publish("opportunity", make_opp("late", detected_ns=T0 + 999))
    await svc.stop()  # drains what is queued
    assert await repo.get_opportunity("late") is not None


async def test_persistence_retries_after_failure(repo: Repository) -> None:
    bus, clock = EventBus(), SimulatedClock(T0)
    calls = {"n": 0}
    real = repo.save_events

    async def flaky(events: Sequence[Event]) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db down")
        await real(events)

    repo.save_events = flaky  # type: ignore[method-assign]
    svc = PersistenceService(bus, clock, repo, retry_delay_s=5)
    await svc.start()
    bus.publish("opportunity", make_opp("a"))
    await svc.flush()
    assert svc.failures == 1
    assert await repo.get_opportunity("a") is None
    bus.publish("opportunity", make_opp("b", detected_ns=T0 + 1))
    await svc.stop()  # final write retries everything pending
    assert await repo.get_opportunity("a") is not None
    assert await repo.get_opportunity("b") is not None
