from __future__ import annotations

import asyncio
import gzip
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from arbiter.bus.bus import WILDCARD, EventBus, consume
from arbiter.config.schema import StorageConfig
from arbiter.core.clock import NS_PER_SECOND, SimulatedClock
from arbiter.core.enums import ExecutionStatus, OpportunityStatus
from arbiter.core.events import event_ts_ns, topic_for
from arbiter.core.models import BookUpdate, Event, ExecutionReport, Opportunity
from arbiter.replay.backtest import Component, compare, run_backtest
from arbiter.replay.engine import ReplayEngine
from arbiter.storage.recorder import NS_PER_HOUR, EventRecorder, list_recordings
from tests.conftest import make_book
from tests.storage.factories import make_alert, make_fill, make_opp, make_report

H0 = int(datetime(2026, 3, 10, 0, 0, tzinfo=UTC).timestamp()) * NS_PER_SECOND
S = NS_PER_SECOND


async def record(data_dir: Path, events: list[Event], **kw: Any) -> None:
    bus = EventBus()
    rec = EventRecorder(bus, SimulatedClock(H0), StorageConfig(data_dir=data_dir), **kw)
    await rec.start()
    for ev in events:
        bus.publish(topic_for(ev), ev)
    await rec.stop()


def book(ts: int, venue: str = "alpha", bid: str = "100", ask: str = "101") -> BookUpdate:
    return make_book(venue=venue, bids=[(bid, "1")], asks=[(ask, "1")], ts=ts)


async def collect_replay(data_dir: Path, **kw: Any) -> tuple[list[Event], list[int], Any]:
    bus, clock = EventBus(), SimulatedClock(H0)
    seen: list[Event] = []
    times: list[int] = []

    def on_event(item: tuple[str, Event]) -> None:
        seen.append(item[1])
        times.append(clock.now_ns())

    sub = bus.subscribe(WILDCARD, "t")
    task = asyncio.create_task(consume(sub, on_event))
    engine = ReplayEngine(bus, clock, data_dir, **kw)
    stats = await engine.run()
    task.cancel()
    return seen, times, stats


async def test_events_replayed_in_timestamp_order_across_files(tmp_path: Path) -> None:
    # Recorded out of order, spanning two hours and a rotated part file.
    events: list[Event] = [
        book(H0 + NS_PER_HOUR + 5, "beta"),
        book(H0 + 30, "alpha"),
        book(H0 + 10, "beta"),
        book(H0 + NS_PER_HOUR + 1, "alpha"),
        book(H0 + 20, "gamma"),
    ]
    await record(tmp_path, events, rotate_bytes=1, batch_size=1)
    assert len(list_recordings(tmp_path)) >= 2
    seen, _, stats = await collect_replay(tmp_path)
    assert [event_ts_ns(e) for e in seen] == sorted(event_ts_ns(e) for e in events)
    assert stats.events_published == 5
    assert stats.by_topic["book"] == 5
    assert stats.first_ts_ns == H0 + 10
    assert stats.last_ts_ns == H0 + NS_PER_HOUR + 5
    assert stats.span_ns == NS_PER_HOUR - 5


async def test_ties_resolve_in_recorded_order(tmp_path: Path) -> None:
    events: list[Event] = [book(H0 + 7, v) for v in ("c", "a", "b")]
    await record(tmp_path, events)
    seen, _, _ = await collect_replay(tmp_path)
    assert [e.venue for e in seen if isinstance(e, BookUpdate)] == ["c", "a", "b"]


async def test_only_market_data_is_republished(tmp_path: Path) -> None:
    await record(
        tmp_path,
        [
            book(H0 + 1),
            make_opp(detected_ns=H0 + 2),
            make_fill(ts=H0 + 3),
            make_report(finished_ns=H0 + 4),
            make_alert(ts=H0 + 5),
            book(H0 + 6),
        ],
    )
    seen, _, stats = await collect_replay(tmp_path)
    assert [topic_for(e) for e in seen] == ["book", "book"]
    assert stats.events_skipped == 4
    assert stats.events_published == 2


async def test_clock_is_advanced_to_each_event(tmp_path: Path) -> None:
    await record(tmp_path, [book(H0 + 1 * S), book(H0 + 5 * S), book(H0 + 9 * S)])
    _, times, _ = await collect_replay(tmp_path)
    assert times == [H0 + 1 * S, H0 + 5 * S, H0 + 9 * S]


