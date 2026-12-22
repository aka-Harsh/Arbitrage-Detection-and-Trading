"""Time sources.

Every component reads time and sleeps through a ``Clock`` so that recorded
sessions replay deterministically. Never call ``time.time()`` or
``asyncio.sleep()`` with a non-zero delay in business logic.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from typing import Protocol, runtime_checkable

NS_PER_SECOND = 1_000_000_000
NS_PER_MS = 1_000_000


@runtime_checkable
class Clock(Protocol):
    def now_ns(self) -> int:
        """Current time in Unix nanoseconds, UTC."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Suspend for ``seconds`` of this clock's time."""
        ...


class LiveClock:
    """Wall-clock time for live trading."""

    def now_ns(self) -> int:
        return time.time_ns()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))


class SimulatedClock:
    """A clock that only moves when ``advance_to`` is called.

    The replay engine advances it to each recorded event's timestamp. Sleepers
    whose deadline has passed are woken in deadline order, ties broken by the
    order they started sleeping, so replays are deterministic.
    """

    def __init__(self, start_ns: int = 0) -> None:
        self._now = start_ns
        self._seq = itertools.count()
        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []

    def now_ns(self) -> int:
        return self._now

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        deadline = self._now + int(seconds * NS_PER_SECOND)
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiters, (deadline, next(self._seq), future))
        await future

    def advance_to(self, ts_ns: int) -> int:
        """Move time forward and wake due sleepers. Returns how many were woken.

        Moving backwards is ignored, because recorded feeds can contain small
        timestamp inversions across venues.
        """
        if ts_ns > self._now:
            self._now = ts_ns
        woken = 0
        while self._waiters and self._waiters[0][0] <= self._now:
            _, _, future = heapq.heappop(self._waiters)
            if not future.done():
                future.set_result(None)
                woken += 1
        return woken

    @property
    def pending_sleepers(self) -> int:
        return sum(1 for _, _, f in self._waiters if not f.done())

    @property
    def next_deadline_ns(self) -> int | None:
        for deadline, _, future in sorted(self._waiters):
            if not future.done():
                return deadline
        return None


def ms_to_ns(ms: float) -> int:
    return int(ms * NS_PER_MS)


def ns_to_ms(ns: int) -> float:
    return ns / NS_PER_MS
