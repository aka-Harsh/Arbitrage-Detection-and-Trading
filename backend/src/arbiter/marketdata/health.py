"""Venue health: connection state, feed latency, message rate and a quality score."""

from __future__ import annotations

import asyncio
import statistics
from collections import Counter, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from arbiter.bus.bus import EventBus, Subscription, consume
from arbiter.config.schema import AppConfig
from arbiter.core.clock import NS_PER_MS, NS_PER_SECOND, Clock
from arbiter.core.enums import AssetClass, Severity, VenueState
from arbiter.core.events import Topic
from arbiter.core.models import (
    Alert,
    BookUpdate,
    FundingUpdate,
    InstrumentUpdate,
    TradeTick,
    VenueStatusUpdate,
)

DEFAULT_FRESHNESS_MS = 3_000
LATENCY_SAMPLES = 200
RATE_WINDOW_S = 10.0
QUALITY_WINDOW_S = 300.0

PENALTY_GAP = 0.02
PENALTY_RESYNC = 0.05
PENALTY_STALE = 0.15
PENALTY_DISCONNECT = 0.25

STATE_QUALITY_CAP: dict[VenueState, float] = {
    VenueState.HEALTHY: 1.0,
    VenueState.DEGRADED: 0.5,
}
"""Highest quality a venue can have in each state. Other states cap it at zero."""

_ACTIVE_STATES = frozenset({VenueState.HEALTHY, VenueState.DEGRADED})
_DOWN_STATES = frozenset({VenueState.DISCONNECTED, VenueState.FAILED})


MAX_LATENCY_SAMPLE_MS = 5_000.0


@dataclass
class _Venue:
    state: VenueState = VenueState.STARTING
    reason: str | None = None
    reconnects: int = 0
    was_down: bool = False
    instruments: int = 0
    asset_class: AssetClass | None = None
    latencies: deque[float] = field(default_factory=lambda: deque(maxlen=LATENCY_SAMPLES))
    messages: deque[int] = field(default_factory=deque)
    penalties: deque[tuple[int, float]] = field(default_factory=deque)
    last_recv: dict[str, int] = field(default_factory=dict)
    last_seq: dict[str, int] = field(default_factory=dict)
    last_update_ns: int | None = None