async def test_time_range_filter(tmp_path: Path) -> None:
    await record(tmp_path, [book(H0 + i * S) for i in range(10)] + [book(H0 + 3 * NS_PER_HOUR)])
    bus, clock = EventBus(), SimulatedClock(H0)
    engine = ReplayEngine(bus, clock, tmp_path)
    stats = await engine.run(H0 + 3 * S, H0 + 6 * S)
    assert stats.events_published == 3  # seconds 3, 4, 5
    assert stats.files == 1  # the hour-3 file was never opened
    assert stats.events_skipped == 7


async def test_due_sleepers_run_at_their_deadline(tmp_path: Path) -> None:
    await record(tmp_path, [book(H0 + 1 * S), book(H0 + 10 * S)])
    bus, clock = EventBus(), SimulatedClock(H0)
    woke: list[int] = []

    async def timer() -> None:
        while True:
            await clock.sleep(3)
            woke.append(clock.now_ns())

    task = asyncio.create_task(timer())
    await asyncio.sleep(0)
    stats = await ReplayEngine(bus, clock, tmp_path).run()
    task.cancel()
    # Registered at H0 (deadline +3s), then every 3s of simulated time, never late.
    assert woke == [H0 + 3 * S, H0 + 6 * S, H0 + 9 * S]
    assert stats.timer_wakeups >= 3


async def test_speed_paces_with_wall_clock(tmp_path: Path) -> None:
    await record(tmp_path, [book(H0 + 0 * S), book(H0 + 10 * S), book(H0 + 30 * S)])
    wall = {"now": 100.0}
    delays: list[float] = []

    async def fake_sleep(d: float) -> None:
        delays.append(d)
        wall["now"] += d

    bus, clock = EventBus(), SimulatedClock(H0)
    engine = ReplayEngine(bus, clock, tmp_path, speed=2.0, wall_clock=lambda: wall["now"], wall_sleep=fake_sleep)
    stats = await engine.run()
    assert delays == [5.0, 10.0]  # 10s and 20s of data at 2x
    assert stats.wall_seconds == pytest.approx(15.0)


async def test_speed_zero_never_sleeps(tmp_path: Path) -> None:
    await record(tmp_path, [book(H0), book(H0 + 3600 * S)])
    called: list[float] = []

    async def fake_sleep(d: float) -> None:
        called.append(d)

    engine = ReplayEngine(EventBus(), SimulatedClock(H0), tmp_path, speed=0, wall_sleep=fake_sleep)
    await engine.run()
    assert called == []
    with pytest.raises(ValueError):
        ReplayEngine(EventBus(), SimulatedClock(H0), tmp_path, speed=-1)


async def test_stop_ends_run_early(tmp_path: Path) -> None:
    await record(tmp_path, [book(H0 + i) for i in range(50)])
    bus, clock = EventBus(), SimulatedClock(H0)
    engine = ReplayEngine(bus, clock, tmp_path)
    count = 0

    def on_event(_: Any) -> None:
        nonlocal count
        count += 1
        if count == 5:
            engine.stop()

    task = asyncio.create_task(consume(bus.subscribe("book", "t"), on_event))
    stats = await engine.run()
    task.cancel()
    assert stats.stopped_early
    assert stats.events_published == 5


async def test_corrupt_lines_are_counted_and_skipped(tmp_path: Path) -> None:
    await record(tmp_path, [book(H0 + 1)])
    path = list_recordings(tmp_path)[0].path
    with gzip.open(path, "ab") as fh:
        fh.write(b"not json\n")
        fh.write(b'{"type": "mystery"}\n')
    await record(tmp_path, [book(H0 + 2)])
    seen, _, stats = await collect_replay(tmp_path)
    assert len(seen) == 2
    assert stats.decode_errors == 2


async def test_empty_data_dir(tmp_path: Path) -> None:
    stats = await ReplayEngine(EventBus(), SimulatedClock(H0), tmp_path).run()
    assert stats.events_published == 0
    assert stats.span_ns == 0


# --------------------------------------------------------------------- backtest


