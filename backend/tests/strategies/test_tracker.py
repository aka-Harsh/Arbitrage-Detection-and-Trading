from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from arbiter.bus.bus import EventBus
from arbiter.config.schema import StrategyConfig
from arbiter.core.clock import NS_PER_SECOND, SimulatedClock
from arbiter.core.enums import ExecutionStatus, OpportunityStatus, Side, StrategyKind
from arbiter.core.events import Topic
from arbiter.core.ids import IdGenerator
from arbiter.core.models import CostBreakdown, ExecutionReport, Leg, Opportunity
from arbiter.strategies.tracker import OpportunityTracker

from .fakes import T0, D

S = NS_PER_SECOND


class Recorder:
    def __init__(self) -> None:
        self.events: list[Opportunity] = []

    def publish(self, topic: Topic | str, event: Any) -> None:
        assert topic == Topic.OPPORTUNITY
        self.events.append(event)


def cand(
    key: str = "k1",
    net: str = "10",
    bps: str = "50",
    kind: StrategyKind = StrategyKind.CROSS_VENUE,
    symbols: tuple[str, str] = ("AAA", "BBB"),
    **kw: Any,
) -> Opportunity:
    legs = tuple(
        Leg(venue="alpha", symbol=s, side=side, qty=D("1"), price=D("100"), limit_price=D("100"), quote="USD")
        for s, side in zip(symbols, (Side.BUY, Side.SELL), strict=True)
    )
    return Opportunity(
        id="",
        key=key,
        strategy=kind,
        status=OpportunityStatus.DETECTED,
        legs=legs,
        ccy="USD",
        notional=D("1000"),
        costs=CostBreakdown(gross=D(net)),
        net_profit=D(net),
        net_profit_bps=D(bps),
        confidence=0.9,
        detected_ns=T0,
        data_ts_ns=T0,
        **kw,
    )


@pytest.fixture
def rec() -> Recorder:
    return Recorder()


@pytest.fixture
def clock() -> SimulatedClock:
    return SimulatedClock(start_ns=T0)


@pytest.fixture
def tracker(rec: Recorder, clock: SimulatedClock) -> OpportunityTracker:
    cfg = StrategyConfig(min_net_profit=D("1"), min_net_bps=D("5"), cooldown_s=5.0, max_anomaly_bps=D("500"))
    return OpportunityTracker(rec, clock, IdGenerator(seed=7), {"cross_venue": cfg, "funding": cfg}, ttl_s=5.0)


KIND = StrategyKind.CROSS_VENUE


def test_new_candidate_gets_id_and_publishes(tracker: OpportunityTracker, rec: Recorder) -> None:
    (opp,) = tracker.submit([cand()], kind=KIND)
    assert opp.id.startswith("opp_")
    assert opp.status is OpportunityStatus.DETECTED
    assert opp.expires_ns == T0 + 5 * S
    assert opp.meta["peak_net_profit"] == "10"
    assert rec.events == [opp]
    assert tracker.get(opp.id) == opp


def test_bus_integration() -> None:
    bus = EventBus()
    sub = bus.subscribe(Topic.OPPORTUNITY, "t")
    tr = OpportunityTracker(bus, SimulatedClock(T0), IdGenerator(seed=1), {"cross_venue": StrategyConfig()})
    tr.submit([cand()], kind=KIND)
    assert sub.get_nowait() is not None


def test_dedupe_updates_in_place_and_keeps_best(
    tracker: OpportunityTracker, rec: Recorder, clock: SimulatedClock
) -> None:
    (first,) = tracker.submit([cand(net="10")], kind=KIND)
    clock.advance_to(T0 + 1 * S)
    (second,) = tracker.submit([cand(net="25")], kind=KIND)
    clock.advance_to(T0 + 2 * S)
    (third,) = tracker.submit([cand(net="15")], kind=KIND)
    assert first.id == second.id == third.id
    assert len(tracker.open_opportunities()) == 1
    assert third.net_profit == D("15")  # record reflects the latest data
    assert third.meta["peak_net_profit"] == "25"
    assert third.meta["updates"] == "3"
    assert third.meta["duration_ms"] == "2000"
    best = tracker.best_seen("k1")
    assert best is not None
    assert best.net_profit == D("25")
    assert tracker.stats.detected == 1
    assert [e.id for e in rec.events] == [first.id] * 3


def test_update_publishing_is_throttled(tracker: OpportunityTracker, rec: Recorder, clock: SimulatedClock) -> None:
    tracker.submit([cand()], kind=KIND)
    clock.advance_to(T0 + 100_000_000)  # 0.1 s
    tracker.submit([cand(net="11")], kind=KIND)
    assert len(rec.events) == 1
    clock.advance_to(T0 + 300_000_000)  # 0.3 s since the last publish
    tracker.submit([cand(net="12")], kind=KIND)
    assert len(rec.events) == 2


