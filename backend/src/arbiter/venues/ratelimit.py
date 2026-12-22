"""Client-side rate limiting so the platform never trips a venue's limits."""

from __future__ import annotations

import asyncio
import time


class TokenBucket:
    """Classic token bucket. ``rate`` tokens refill per second up to ``capacity``.

    ``acquire(weight)`` waits until enough tokens are available. ``penalise``
    empties the bucket for a while after the venue reports a 429, honouring
    its Retry-After value.
    """

    def __init__(self, rate: float, capacity: float | None = None) -> None:
        if rate <= 0:
            raise ValueError("rate must be positive")
        self.rate = rate
        self.capacity = capacity if capacity is not None else rate
        self._tokens = self.capacity
        self._updated = time.monotonic()
        self._blocked_until = 0.0
        self._lock = asyncio.Lock()

    def _refill(self, now: float) -> None:
        elapsed = now - self._updated
        self._updated = now
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)

    async def acquire(self, weight: float = 1.0) -> None:
        if weight > self.capacity:
            raise ValueError(f"weight {weight} exceeds bucket capacity {self.capacity}")
        async with self._lock:
            while True:
                now = time.monotonic()
                if now < self._blocked_until:
                    await asyncio.sleep(self._blocked_until - now)
                    continue
                self._refill(now)
                if self._tokens >= weight:
                    self._tokens -= weight
                    return
                await asyncio.sleep((weight - self._tokens) / self.rate)

    def penalise(self, seconds: float) -> None:
        self._blocked_until = max(self._blocked_until, time.monotonic() + seconds)
        self._tokens = 0.0

    @property
    def available(self) -> float:
        self._refill(time.monotonic())
        return self._tokens