class SpreadStrategy:
    """Stub strategy: when beta bids above alpha asks, emit an opportunity, then a report 2s later."""

    def __init__(self, bus: EventBus, clock: SimulatedClock, min_edge: Decimal) -> None:
        self.bus, self.clock, self.min_edge = bus, clock, min_edge
        self.asks: dict[str, Decimal] = {}
        self.bids: dict[str, Decimal] = {}
        self.n = 0
        self.tasks: list[asyncio.Task[None]] = []

    async def start(self) -> None:
        self.sub = self.bus.subscribe("book", "stub")
        self.tasks.append(asyncio.create_task(consume(self.sub, self.on_book)))

    async def stop(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def on_book(self, b: BookUpdate) -> None:
        self.asks[b.venue] = b.asks[0][0]
        self.bids[b.venue] = b.bids[0][0]
        if "alpha" in self.asks and "beta" in self.bids:
            edge = self.bids["beta"] - self.asks["alpha"]
            if edge >= self.min_edge:
                self.n += 1
                opp_id = f"opp{self.n}"
                now = self.clock.now_ns()
                opp = make_opp(opp_id, detected_ns=now, status=OpportunityStatus.APPROVED, net=str(edge))
                self.bus.publish("opportunity", opp)
                self.tasks.append(asyncio.create_task(self.finish(opp_id, edge)))

    async def finish(self, opp_id: str, edge: Decimal) -> None:
        await self.clock.sleep(2)
        self.bus.publish(
            "execution",
            make_report(opp_id, realized=str(edge), finished_ns=self.clock.now_ns(), status=ExecutionStatus.COMPLETED),
        )


async def record_market(data_dir: Path) -> None:
    events: list[Event] = []
    for i in range(30):
        ts = H0 + i * S
        events.append(book(ts, "alpha", bid="99", ask=str(100 + (i % 3))))
        events.append(book(ts + 1, "beta", bid=str(100 + (i % 5)), ask="110"))
    # Noise that a replay must not feed back in.
    events.append(make_opp("old", detected_ns=H0 + 5))
    await record(data_dir, events)


def stub_setup(min_edge: str) -> Any:
    def setup(bus: EventBus, clock: SimulatedClock) -> list[Component]:
        return [SpreadStrategy(bus, clock, Decimal(min_edge))]

    return setup


async def test_backtest_is_deterministic(tmp_path: Path) -> None:
    await record_market(tmp_path)
    first = await run_backtest(tmp_path, stub_setup("1"), drain_s=5)
    second = await run_backtest(tmp_path, stub_setup("1"), drain_s=5)
    assert first.opportunities
    assert first.executions
    assert first.fingerprint == second.fingerprint
    assert first.events == second.events
    assert all(isinstance(o, Opportunity) for o in first.opportunities)
    assert all(isinstance(r, ExecutionReport) for r in first.executions)
    assert first.realized_net == sum((o.net_profit for o in first.opportunities), Decimal(0))
    assert "old" not in first.latest_opportunities  # recorded opportunities are not replayed
    assert first.stats.events_published == 60


async def test_drain_lets_trailing_timers_fire(tmp_path: Path) -> None:
    await record_market(tmp_path)
    cut = await run_backtest(tmp_path, stub_setup("1"))
    drained = await run_backtest(tmp_path, stub_setup("1"), drain_s=5)
    assert len(cut.opportunities) == len(drained.opportunities)
    assert len(drained.executions) == len(drained.opportunities)
    assert len(cut.executions) < len(cut.opportunities)


async def test_backtest_parameters_change_results(tmp_path: Path) -> None:
    await record_market(tmp_path)
    loose = await run_backtest(tmp_path, stub_setup("1"))
    strict = await run_backtest(tmp_path, stub_setup("3"))
    diff = compare(loose, strict)
    assert not diff.identical
    assert diff.opportunity_delta < 0
    assert diff.execution_delta < 0
    assert diff.realized_net_delta < 0
    assert compare(loose, loose).identical


async def test_backtest_range_and_timers_use_simulated_time(tmp_path: Path) -> None:
    await record_market(tmp_path)
    res = await run_backtest(tmp_path, stub_setup("0"), start_ns=H0 + 10 * S, end_ns=H0 + 20 * S)
    assert res.stats.first_ts_ns is not None
    assert res.stats.first_ts_ns >= H0 + 10 * S
    for opp in res.opportunities:
        assert H0 + 10 * S <= opp.detected_ns < H0 + 20 * S
    # Reports that finish after the last event fire only if their timer came due before it.
    for rep, opp in zip(res.executions, res.opportunities, strict=False):
        assert rep.finished_ns >= opp.detected_ns + 2 * S
