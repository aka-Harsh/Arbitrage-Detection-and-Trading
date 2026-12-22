"""In-process event bus.

The platform runs as one asyncio process, so an in-memory bus gives the
lowest latency. Publishing never blocks: each subscriber owns a bounded queue,
and a slow subscriber loses its oldest events rather than stalling venues.
Market data subscribers can ask for *conflation*, which keeps only the latest
event per key (for example per order book), so a slow consumer always works
on the newest state instead of falling behind.

See docs/adr/0002-in-process-event-bus.md for the reasoning.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field
from typing import Any

import structlog

from arbiter.core.events import Topic

log = structlog.get_logger(__name__)

WILDCARD = "*"
ConflateKey = Callable[[Any], Hashable]
Handler = Callable[[Any], Awaitable[None] | None]


@dataclass
class SubscriptionStats:
    delivered: int = 0
    dropped: int = 0
    conflated: int = 0
    high_water: int = 0


class Subscription:
    """A consumer's view of one topic (or ``*`` for every topic)."""

    def __init__(
        self,
        topic: str,
        name: str,
        maxsize: int,
        conflate: ConflateKey | None,
    ) -> None:
        self.topic = topic
        self.name = name
        self.maxsize = maxsize
        self.conflate = conflate
        self.stats = SubscriptionStats()
        self._fifo: deque[Any] = deque()
        self._latest: OrderedDict[Hashable, Any] = OrderedDict()
        self._ready = asyncio.Event()
        self._closed = False

    def __len__(self) -> int:
        return len(self._latest) if self.conflate else len(self._fifo)

    def _put(self, event: Any) -> None:
        if self._closed:
            return
        if self.conflate is not None:
            key = self.conflate(event)
            if key in self._latest:
                self.stats.conflated += 1
            self._latest[key] = event
            if len(self._latest) > self.maxsize:
                self._latest.popitem(last=False)
                self.stats.dropped += 1
        else:
            if len(self._fifo) >= self.maxsize:
                self._fifo.popleft()
                self.stats.dropped += 1
            self._fifo.append(event)
        size = len(self)
        if size > self.stats.high_water:
            self.stats.high_water = size
        self._ready.set()

    def get_nowait(self) -> Any | None:
        if self.conflate is not None:
            if not self._latest:
                return None
            _, event = self._latest.popitem(last=False)
        else:
            if not self._fifo:
                return None
            event = self._fifo.popleft()
        self.stats.delivered += 1
        if not len(self):
            self._ready.clear()
        return event

    async def get(self) -> Any:
        """Wait for the next event. Raises ``asyncio.CancelledError`` on close."""
        while True:
            event = self.get_nowait()
            if event is not None:
                return event
            if self._closed:
                raise asyncio.CancelledError(f"subscription {self.name} closed")
            await self._ready.wait()

    def close(self) -> None:
        self._closed = True
        self._ready.set()


@dataclass
class BusStats:
    published: dict[str, int] = field(default_factory=dict)


class EventBus:
    """Topic-based publish/subscribe with per-subscriber bounded queues."""

    def __init__(self) -> None:
        self._subs: dict[str, list[Subscription]] = {}
        self.stats = BusStats()

    def subscribe(
        self,
        topic: Topic | str,
        name: str,
        *,
        maxsize: int = 100_000,
        conflate: ConflateKey | None = None,
    ) -> Subscription:
        key = str(topic)
        sub = Subscription(key, name, maxsize, conflate)
        self._subs.setdefault(key, []).append(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        subs = self._subs.get(sub.topic, [])
        if sub in subs:
            subs.remove(sub)
        sub.close()

    def publish(self, topic: Topic | str, event: Any) -> None:
        """Deliver to every subscriber of ``topic`` and of ``*``. Never blocks."""
        key = str(topic)
        self.stats.published[key] = self.stats.published.get(key, 0) + 1
        for sub in self._subs.get(key, ()):
            sub._put(event)
        if key != WILDCARD:
            for sub in self._subs.get(WILDCARD, ()):
                sub._put((key, event))

    def subscriptions(self) -> list[Subscription]:
        return [sub for subs in self._subs.values() for sub in subs]

    def close(self) -> None:
        for sub in self.subscriptions():
            sub.close()
        self._subs.clear()


async def consume(sub: Subscription, handler: Handler) -> None:
    """Run ``handler`` for every event on ``sub`` until cancelled.

    A failing handler is logged and does not stop the loop, so one bad event
    cannot take a component down.
    """
    while True:
        event = await sub.get()
        try:
            result = handler(event)
            if result is not None:
                await result
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("handler_failed", subscription=sub.name, topic=sub.topic)