class HealthMonitor:
    """Tracks the health of every venue feed.

    State comes from ``VenueStatusUpdate`` events. Latency, message rate and
    quality are derived from the market data itself. ``check`` should run
    periodically (see :meth:`run`): it marks a venue ``stale`` when every one
    of its books has outgrown the venue's freshness threshold, and publishes a
    ``VenueStatusUpdate`` plus an ``Alert``. A stale venue returns to
    ``healthy`` as soon as a new book arrives.
    """

    def __init__(
        self,
        bus: EventBus,
        clock: Clock,
        venues: Iterable[str] = (),
        freshness_ms: Mapping[str, int] | None = None,
        display_names: Mapping[str, str] | None = None,
        disabled: Iterable[str] = (),
        default_freshness_ms: int = DEFAULT_FRESHNESS_MS,
    ) -> None:
        self._bus = bus
        self._clock = clock
        self._freshness_ms = dict(freshness_ms or {})
        self._default_freshness_ms = default_freshness_ms
        self._display_names = dict(display_names or {})
        self._venues: dict[str, _Venue] = {}
        for name in venues:
            self._venue(name)
        for name in disabled:
            self._venue(name).state = VenueState.DISABLED
        self._subs: list[Subscription] = []
        self._tasks: list[asyncio.Task[None]] = []

    @classmethod
    def from_config(cls, config: AppConfig, bus: EventBus, clock: Clock) -> HealthMonitor:
        """Build a monitor for every configured venue; disabled ones start as ``disabled``."""
        return cls(
            bus,
            clock,
            venues=config.enabled_venues(),
            freshness_ms={name: cfg.freshness_ms for name, cfg in config.venues.items()},
            disabled=[name for name, cfg in config.venues.items() if not cfg.enabled],
        )

    def _venue(self, name: str) -> _Venue:
        venue = self._venues.get(name)
        if venue is None:
            venue = self._venues[name] = _Venue()
        return venue

    def freshness_ms(self, venue: str) -> int:
        """Freshness threshold in milliseconds for ``venue``."""
        return self._freshness_ms.get(venue, self._default_freshness_ms)

    # -- wiring ----------------------------------------------------------
    def start(self, check_interval_s: float | None = 1.0) -> None:
        """Subscribe to the bus and, when ``check_interval_s`` is set, start the periodic check."""
        if self._tasks:
            return
        specs: list[tuple[Topic, Any]] = [
            (Topic.BOOK, self.on_book),
            (Topic.TRADE, self.on_trade),
            (Topic.FUNDING, self.on_funding),
            (Topic.VENUE_STATUS, self.on_venue_status),
            (Topic.INSTRUMENTS, self.on_instruments),
        ]
        for topic, handler in specs:
            sub = self._bus.subscribe(topic, f"health.{topic.value}")
            self._subs.append(sub)
            self._tasks.append(asyncio.create_task(consume(sub, handler), name=f"health.{topic.value}"))
        if check_interval_s is not None:
            self._tasks.append(asyncio.create_task(self.run(check_interval_s), name="health.check"))

    async def stop(self) -> None:
        """Cancel the background tasks and unsubscribe."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for sub in self._subs:
            self._bus.unsubscribe(sub)
        self._tasks, self._subs = [], []

    async def run(self, interval_s: float = 1.0) -> None:
        """Call :meth:`check` every ``interval_s`` seconds of clock time until cancelled."""
        while True:
            await self._clock.sleep(interval_s)
            self.check(self._clock.now_ns())

    # -- event handlers ----------------------------------------------------
    def _touch(self, venue: _Venue, now_ns: int) -> None:
        venue.messages.append(now_ns)
        venue.last_update_ns = max(now_ns, venue.last_update_ns or 0)

    def on_book(self, book: BookUpdate) -> None:
        """Record latency, rate, sequence gaps and recovery from ``stale``."""
        venue = self._venue(book.venue)
        self._touch(venue, book.recv_ts_ns)
        venue.last_recv[book.symbol] = book.recv_ts_ns
        if book.exchange_ts_ns is not None:
            # Some venues stamp books with the time a level last changed (Kraken,
            # KuCoin) or a reference date (ECB rates), not the send time. Such
            # values are not feed latency, so samples outside 0-5 s are ignored.
            latency_ms = (book.recv_ts_ns - book.exchange_ts_ns) / NS_PER_MS
            if 0 <= latency_ms <= MAX_LATENCY_SAMPLE_MS:
                venue.latencies.append(latency_ms)
        if book.seq is not None:
            # Venue sequence numbers are rarely contiguous and the bus conflates
            # book updates, so a jump is normal. Connectors own gap detection and
            # report it as a DEGRADED state. Only a sequence going backwards
            # (a resync from a fresh snapshot) is counted here.
            last = venue.last_seq.get(book.symbol)
            if last is not None and book.seq < last:
                venue.penalties.append((book.recv_ts_ns, PENALTY_GAP))
            venue.last_seq[book.symbol] = book.seq
        if venue.state is VenueState.STALE:
            self._set_state(book.venue, VenueState.HEALTHY, book.recv_ts_ns, "data resumed", publish=True)

    def on_trade(self, trade: TradeTick) -> None:
        """Count a trade message towards the venue's message rate."""
        self._touch(self._venue(trade.venue), trade.recv_ts_ns)

    def on_funding(self, funding: FundingUpdate) -> None:
        """Count a funding message towards the venue's message rate."""
        self._touch(self._venue(funding.venue), funding.recv_ts_ns)

    def on_instruments(self, update: InstrumentUpdate) -> None:
        """Remember how many instruments the venue lists and its main asset class."""
        venue = self._venue(update.venue)
        venue.instruments = len(update.instruments)
        classes = Counter(i.asset_class for i in update.instruments)
        venue.asset_class = classes.most_common(1)[0][0] if classes else venue.asset_class

    def on_venue_status(self, update: VenueStatusUpdate) -> None:
        """Apply a state report from a connector (or our own echo, which changes nothing)."""
        self._set_state(update.venue, update.state, update.ts_ns, update.reason, publish=False)

    def _set_state(self, name: str, state: VenueState, ts_ns: int, reason: str | None, publish: bool) -> None:
        venue = self._venue(name)
        previous = venue.state
        venue.reason = reason
        if state is previous:
            return
        venue.state = state
        if state in _DOWN_STATES:
            venue.was_down = True
            venue.penalties.append((ts_ns, PENALTY_DISCONNECT))
        elif venue.was_down:
            venue.was_down = False
            venue.reconnects += 1
        if state is VenueState.SYNCING and previous in _ACTIVE_STATES:
            venue.penalties.append((ts_ns, PENALTY_RESYNC))
        if state is VenueState.STALE:
            venue.penalties.append((ts_ns, PENALTY_STALE))
        if publish:
            self._bus.publish(
                Topic.VENUE_STATUS, VenueStatusUpdate(venue=name, state=state, ts_ns=ts_ns, reason=reason)
            )

    # -- periodic check -----------------------------------------------------
    def check(self, now_ns: int) -> list[str]:
        """Mark venues whose books all went stale. Returns the venues newly marked ``stale``."""
        newly_stale: list[str] = []
        for name, venue in self._venues.items():
            if venue.state not in _ACTIVE_STATES or not venue.last_recv:
                continue
            limit_ns = self.freshness_ms(name) * NS_PER_MS
            newest = max(venue.last_recv.values())
            if now_ns - newest <= limit_ns:
                continue
            age_ms = (now_ns - newest) / NS_PER_MS
            reason = f"no fresh book for {age_ms:.0f} ms (limit {self.freshness_ms(name)} ms)"
            self._set_state(name, VenueState.STALE, now_ns, reason, publish=True)
            self._bus.publish(
                Topic.ALERT,
                Alert(
                    severity=Severity.WARNING,
                    code="venue_stale",
                    message=f"{name} feed is stale: {reason}",
                    ts_ns=now_ns,
                    venue=name,
                    context={"age_ms": f"{age_ms:.0f}", "freshness_ms": str(self.freshness_ms(name))},
                ),
            )
            newly_stale.append(name)
        return newly_stale

    # -- VenueHealth ----------------------------------------------------------
    def state(self, venue: str) -> VenueState:
        """Current state; ``starting`` for a venue nothing has been heard from."""
        known = self._venues.get(venue)
        return known.state if known is not None else VenueState.STARTING

    def latency_ms(self, venue: str) -> float | None:
        """Median of the most recent exchange-to-receive latencies, or None without samples."""
        known = self._venues.get(venue)
        if known is None or not known.latencies:
            return None
        return float(statistics.median(known.latencies))

    def msg_rate(self, venue: str) -> float:
        """Messages per second over the last ten seconds."""
        known = self._venues.get(venue)
        if known is None:
            return 0.0
        cutoff = self._clock.now_ns() - int(RATE_WINDOW_S * NS_PER_SECOND)
        while known.messages and known.messages[0] <= cutoff:
            known.messages.popleft()
        return len(known.messages) / RATE_WINDOW_S

    def quality(self, venue: str) -> float:
        """Score in [0, 1]: recent gaps, resyncs, staleness and disconnects reduce it, state caps it."""
        known = self._venues.get(venue)
        if known is None:
            return 0.0
        cutoff = self._clock.now_ns() - int(QUALITY_WINDOW_S * NS_PER_SECOND)
        while known.penalties and known.penalties[0][0] <= cutoff:
            known.penalties.popleft()
        score = max(0.0, 1.0 - sum(p for _, p in known.penalties))
        return min(score, STATE_QUALITY_CAP.get(known.state, 0.0))

    # -- dashboard ------------------------------------------------------------
    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Per-venue dictionaries shaped like the items of ``GET /api/venues``."""
        now_ns = self._clock.now_ns()
        return {name: self._snapshot_one(name, venue, now_ns) for name, venue in self._venues.items()}

    def _snapshot_one(self, name: str, venue: _Venue, now_ns: int) -> dict[str, Any]:
        limit_ns = self.freshness_ms(name) * NS_PER_MS
        latency = self.latency_ms(name)
        fresh = (
            0
            if venue.state in _DOWN_STATES | {VenueState.STALE}
            else sum(1 for ts in venue.last_recv.values() if now_ns - ts <= limit_ns)
        )
        return {
            "venue": name,
            "display_name": self._display_names.get(name, name.replace("_", " ").title()),
            "asset_class": venue.asset_class.value if venue.asset_class else None,
            "state": venue.state.value,
            "reason": venue.reason,
            "latency_ms": None if latency is None else round(latency, 1),
            "quality": round(self.quality(name), 3),
            "msg_rate": round(self.msg_rate(name), 2),
            "instruments": venue.instruments,
            "subscribed": len(venue.last_recv),
            "books_fresh": fresh,
            "last_update_ms": None if venue.last_update_ns is None else venue.last_update_ns // NS_PER_MS,
            "reconnects": venue.reconnects,
        }