def test_distinct_keys_are_separate(tracker: OpportunityTracker) -> None:
    tracker.submit([cand("k1"), cand("k2")], kind=KIND)
    assert len(tracker.open_opportunities()) == 2


def test_anomaly_rejected_and_never_tracked(tracker: OpportunityTracker, rec: Recorder) -> None:
    assert tracker.submit([cand(bps="900", net="90")], kind=KIND) == []
    assert tracker.open_opportunities() == []
    (event,) = rec.events
    assert event.status is OpportunityStatus.REJECTED
    assert event.reason is not None
    assert "anomaly" in event.reason
    assert tracker.stats.anomalies == 1


def test_repeated_anomalies_publish_once_per_cooldown(
    tracker: OpportunityTracker, rec: Recorder, clock: SimulatedClock
) -> None:
    tracker.submit([cand(bps="900")], kind=KIND)
    clock.advance_to(T0 + 1 * S)
    tracker.submit([cand(bps="900")], kind=KIND)
    assert len(rec.events) == 1
    clock.advance_to(T0 + 6 * S)
    tracker.submit([cand(bps="900")], kind=KIND)
    assert len(rec.events) == 2


def test_anomaly_expires_an_open_opportunity(tracker: OpportunityTracker) -> None:
    tracker.submit([cand()], kind=KIND)
    tracker.submit([cand(bps="900")], kind=KIND)
    assert tracker.open_opportunities() == []
    assert tracker.history()[0].status is OpportunityStatus.EXPIRED


def test_below_threshold_candidates_are_dropped(tracker: OpportunityTracker, rec: Recorder) -> None:
    assert tracker.submit([cand(net="0.5", bps="50")], kind=KIND) == []
    assert tracker.submit([cand(net="10", bps="1")], kind=KIND) == []
    assert rec.events == []
    assert tracker.stats.below_threshold == 2


def test_cooldown_after_execution(tracker: OpportunityTracker, rec: Recorder, clock: SimulatedClock) -> None:
    (opp,) = tracker.submit([cand()], kind=KIND)
    closed = tracker.set_status(opp.id, OpportunityStatus.EXECUTED)
    assert closed is not None
    assert closed.status is OpportunityStatus.EXECUTED
    assert tracker.in_cooldown("k1")
    clock.advance_to(T0 + 2 * S)
    assert tracker.submit([cand()], kind=KIND) == []
    assert tracker.stats.cooldown_drops == 1
    clock.advance_to(T0 + 6 * S)
    (again,) = tracker.submit([cand()], kind=KIND)
    assert again.id != opp.id
    assert not tracker.in_cooldown("k1")


def test_cooldown_after_failed_execution(tracker: OpportunityTracker, clock: SimulatedClock) -> None:
    (opp,) = tracker.submit([cand()], kind=KIND)
    report = ExecutionReport(
        opportunity_id=opp.id,
        strategy=KIND,
        status=ExecutionStatus.FAILED,
        legs=(),
        fills=(),
        ccy="USD",
        expected_net=D("10"),
        realized_net=D("0"),
        started_ns=T0,
        finished_ns=T0,
    )
    closed = tracker.on_execution(report)
    assert closed is not None
    assert closed.status is OpportunityStatus.MISSED
    assert tracker.in_cooldown("k1")
    assert tracker.submit([cand()], kind=KIND) == []


def test_completed_execution_marks_executed(tracker: OpportunityTracker) -> None:
    (opp,) = tracker.submit([cand()], kind=KIND)
    report = ExecutionReport(
        opportunity_id=opp.id,
        strategy=KIND,
        status=ExecutionStatus.COMPLETED,
        legs=(),
        fills=(),
        ccy="USD",
        expected_net=D("10"),
        realized_net=D("9"),
        started_ns=T0,
        finished_ns=T0,
    )
    closed = tracker.on_execution(report)
    assert closed is not None
    assert closed.status is OpportunityStatus.EXECUTED
    assert tracker.get(opp.id) is None


def test_in_flight_opportunity_is_not_overwritten(tracker: OpportunityTracker, clock: SimulatedClock) -> None:
    (opp,) = tracker.submit([cand(net="10")], kind=KIND)
    tracker.set_status(opp.id, OpportunityStatus.APPROVED)
    tracker.set_status(opp.id, OpportunityStatus.EXECUTING)
    clock.advance_to(T0 + 1 * S)
    (kept,) = tracker.submit([cand(net="99")], kind=KIND)
    assert kept.net_profit == D("10")
    assert kept.status is OpportunityStatus.EXECUTING
    clock.advance_to(T0 + 60 * S)
    assert tracker.on_timer(clock.now_ns()) == []  # never expire while executing


