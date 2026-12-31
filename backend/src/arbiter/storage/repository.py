"""Persistence of opportunities, executions, fills, alerts and equity, plus the queries the API needs.

``PersistenceService`` subscribes to the bus and writes events in batches.
``Repository`` is the only thing that talks SQL.
"""

from __future__ import annotations

import asyncio
import inspect
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import msgspec
import structlog
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from arbiter.bus.bus import WILDCARD, EventBus, Subscription
from arbiter.core.clock import Clock
from arbiter.core.events import decode_event, encode_event, event_ts_ns
from arbiter.core.models import Alert, Event, ExecutionReport, Fill, Opportunity, RiskDecision
from arbiter.core.numeric import ZERO
from arbiter.storage.db import (
    AlertRow,
    Database,
    EquitySnapshotRow,
    ExecutionRow,
    FillRow,
    OpportunityRow,
    RiskRow,
)

log = structlog.get_logger(__name__)

_CHUNK = 500
_risk_encoder = msgspec.json.Encoder(decimal_format="string")
_risk_decoder = msgspec.json.Decoder(RiskDecision)


@dataclass(frozen=True)
class EquityPoint:
    """Total equity at one moment, in the report currency."""

    ts_ns: int
    equity: Decimal
    realized: Decimal
    ccy: str


@dataclass(frozen=True)
class CostTotals:
    """Costs attributed from stored opportunities and executions, in each record's own currency."""

    fees: Decimal
    latency_penalty: Decimal
    failed_legs: Decimal


def _venue_tag(venues: Iterable[str]) -> str:
    return "|" + "|".join(venues) + "|"


def _chunks(items: Sequence[Any]) -> Iterable[Sequence[Any]]:
    for i in range(0, len(items), _CHUNK):
        yield items[i : i + _CHUNK]


def _decode_opportunity(payload: str) -> Opportunity:
    event = decode_event(payload)
    assert isinstance(event, Opportunity)
    return event


def _decode_execution(payload: str) -> ExecutionReport:
    event = decode_event(payload)
    assert isinstance(event, ExecutionReport)
    return event


def _decode_fill(payload: str) -> Fill:
    event = decode_event(payload)
    assert isinstance(event, Fill)
    return event


def _decode_alert(payload: str) -> Alert:
    event = decode_event(payload)
    assert isinstance(event, Alert)
    return event


