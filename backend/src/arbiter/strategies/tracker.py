"""Opportunity lifecycle tracking.

Strategies return raw candidates. The tracker turns them into a clean
lifecycle: one record per opportunity ``key``, stable ids, cooldowns after a
terminal outcome, anomaly filtering, expiry, and an ``Opportunity`` event on
the bus for every state change.

Runtime wiring::

    cands = strategy.on_book(update)
    tracker.submit(cands, kind=strategy.kind, trigger=(update.venue, update.symbol))
    # about once a second
    tracker.on_timer(clock.now_ns())
    # from the risk and execution engines
    tracker.set_status(opp_id, OpportunityStatus.APPROVED)
    tracker.on_execution(report)
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol

import msgspec
import structlog

from arbiter.config.schema import StrategyConfig
from arbiter.core.clock import NS_PER_MS, NS_PER_SECOND, Clock
from arbiter.core.enums import ExecutionStatus, OpportunityStatus, StrategyKind
from arbiter.core.events import Topic
from arbiter.core.ids import IdGenerator
from arbiter.core.models import ExecutionReport, Opportunity

log = structlog.get_logger(__name__)

_OPEN_STATES = frozenset({OpportunityStatus.DETECTED, OpportunityStatus.APPROVED, OpportunityStatus.EXECUTING})
_COOLDOWN_STATES = frozenset({OpportunityStatus.EXECUTED, OpportunityStatus.MISSED, OpportunityStatus.REJECTED})


class Publisher(Protocol):
    """Anything that can publish an event on a topic, such as ``EventBus``."""

    def publish(self, topic: Topic | str, event: Any) -> None: ...


@dataclass
class _Record:
    opp: Opportunity
    best: Opportunity
    first_ns: int
    last_publish_ns: int
    updates: int = 1
    peak_net: Decimal = Decimal(0)
    peak_bps: Decimal = Decimal(0)


@dataclass
class TrackerStats:
    """Counters for the dashboard and tests."""

    detected: int = 0
    updated: int = 0
    expired: int = 0
    anomalies: int = 0
    cooldown_drops: int = 0
    below_threshold: int = 0
    in_flight_drops: int = 0
    by_status: dict[str, int] = field(default_factory=dict)


class OpportunityTracker:
    """Deduplicating lifecycle tracker. All time comes from the injected clock."""

    def __init__(
        self,
        bus: Publisher,
        clock: Clock,
        ids: IdGenerator,
        configs: Mapping[str, StrategyConfig],
        *,
        ttl_s: float = 5.0,
        min_publish_interval_s: float = 0.25,
        history_size: int = 1000,
    ) -> None:
        """Create a tracker.

        ``configs`` maps a strategy name (``StrategyKind`` value) to its config,
        as in ``AppConfig.strategies``. ``ttl_s`` is how long an opportunity
        stays open without being re-confirmed or carrying its own
        ``expires_ns``. In-place updates are published at most once per
        ``min_publish_interval_s``; status changes always publish.
        """
        self._bus = bus
        self._clock = clock
        self._ids = ids
        self._configs = configs
        self._ttl_ns = int(ttl_s * NS_PER_SECOND)
        self._min_pub_ns = int(min_publish_interval_s * NS_PER_SECOND)
        self._open: dict[str, _Record] = {}
        self._by_id: dict[str, str] = {}
        self._cooldown: dict[str, int] = {}
        self._anomaly_seen: dict[str, int] = {}
        self._history: deque[Opportunity] = deque(maxlen=history_size)
        self.stats = TrackerStats()

    # -- queries ------------------------------------------------------------

    def open_opportunities(self) -> list[Opportunity]:
        """Opportunities that are detected, approved or executing."""
        return [r.opp for r in self._open.values()]

    def get(self, opp_id: str) -> Opportunity | None:
        """The current record of an open opportunity by id."""
        key = self._by_id.get(opp_id)
        rec = self._open.get(key) if key is not None else None
        return rec.opp if rec else None

    def best_seen(self, key: str) -> Opportunity | None:
        """The highest-net-profit version seen of an open opportunity."""
        rec = self._open.get(key)
        return rec.best if rec else None

    def history(self) -> list[Opportunity]:
        """Closed opportunities and rejected anomalies, oldest first (bounded)."""
        return list(self._history)

    def in_cooldown(self, key: str) -> bool:
        """True while ``key`` is cooling down after an execution, failure or rejection."""
        return self._cooldown.get(key, 0) > self._clock.now_ns()

    # -- strategy input -----------------------------------------------------

    def submit(
        self,
        candidates: Iterable[Opportunity],
        *,
        kind: StrategyKind,
        trigger: tuple[str, str] | None = None,
    ) -> list[Opportunity]:
        """Process one strategy evaluation. Returns the opportunities now tracked.

        ``trigger`` is the ``(venue, symbol)`` whose update caused the
        evaluation. Open opportunities of ``kind`` that use that instrument but
        were not re-detected no longer qualify and are expired.
        """
        now = self._clock.now_ns()
        confirmed: set[str] = set()
        tracked: list[Opportunity] = []
        for cand in candidates:
            if cand.strategy is not kind:
                continue
            opp = self._ingest(cand, now, confirmed)
            if opp is not None:
                tracked.append(opp)
        if trigger is not None:
            for key, rec in list(self._open.items()):
                if key in confirmed or rec.opp.strategy is not kind or rec.opp.status is not OpportunityStatus.DETECTED:
                    continue
                if any((leg.venue, leg.symbol) == trigger for leg in rec.opp.legs):
                    self._close(key, OpportunityStatus.EXPIRED, "no_longer_qualifies", now)
        return tracked

    def _config(self, kind: StrategyKind) -> StrategyConfig:
        return self._configs.get(kind.value) or StrategyConfig()

    def _ingest(self, cand: Opportunity, now: int, confirmed: set[str]) -> Opportunity | None:
        cfg = self._config(cand.strategy)
        key = cand.key
        if cand.net_profit_bps > cfg.max_anomaly_bps:
            self._reject_anomaly(cand, cfg, now)
            return None
        if cand.net_profit <= 0 or cand.net_profit < cfg.min_net_profit or cand.net_profit_bps < cfg.min_net_bps:
            self.stats.below_threshold += 1
            return None
        if self._cooldown.get(key, 0) > now:
            self.stats.cooldown_drops += 1
            confirmed.add(key)
            return None
        rec = self._open.get(key)
        if rec is None:
            return self._create(cand, now, confirmed)
        confirmed.add(key)
        if rec.opp.status is not OpportunityStatus.DETECTED:
            self.stats.in_flight_drops += 1
            return rec.opp
        return self._update(rec, cand, now)

    def _expiry(self, cand: Opportunity, now: int) -> int:
        return cand.expires_ns if cand.expires_ns is not None else now + self._ttl_ns

    def _create(self, cand: Opportunity, now: int, confirmed: set[str]) -> Opportunity:
        opp_id = self._ids.new("opp", now)
        meta = dict(cand.meta)
        meta.update(
            first_detected_ns=str(now),
            peak_net_profit=str(cand.net_profit),
            peak_net_bps=str(cand.net_profit_bps),
            duration_ms="0",
            updates="1",
        )
        opp = msgspec.structs.replace(
            cand,
            id=opp_id,
            status=OpportunityStatus.DETECTED,
            detected_ns=now,
            updated_ns=now,
            expires_ns=self._expiry(cand, now),
            reason=None,
            meta=meta,
        )
        self._open[cand.key] = _Record(
            opp=opp,
            best=opp,
            first_ns=now,
            last_publish_ns=now,
            peak_net=cand.net_profit,
            peak_bps=cand.net_profit_bps,
        )
        self._by_id[opp_id] = cand.key
        confirmed.add(cand.key)
        self.stats.detected += 1
        self._count(OpportunityStatus.DETECTED)
        self._bus.publish(Topic.OPPORTUNITY, opp)
        return opp

    def _update(self, rec: _Record, cand: Opportunity, now: int) -> Opportunity:
        rec.updates += 1
        rec.peak_net = max(rec.peak_net, cand.net_profit)
        rec.peak_bps = max(rec.peak_bps, cand.net_profit_bps)
        meta = dict(cand.meta)
        meta.update(
            first_detected_ns=str(rec.first_ns),
            peak_net_profit=str(rec.peak_net),
            peak_net_bps=str(rec.peak_bps),
            duration_ms=str((now - rec.first_ns) // NS_PER_MS),
            updates=str(rec.updates),
        )
        opp = msgspec.structs.replace(
            cand,
            id=rec.opp.id,
            status=OpportunityStatus.DETECTED,
            detected_ns=rec.first_ns,
            updated_ns=now,
            expires_ns=self._expiry(cand, now),
            reason=None,
            meta=meta,
        )
        rec.opp = opp
        if cand.net_profit >= rec.best.net_profit:
            rec.best = opp
        self.stats.updated += 1
        if now - rec.last_publish_ns >= self._min_pub_ns:
            rec.last_publish_ns = now
            self._bus.publish(Topic.OPPORTUNITY, opp)
        return opp

    def _reject_anomaly(self, cand: Opportunity, cfg: StrategyConfig, now: int) -> None:
        """Publish a rejected opportunity for an implausible edge, at most once per cooldown."""
        self.stats.anomalies += 1
        existing = self._open.get(cand.key)
        if existing is not None and existing.opp.status is OpportunityStatus.DETECTED:
            self._close(cand.key, OpportunityStatus.EXPIRED, "anomaly_detected", now)
        last = self._anomaly_seen.get(cand.key)
        if last is not None and now - last < int(cfg.cooldown_s * NS_PER_SECOND):
            return
        self._anomaly_seen[cand.key] = now
        reason = f"anomaly: net {cand.net_profit_bps:.1f} bps exceeds {cfg.max_anomaly_bps} bps, probable data error"
        rejected = msgspec.structs.replace(
            cand,
            id=self._ids.new("opp", now),
            status=OpportunityStatus.REJECTED,
            detected_ns=now,
            updated_ns=now,
            reason=reason,
        )
        log.warning("opportunity_anomaly", key=cand.key, net_bps=str(cand.net_profit_bps))
        self._count(OpportunityStatus.REJECTED)
        self._history.append(rejected)
        self._bus.publish(Topic.OPPORTUNITY, rejected)

    # -- engine feedback ----------------------------------------------------

    def set_status(self, opp_id: str, status: OpportunityStatus, reason: str | None = None) -> Opportunity | None:
        """Move an open opportunity to ``status`` and publish it.

        ``APPROVED`` and ``EXECUTING`` keep it open. ``REJECTED``, ``EXECUTED``,
        ``MISSED`` and ``EXPIRED`` close it; the first three also start the
        key's cooldown. Unknown or already closed ids return ``None``.
        """
        key = self._by_id.get(opp_id)
        if key is None or key not in self._open:
            return None
        now = self._clock.now_ns()
        if status in _OPEN_STATES:
            rec = self._open[key]
            rec.opp = msgspec.structs.replace(rec.opp, status=status, reason=reason, updated_ns=now)
            self._count(status)
            self._bus.publish(Topic.OPPORTUNITY, rec.opp)
            return rec.opp
        return self._close(key, status, reason, now)

    def on_execution(self, report: ExecutionReport) -> Opportunity | None:
        """Close the opportunity from an execution report and start its cooldown."""
        if report.status is ExecutionStatus.COMPLETED:
            return self.set_status(report.opportunity_id, OpportunityStatus.EXECUTED)
        if report.status is ExecutionStatus.FAILED:
            return self.set_status(report.opportunity_id, OpportunityStatus.MISSED, "execution_failed")
        reason = f"execution_{report.status.value}"
        return self.set_status(report.opportunity_id, OpportunityStatus.EXECUTED, reason)

    def on_timer(self, now_ns: int) -> list[Opportunity]:
        """Expire open opportunities past their expiry and prune old cooldowns."""
        closed: list[Opportunity] = []
        for key, rec in list(self._open.items()):
            if rec.opp.status is OpportunityStatus.EXECUTING:
                continue
            if rec.opp.expires_ns is not None and rec.opp.expires_ns <= now_ns:
                closed.append(self._close(key, OpportunityStatus.EXPIRED, "ttl_expired", now_ns))
        self._cooldown = {k: v for k, v in self._cooldown.items() if v > now_ns}
        horizon = now_ns - 60 * NS_PER_SECOND
        self._anomaly_seen = {k: v for k, v in self._anomaly_seen.items() if v > horizon}
        return closed

    # -- internals ----------------------------------------------------------

    def _count(self, status: OpportunityStatus) -> None:
        self.stats.by_status[status.value] = self.stats.by_status.get(status.value, 0) + 1

    def _close(self, key: str, status: OpportunityStatus, reason: str | None, now: int) -> Opportunity:
        rec = self._open.pop(key)
        self._by_id.pop(rec.opp.id, None)
        meta = dict(rec.opp.meta)
        meta.update(
            duration_ms=str((now - rec.first_ns) // NS_PER_MS),
            peak_net_profit=str(rec.peak_net),
            peak_net_bps=str(rec.peak_bps),
            end_reason=reason or status.value,
        )
        closed = msgspec.structs.replace(rec.opp, status=status, reason=reason, updated_ns=now, meta=meta)
        if status is OpportunityStatus.EXPIRED:
            self.stats.expired += 1
        if status in _COOLDOWN_STATES:
            self._cooldown[key] = now + int(self._config(closed.strategy).cooldown_s * NS_PER_SECOND)
        self._count(status)
        self._history.append(closed)
        self._bus.publish(Topic.OPPORTUNITY, closed)
        return closed