def test_risk_rejection_closes_with_reason_and_cooldown(tracker: OpportunityTracker, rec: Recorder) -> None:
    (opp,) = tracker.submit([cand()], kind=KIND)
    closed = tracker.set_status(opp.id, OpportunityStatus.REJECTED, "risk: exposure limit")
    assert closed is not None
    assert closed.reason == "risk: exposure limit"
    assert rec.events[-1] == closed
    assert tracker.in_cooldown("k1")


def test_unknown_id_is_ignored(tracker: OpportunityTracker) -> None:
    assert tracker.set_status("nope", OpportunityStatus.EXECUTED) is None


def test_expires_when_book_changed_and_no_longer_qualifies(tracker: OpportunityTracker, rec: Recorder) -> None:
    (opp,) = tracker.submit([cand()], kind=KIND, trigger=("alpha", "AAA"))
    out = tracker.submit([], kind=KIND, trigger=("alpha", "AAA"))  # the book changed, nothing qualifies
    assert out == []
    assert tracker.open_opportunities() == []
    closed = rec.events[-1]
    assert closed.id == opp.id
    assert closed.status is OpportunityStatus.EXPIRED
    assert closed.reason == "no_longer_qualifies"
    assert closed.meta["end_reason"] == "no_longer_qualifies"


def test_unrelated_update_does_not_expire(tracker: OpportunityTracker) -> None:
    tracker.submit([cand()], kind=KIND)
    tracker.submit([], kind=KIND, trigger=("alpha", "ZZZ"))
    assert len(tracker.open_opportunities()) == 1


def test_other_strategy_kind_is_not_expired(tracker: OpportunityTracker) -> None:
    tracker.submit([cand()], kind=KIND)
    tracker.submit([], kind=StrategyKind.FUNDING, trigger=("alpha", "AAA"))
    assert len(tracker.open_opportunities()) == 1


def test_reconfirmed_opportunity_survives_trigger(tracker: OpportunityTracker) -> None:
    tracker.submit([cand()], kind=KIND, trigger=("alpha", "AAA"))
    tracker.submit([cand(net="12")], kind=KIND, trigger=("alpha", "AAA"))
    assert len(tracker.open_opportunities()) == 1


def test_ttl_expiry_records_duration_and_peak(
    tracker: OpportunityTracker, rec: Recorder, clock: SimulatedClock
) -> None:
    tracker.submit([cand(net="10")], kind=KIND)
    clock.advance_to(T0 + 2 * S)
    tracker.submit([cand(net="30")], kind=KIND)  # refreshes expiry to T0 + 7 s
    clock.advance_to(T0 + 6 * S)
    assert tracker.on_timer(clock.now_ns()) == []
    clock.advance_to(T0 + 8 * S)
    (closed,) = tracker.on_timer(clock.now_ns())
    assert closed.status is OpportunityStatus.EXPIRED
    assert closed.reason == "ttl_expired"
    assert closed.meta["peak_net_profit"] == "30"
    assert closed.meta["duration_ms"] == "8000"
    assert rec.events[-1] == closed
    assert tracker.open_opportunities() == []
    assert tracker.stats.expired == 1


def test_strategy_supplied_expiry_is_respected(tracker: OpportunityTracker, clock: SimulatedClock) -> None:
    tracker.submit([cand(expires_ns=T0 + 100 * S)], kind=KIND)
    clock.advance_to(T0 + 50 * S)
    assert tracker.on_timer(clock.now_ns()) == []
    clock.advance_to(T0 + 101 * S)
    assert len(tracker.on_timer(clock.now_ns())) == 1


def test_candidates_of_other_kind_are_ignored(tracker: OpportunityTracker) -> None:
    assert tracker.submit([cand(kind=StrategyKind.FUNDING)], kind=KIND) == []


def test_history_is_bounded(rec: Recorder, clock: SimulatedClock) -> None:
    tr = OpportunityTracker(rec, clock, IdGenerator(seed=1), {"cross_venue": StrategyConfig()}, history_size=3)
    for i in range(6):
        (o,) = tr.submit([cand(f"k{i}", net="10", bps="50")], kind=KIND)
        tr.set_status(o.id, OpportunityStatus.EXPIRED)
    assert len(tr.history()) == 3


def test_unconfigured_strategy_uses_defaults(rec: Recorder, clock: SimulatedClock) -> None:
    tr = OpportunityTracker(rec, clock, IdGenerator(seed=1), {})
    assert tr.submit([cand(net=str(Decimal("0.1")), bps="1")], kind=KIND) == []  # default min 0.50
    assert len(tr.submit([cand()], kind=KIND)) == 1
