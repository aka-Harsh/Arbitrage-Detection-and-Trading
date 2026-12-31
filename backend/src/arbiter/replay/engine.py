"""Deterministic replay of recorded market data.

The engine reads event recordings for a time range, orders them by
``event_ts_ns``, moves a ``SimulatedClock`` to each event's time, lets every
task that is due run, and then re-publishes the event on the bus. Only market
data topics are published; opportunities, fills and alerts in the recording
are skipped because the components under test must produce them again.

Ordering is exact: files are grouped by the UTC hour they cover (the recorder
files an event by its own timestamp), each group is sorted by
``(event_ts_ns, file order, line number)`` and groups are processed in time
order. Ties therefore always resolve the same way, so two runs over the same
input publish the same events in the same order. One hour of market data is
held in memory at a time.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path

import structlog

from arbiter.bus.bus import EventBus
from arbiter.core.clock import NS_PER_SECOND, SimulatedClock
from arbiter.core.events import MARKET_DATA_TOPICS, Topic, decode_event, event_ts_ns, topic_for
from arbiter.core.models import Event
from arbiter.storage.recorder import RecordingFile, list_recordings, read_lines

log = structlog.get_logger(__name__)

_MAX_TIMER_WAKEUPS_PER_GAP = 100_000


@dataclass
class ReplayStats:
    """What a replay run did."""

    files: int = 0
    lines_read: int = 0
    decode_errors: int = 0
    events_published: int = 0
    events_skipped: int = 0
    """Recorded events that were not market data, or fell outside the time range."""
    by_topic: Counter[str] = field(default_factory=Counter)
    first_ts_ns: int | None = None
    last_ts_ns: int | None = None
    timer_wakeups: int = 0
    wall_seconds: float = 0.0
    stopped_early: bool = False

    @property
    def span_ns(self) -> int:
        """Simulated time covered by the published events."""
        if self.first_ts_ns is None or self.last_ts_ns is None:
            return 0
        return self.last_ts_ns - self.first_ts_ns


class ReplayEngine:
    """Re-publishes recorded market data on a bus under simulated time.

    ``speed`` is the replay speed factor: ``0`` runs as fast as possible, ``1``
    paces events in real time, ``10`` runs ten times faster than real time.
    ``drain_s`` keeps simulated time running for that many seconds after the last
    event, so timers that fall due then (for example a simulated order that
    fills 200 ms later) still fire. Pacing is the one place that waits on wall-clock time; ``wall_clock`` and
    ``wall_sleep`` can be replaced in tests.
    """

    def __init__(
        self,
        bus: EventBus,
        clock: SimulatedClock,
        data_dir: Path,
        *,
        speed: float = 0.0,
        drain_s: float = 0.0,
        settle_rounds: int = 3,
        max_settle_iterations: int = 10_000,
        wall_clock: Callable[[], float] = time.monotonic,
        wall_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if speed < 0 or drain_s < 0:
            raise ValueError("speed and drain_s must be >= 0")
        self._bus = bus
        self._clock = clock
        self._data_dir = data_dir
        self.speed = speed
        self._drain_ns = int(drain_s * NS_PER_SECOND)
        self._settle_rounds = settle_rounds
        self._max_settle = max_settle_iterations
        self._wall_clock = wall_clock
        self._wall_sleep = wall_sleep
        self._stop = asyncio.Event()

    def stop(self) -> None:
        """Ask a running replay to finish after the current event."""
        self._stop.set()

    # ------------------------------------------------------------------ reading

    def _load_group(self, files: list[RecordingFile], stats: ReplayStats) -> list[tuple[int, Event]]:
        """Decode one hour of files and return its market data events in replay order."""
        keyed: list[tuple[int, int, int, Event]] = []
        for file_index, rec in enumerate(files):
            stats.files += 1
            for line_no, line in enumerate(read_lines(rec.path)):
                stats.lines_read += 1
                try:
                    event = decode_event(line)
                except Exception:
                    stats.decode_errors += 1
                    log.warning("replay_decode_failed", path=str(rec.path), line=line_no)
                    continue
                if topic_for(event) not in MARKET_DATA_TOPICS:
                    stats.events_skipped += 1
                    continue
                keyed.append((event_ts_ns(event), file_index, line_no, event))
        keyed.sort(key=lambda item: item[:3])
        return [(ts, event) for ts, _, _, event in keyed]

    # ----------------------------------------------------------------- settling

    def _signature(self) -> tuple[int, ...]:
        subs = self._bus.subscriptions()
        return (
            sum(self._bus.stats.published.values()),
            sum(len(s) for s in subs),
            sum(s.stats.delivered for s in subs),
            self._clock.pending_sleepers,
        )

    async def _settle(self) -> None:
        """Yield to the loop until bus consumers and timers stop making progress."""
        stable = 0
        last: tuple[int, ...] | None = None
        for _ in range(self._max_settle):
            await asyncio.sleep(0)
            sig = self._signature()
            queues_empty = sig[1] == 0
            if sig == last and queues_empty:
                stable += 1
                if stable >= self._settle_rounds:
                    return
            else:
                stable = 0
            last = sig
        log.warning("replay_settle_limit", iterations=self._max_settle)

    async def _advance_to(self, ts_ns: int, stats: ReplayStats) -> None:
        """Move time to ``ts_ns``, firing timers at their own deadlines on the way."""
        wakeups = 0
        while wakeups < _MAX_TIMER_WAKEUPS_PER_GAP:
            nxt = self._clock.next_deadline_ns
            if nxt is None or nxt > ts_ns:
                break
            woken = self._clock.advance_to(nxt)
            wakeups += 1
            stats.timer_wakeups += woken
            await self._settle()
        woken = self._clock.advance_to(ts_ns)
        stats.timer_wakeups += woken
        await self._settle()

    # ---------------------------------------------------------------------- run

    async def run(self, start_ns: int | None = None, end_ns: int | None = None) -> ReplayStats:
        """Replay events with ``start_ns <= ts < end_ns`` (either bound may be omitted)."""
        stats = ReplayStats()
        self._stop.clear()
        started = self._wall_clock()
        files = list_recordings(self._data_dir, start_ns, end_ns)
        for _, group in groupby(files, key=lambda f: (f.day, f.hour)):
            if self._stop.is_set():
                break
            events = await asyncio.to_thread(self._load_group, list(group), stats)
            for ts, event in events:
                if (start_ns is not None and ts < start_ns) or (end_ns is not None and ts >= end_ns):
                    stats.events_skipped += 1
                    continue
                if self._stop.is_set():
                    break
                await self._pace(ts, stats, started)
                await self._advance_to(ts, stats)
                topic: Topic = topic_for(event)
                self._bus.publish(topic, event)
                stats.events_published += 1
                stats.by_topic[str(topic)] += 1
                stats.last_ts_ns = ts
                await self._settle()
        if not self._stop.is_set() and self._drain_ns > 0 and stats.last_ts_ns is not None:
            await self._advance_to(stats.last_ts_ns + self._drain_ns, stats)
        stats.stopped_early = self._stop.is_set()
        stats.wall_seconds = self._wall_clock() - started
        return stats

    async def _pace(self, ts_ns: int, stats: ReplayStats, started: float) -> None:
        if stats.first_ts_ns is None:
            stats.first_ts_ns = ts_ns
        if self.speed <= 0:
            return
        due = started + ((ts_ns - stats.first_ts_ns) / NS_PER_SECOND) / self.speed
        delay = due - self._wall_clock()
        if delay > 0:
            await self._wall_sleep(delay)