class Repository:
    """Writes and reads platform records. Safe to use from several tasks at once."""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------ writes

    async def save_events(self, events: Sequence[Event]) -> None:
        """Persist a mixed batch of events in one transaction.

        Opportunities and execution reports keep only their latest state per id
        (an older update never overwrites a newer one). Fills are inserted once,
        so replaying the same events twice never duplicates a trade. Market data
        events are ignored.
        """
        opps: dict[str, Opportunity] = {}
        execs: dict[str, ExecutionReport] = {}
        fills: dict[str, Fill] = {}
        alerts: list[Alert] = []
        for ev in events:
            if isinstance(ev, Opportunity):
                prev = opps.get(ev.id)
                if prev is None or event_ts_ns(ev) >= event_ts_ns(prev):
                    opps[ev.id] = ev
            elif isinstance(ev, ExecutionReport):
                prev_x = execs.get(ev.opportunity_id)
                if prev_x is None or ev.finished_ns >= prev_x.finished_ns:
                    execs[ev.opportunity_id] = ev
                for fill in ev.fills:
                    fills.setdefault(fill.id, fill)
            elif isinstance(ev, Fill):
                fills[ev.id] = ev
            elif isinstance(ev, Alert):
                alerts.append(ev)
        if not (opps or execs or fills or alerts):
            return
        async with self._db.sessions() as session, session.begin():
            await self._upsert_opportunities(session, opps)
            await self._upsert_executions(session, execs)
            await self._insert_fills(session, fills)
            session.add_all(self._alert_row(a) for a in alerts)

    async def upsert_opportunity(self, opp: Opportunity) -> None:
        """Insert an opportunity or replace its stored state if ``opp`` is not older."""
        await self.save_events([opp])

    async def save_execution(self, report: ExecutionReport) -> None:
        """Store an execution report and its fills."""
        await self.save_events([report])

    async def save_fill(self, fill: Fill) -> None:
        """Store a fill unless one with the same id exists."""
        await self.save_events([fill])

    async def save_alert(self, alert: Alert) -> None:
        """Store an alert."""
        await self.save_events([alert])

    async def save_risk(self, opportunity_id: str, decision: RiskDecision) -> None:
        """Store (or replace) the risk decision for an opportunity."""
        payload = _risk_encoder.encode(decision).decode()
        async with self._db.sessions() as session, session.begin():
            row = await session.get(RiskRow, opportunity_id)
            if row is None:
                session.add(RiskRow(opportunity_id=opportunity_id, payload=payload))
            else:
                row.payload = payload

    async def add_equity_point(self, point: EquityPoint) -> None:
        """Append an equity snapshot."""
        async with self._db.sessions() as session, session.begin():
            session.add(
                EquitySnapshotRow(ts_ns=point.ts_ns, ccy=point.ccy, equity=point.equity, realized=point.realized)
            )

    @staticmethod
    def _opportunity_values(opp: Opportunity) -> dict[str, Any]:
        return {
            "key": opp.key,
            "strategy": str(opp.strategy),
            "status": str(opp.status),
            "venues": _venue_tag(opp.venues),
            "ccy": opp.ccy,
            "notional": opp.notional,
            "net_profit": opp.net_profit,
            "fees": opp.costs.fees,
            "latency_penalty": opp.costs.latency_penalty,
            "detected_ns": opp.detected_ns,
            "updated_ns": event_ts_ns(opp),
            "payload": encode_event(opp).decode(),
        }

    async def _upsert_opportunities(self, session: AsyncSession, opps: dict[str, Opportunity]) -> None:
        if not opps:
            return
        existing: dict[str, OpportunityRow] = {}
        for chunk in _chunks(list(opps)):
            rows = await session.scalars(select(OpportunityRow).where(OpportunityRow.id.in_(chunk)))
            existing.update({row.id: row for row in rows})
        for opp_id, opp in opps.items():
            values = self._opportunity_values(opp)
            row = existing.get(opp_id)
            if row is None:
                session.add(OpportunityRow(id=opp_id, **values))
            elif values["updated_ns"] >= row.updated_ns:
                for name, value in values.items():
                    setattr(row, name, value)

    async def _upsert_executions(self, session: AsyncSession, execs: dict[str, ExecutionReport]) -> None:
        if not execs:
            return
        existing: dict[str, ExecutionRow] = {}
        for chunk in _chunks(list(execs)):
            rows = await session.scalars(select(ExecutionRow).where(ExecutionRow.opportunity_id.in_(chunk)))
            existing.update({row.opportunity_id: row for row in rows})
        for opp_id, rep in execs.items():
            values: dict[str, Any] = {
                "strategy": str(rep.strategy),
                "status": str(rep.status),
                "ccy": rep.ccy,
                "expected_net": rep.expected_net,
                "realized_net": rep.realized_net,
                "started_ns": rep.started_ns,
                "finished_ns": rep.finished_ns,
                "payload": encode_event(rep).decode(),
            }
            row = existing.get(opp_id)
            if row is None:
                session.add(ExecutionRow(opportunity_id=opp_id, **values))
            elif rep.finished_ns >= row.finished_ns:
                for name, value in values.items():
                    setattr(row, name, value)

    async def _insert_fills(self, session: AsyncSession, fills: dict[str, Fill]) -> None:
        if not fills:
            return
        known: set[str] = set()
        for chunk in _chunks(list(fills)):
            known.update(await session.scalars(select(FillRow.id).where(FillRow.id.in_(chunk))))
        for fill_id, fill in fills.items():
            if fill_id in known:
                continue
            session.add(
                FillRow(
                    id=fill_id,
                    opportunity_id=fill.opportunity_id,
                    venue=fill.venue,
                    notional=fill.price * fill.qty,
                    ts_ns=fill.ts_ns,
                    payload=encode_event(fill).decode(),
                )
            )

    @staticmethod
    def _alert_row(alert: Alert) -> AlertRow:
        return AlertRow(
            severity=str(alert.severity),
            code=alert.code,
            venue=alert.venue,
            ts_ns=alert.ts_ns,
            payload=encode_event(alert).decode(),
        )

    # ------------------------------------------------------------------- reads

    async def list_opportunities(
        self,
        *,
        status: str | None = None,
        strategy: str | None = None,
        venue: str | None = None,
        since_ns: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Opportunity]:
        """Most recently detected opportunities first, with optional filters."""
        stmt = select(OpportunityRow.payload).order_by(OpportunityRow.detected_ns.desc(), OpportunityRow.id.desc())
        if status:
            stmt = stmt.where(OpportunityRow.status == status)
        if strategy:
            stmt = stmt.where(OpportunityRow.strategy == strategy)
        if venue:
            stmt = stmt.where(OpportunityRow.venues.contains(f"|{venue}|", autoescape=True))
        if since_ns is not None:
            stmt = stmt.where(OpportunityRow.detected_ns >= since_ns)
        async with self._db.sessions() as session:
            payloads = (await session.scalars(stmt.limit(limit).offset(offset))).all()
        return [_decode_opportunity(p) for p in payloads]

    async def get_opportunity(self, opportunity_id: str) -> Opportunity | None:
        """One opportunity by id, or ``None``."""
        async with self._db.sessions() as session:
            row = await session.get(OpportunityRow, opportunity_id)
        return None if row is None else _decode_opportunity(row.payload)

    async def get_risk(self, opportunity_id: str) -> RiskDecision | None:
        """The stored risk decision for an opportunity, or ``None``."""
        async with self._db.sessions() as session:
            row = await session.get(RiskRow, opportunity_id)
        return None if row is None else _risk_decoder.decode(row.payload)

    async def list_executions(self, *, limit: int = 100, offset: int = 0) -> list[ExecutionReport]:
        """Execution reports, most recently finished first."""
        stmt = (
            select(ExecutionRow.payload)
            .order_by(ExecutionRow.finished_ns.desc(), ExecutionRow.opportunity_id.desc())
            .limit(limit)
            .offset(offset)
        )
        async with self._db.sessions() as session:
            payloads = (await session.scalars(stmt)).all()
        return [_decode_execution(p) for p in payloads]

    async def get_execution(self, opportunity_id: str) -> ExecutionReport | None:
        """The execution report for an opportunity, or ``None``."""
        async with self._db.sessions() as session:
            row = await session.get(ExecutionRow, opportunity_id)
        return None if row is None else _decode_execution(row.payload)

    async def list_fills(self, *, opportunity_id: str | None = None, limit: int = 100) -> list[Fill]:
        """Fills, most recent first, optionally for one opportunity."""
        stmt = select(FillRow.payload).order_by(FillRow.ts_ns.desc(), FillRow.id.desc()).limit(limit)
        if opportunity_id:
            stmt = stmt.where(FillRow.opportunity_id == opportunity_id)
        async with self._db.sessions() as session:
            payloads = (await session.scalars(stmt)).all()
        return [_decode_fill(p) for p in payloads]

    async def list_alerts(self, *, limit: int = 100, severity: str | None = None) -> list[Alert]:
        """Alerts, most recent first."""
        stmt = select(AlertRow.payload).order_by(AlertRow.ts_ns.desc(), AlertRow.row_id.desc()).limit(limit)
        if severity:
            stmt = stmt.where(AlertRow.severity == severity)
        async with self._db.sessions() as session:
            payloads = (await session.scalars(stmt)).all()
        return [_decode_alert(p) for p in payloads]

    async def equity_points(
        self, *, since_ns: int | None = None, until_ns: int | None = None, max_points: int = 500
    ) -> list[EquityPoint]:
        """Equity snapshots, oldest first, thinned evenly to at most ``max_points``.

        The newest point is always kept.
        """
        stmt = select(EquitySnapshotRow).order_by(EquitySnapshotRow.ts_ns, EquitySnapshotRow.row_id)
        if since_ns is not None:
            stmt = stmt.where(EquitySnapshotRow.ts_ns >= since_ns)
        if until_ns is not None:
            stmt = stmt.where(EquitySnapshotRow.ts_ns <= until_ns)
        async with self._db.sessions() as session:
            rows = (await session.scalars(stmt)).all()
        points = [EquityPoint(r.ts_ns, r.equity, r.realized, r.ccy) for r in rows]
        if max_points > 0 and len(points) > max_points:
            n = len(points)
            picks = (
                sorted({(i * (n - 1)) // (max_points - 1) for i in range(max_points)}) if max_points > 1 else [n - 1]
            )
            points = [points[i] for i in picks]
        return points

    async def pnl_by_strategy(self) -> dict[str, Decimal]:
        """Total realised net profit per strategy, from execution reports."""
        async with self._db.sessions() as session:
            rows = (await session.execute(select(ExecutionRow.strategy, ExecutionRow.realized_net))).all()
        totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for strategy, realized in rows:
            totals[strategy] += realized
        return dict(sorted(totals.items()))

    async def pnl_by_venue(self) -> dict[str, Decimal]:
        """Realised net profit per venue.

        Each execution's realised profit is split across the venues it filled on,
        in proportion to filled notional. Executions without fills are skipped.
        """
        async with self._db.sessions() as session:
            realized = dict(
                (await session.execute(select(ExecutionRow.opportunity_id, ExecutionRow.realized_net))).all()
            )
            fills = (await session.execute(select(FillRow.opportunity_id, FillRow.venue, FillRow.notional))).all()
        per_exec: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
        for opp_id, venue, notional in fills:
            if opp_id in realized:
                per_exec[opp_id][venue] += notional
        totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for opp_id, by_venue in per_exec.items():
            weight = sum(by_venue.values(), ZERO)
            if weight <= 0:
                continue
            for venue, notional in by_venue.items():
                totals[venue] += realized[opp_id] * notional / weight
        return dict(sorted(totals.items()))

    async def cost_totals(self) -> CostTotals:
        """Fees and latency penalties of executed opportunities, plus losses from failed or partial executions."""
        async with self._db.sessions() as session:
            cost_rows = (
                await session.execute(
                    select(OpportunityRow.fees, OpportunityRow.latency_penalty).where(
                        OpportunityRow.status == "executed"
                    )
                )
            ).all()
            loss_rows = (
                await session.scalars(select(ExecutionRow.realized_net).where(ExecutionRow.status != "completed"))
            ).all()
        fees = sum((r[0] for r in cost_rows), ZERO)
        latency = sum((r[1] for r in cost_rows), ZERO)
        failed = -sum((r for r in loss_rows if r < 0), ZERO)
        return CostTotals(fees=fees, latency_penalty=latency, failed_legs=failed)

    async def count_executions(self, *, since_ns: int | None = None) -> int:
        """Number of execution reports, optionally only those finished since ``since_ns``."""
        stmt = select(func.count()).select_from(ExecutionRow)
        if since_ns is not None:
            stmt = stmt.where(ExecutionRow.finished_ns >= since_ns)
        async with self._db.sessions() as session:
            return int((await session.scalar(stmt)) or 0)

    async def realized_since(self, since_ns: int) -> Decimal:
        """Sum of realised net profit of executions finished at or after ``since_ns``."""
        stmt = select(ExecutionRow.realized_net).where(ExecutionRow.finished_ns >= since_ns)
        async with self._db.sessions() as session:
            values = (await session.scalars(stmt)).all()
        return sum(values, ZERO)

    async def purge_equity_before(self, ts_ns: int) -> int:
        """Delete equity snapshots older than ``ts_ns``. Returns how many were removed."""
        async with self._db.sessions() as session, session.begin():
            result = await session.execute(delete(EquitySnapshotRow).where(EquitySnapshotRow.ts_ns < ts_ns))
            return int(getattr(result, "rowcount", 0) or 0)


# ---------------------------------------------------------------------------
# Bus service
# ---------------------------------------------------------------------------

EquityProvider = Callable[[], "EquityPoint | Awaitable[EquityPoint | None] | None"]
"""Returns the current equity (or ``None`` when unknown). The runtime supplies it from the ledger."""

_PERSISTED = (Opportunity, ExecutionReport, Fill, Alert)


class PersistenceService:
    """Subscribes to the bus and writes opportunities, executions, fills and alerts to the database.

    Writes are batched by nature: while one batch is being written, new events
    queue up and form the next batch, so a busy bus costs few transactions and a
    quiet bus writes immediately. If the database fails, the batch is kept and
    retried (after ``retry_delay_s`` of clock time); at most ``max_pending`` events
    are held, oldest dropped first. Optionally takes an equity snapshot every
    ``equity_interval_s`` of clock time.
    """

    def __init__(
        self,
        bus: EventBus,
        clock: Clock,
        repository: Repository,
        *,
        batch_size: int = 500,
        retry_delay_s: float = 1.0,
        max_pending: int = 100_000,
        equity_provider: EquityProvider | None = None,
        equity_interval_s: float = 60.0,
    ) -> None:
        self._bus = bus
        self._clock = clock
        self._repo = repository
        self._batch_size = batch_size
        self._retry_delay_s = retry_delay_s
        self._max_pending = max_pending
        self._equity_provider = equity_provider
        self._equity_interval_s = equity_interval_s
        self._sub: Subscription | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._pending: list[Event] = []
        self._busy = False
        self.persisted = 0
        self.dropped = 0
        self.failures = 0

    async def start(self) -> None:
        """Subscribe and start the writer (and equity snapshot) tasks."""
        if self._sub is not None:
            return
        self._sub = self._bus.subscribe(WILDCARD, "persistence", maxsize=1_000_000)
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(self._writer(self._sub), name="persistence-writer")]
        if self._equity_provider is not None:
            self._tasks.append(loop.create_task(self._equity_loop(), name="persistence-equity"))

    async def stop(self) -> None:
        """Write everything that is still queued, then stop."""
        if self._sub is None:
            return
        sub, self._sub = self._sub, None
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        while (item := sub.get_nowait()) is not None:
            self._accept(item)
        self._bus.unsubscribe(sub)
        await self._write_pending()

    async def flush(self) -> None:
        """Wait until every event published so far has been written (or failed and is queued for retry)."""
        sub = self._sub
        while sub is not None and (len(sub) or self._busy):  # noqa: ASYNC110 - the bus queue has no drained event
            await asyncio.sleep(0)

    def _accept(self, item: Any) -> None:
        _, event = item
        if isinstance(event, _PERSISTED):
            self._pending.append(event)
            overflow = len(self._pending) - self._max_pending
            if overflow > 0:
                del self._pending[:overflow]
                self.dropped += overflow

    async def _write_pending(self) -> bool:
        while self._pending:
            batch = self._pending[: self._batch_size]
            try:
                await self._repo.save_events(batch)
            except Exception:
                self.failures += 1
                log.exception("persistence_write_failed", pending=len(self._pending))
                return False
            del self._pending[: len(batch)]
            self.persisted += len(batch)
        return True

    async def _writer(self, sub: Subscription) -> None:
        while True:
            item = await sub.get()
            self._busy = True
            try:
                self._accept(item)
                while len(self._pending) < self._batch_size and (more := sub.get_nowait()) is not None:
                    self._accept(more)
                ok = await self._write_pending()
            finally:
                self._busy = False
            if not ok:
                await self._clock.sleep(self._retry_delay_s)

    async def _equity_loop(self) -> None:
        assert self._equity_provider is not None
        while True:
            await self._clock.sleep(self._equity_interval_s)
            try:
                result = self._equity_provider()
                point = await result if inspect.isawaitable(result) else result
                if point is not None:
                    await self._repo.add_equity_point(point)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("equity_snapshot_failed")
