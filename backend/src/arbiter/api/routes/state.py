"""Runtime state of the API: ring buffers fed from the bus, the WebSocket hub
and the calculations behind the overview, PnL and venue endpoints."""

from __future__ import annotations

import asyncio
import hashlib
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import structlog

from arbiter.api.serialize import ns_to_ms, serialize
from arbiter.api.services import ApiServices, EquityPoint, PnlBreakdown
from arbiter.bus.bus import Subscription, consume
from arbiter.core.enums import ExecutionStatus, OpportunityStatus, VenueState
from arbiter.core.events import Topic
from arbiter.core.models import (
    Alert,
    EventGroup,
    ExecutionReport,
    FundingUpdate,
    Opportunity,
    VenueStatusUpdate,
)

log = structlog.get_logger(__name__)

DAY_NS = 86_400 * 1_000_000_000
MAX_POINTS = 500
CLIENT_QUEUE_SIZE = 256
ACTIVE_STATUSES = frozenset({OpportunityStatus.DETECTED, OpportunityStatus.APPROVED, OpportunityStatus.EXECUTING})
FAILURE_STATUSES = frozenset(
    {
        ExecutionStatus.FAILED,
        ExecutionStatus.PARTIAL,
        ExecutionStatus.LEG_RISK_UNWOUND,
        ExecutionStatus.LEG_RISK_HEDGED,
        ExecutionStatus.LEG_RISK_HELD,
    }
)
ZERO = Decimal(0)


def fmt(value: Decimal) -> str:
    """Plain (non-scientific) decimal string."""
    return format(value, "f")


def mapping_id(canonical_event: str) -> str:
    """Stable API id for a mapping, derived from its canonical event."""
    return "map_" + hashlib.sha1(canonical_event.encode(), usedforsecurity=False).hexdigest()[:12]


@dataclass(eq=False)
class Client:
    """One WebSocket client with its own bounded queue."""

    queue: asyncio.Queue[dict[str, Any] | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=CLIENT_QUEUE_SIZE)
    )
    dropped: bool = False


class Hub:
    """Fan-out to WebSocket clients without ever blocking the caller."""

    def __init__(self) -> None:
        self.clients: set[Client] = set()

    def add(self) -> Client:
        """Register a new client."""
        client = Client()
        self.clients.add(client)
        return client

    def remove(self, client: Client) -> None:
        """Forget a client."""
        self.clients.discard(client)

    def broadcast(self, type_: str, data: Any) -> None:
        """Queue a message for every client; clients whose queue is full are dropped."""
        if not self.clients:
            return
        message = {"type": type_, "data": serialize(data)}
        for client in list(self.clients):
            try:
                client.queue.put_nowait(message)
            except asyncio.QueueFull:
                self.drop(client)

    def drop(self, client: Client) -> None:
        """Remove a slow client and tell its sender loop to close the socket."""
        self.clients.discard(client)
        client.dropped = True
        while True:
            try:
                client.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        client.queue.put_nowait(None)
        log.warning("ws_client_dropped", reason="slow_consumer")


class ApiState:
    """In-memory buffers, counters and derived views shared by all routes."""

    def __init__(self, services: ApiServices) -> None:
        self.s = services
        size = services.buffer_size
        self.opps: dict[str, Opportunity] = {}
        self.execs: dict[str, ExecutionReport] = {}
        self.alerts: deque[Alert] = deque(maxlen=size)
        self.funding: dict[tuple[str, str], FundingUpdate] = {}
        self.points: deque[EquityPoint] = deque(maxlen=MAX_POINTS)
        self.hub = Hub()
        self.started_ns = services.started_ns if services.started_ns is not None else services.clock.now_ns()
        self.kill_reason: str | None = None
        self._max = size
        self._day = self.s.clock.now_ns() // DAY_NS
        self.opps_today = 0
        self.execs_today = 0
        self.pnl_today = ZERO
        self.wins = 0
        self.finished = 0
        self.realized_total = ZERO
        self.by_strategy: dict[str, Decimal] = {}
        self.by_venue: dict[str, Decimal] = {}
        self.cost_fees = ZERO
        self.cost_latency = ZERO
        self.cost_failed = ZERO
        self._starting: Decimal | None = None
        self._first_equity: Decimal | None = None
        self._last_sample_ns: int | None = None

    # ------------------------------------------------------------------ bus

    def _roll_day(self) -> None:
        day = self.s.clock.now_ns() // DAY_NS
        if day != self._day:
            self._day = day
            self.opps_today = 0
            self.execs_today = 0
            self.pnl_today = ZERO

    def ingest(self, topic: str, event: Any) -> None:
        """Record a bus event in the buffers and push it to WebSocket clients."""
        self._roll_day()
        if topic == Topic.OPPORTUNITY and isinstance(event, Opportunity):
            if event.id not in self.opps:
                self.opps_today += 1
                if len(self.opps) >= self._max:
                    self.opps.pop(next(iter(self.opps)))
            self.opps[event.id] = event
            self.hub.broadcast("opportunity", event)
        elif topic == Topic.EXECUTION and isinstance(event, ExecutionReport):
            self._record_execution(event)
            self.hub.broadcast("execution", event)
        elif topic == Topic.ALERT and isinstance(event, Alert):
            self.alerts.append(event)
            self.hub.broadcast("alert", event)
        elif topic == Topic.VENUE_STATUS and isinstance(event, VenueStatusUpdate):
            self.hub.broadcast("venue_status", event)
        elif topic == Topic.FUNDING and isinstance(event, FundingUpdate):
            self.funding[(event.venue, event.symbol)] = event

    def _record_execution(self, report: ExecutionReport) -> None:
        if report.opportunity_id in self.execs:
            self.execs[report.opportunity_id] = report
            return
        if len(self.execs) >= self._max:
            self.execs.pop(next(iter(self.execs)))
        self.execs[report.opportunity_id] = report
        self.execs_today += 1
        self.finished += 1
        self.realized_total += report.realized_net
        self.pnl_today += report.realized_net
        if report.realized_net > 0:
            self.wins += 1
        key = str(report.strategy)
        self.by_strategy[key] = self.by_strategy.get(key, ZERO) + report.realized_net
        venues = list(dict.fromkeys(f.venue for f in report.fills))
        for venue in venues:
            share = report.realized_net / len(venues)
            self.by_venue[venue] = self.by_venue.get(venue, ZERO) + share
        for fill in report.fills:
            converted = self.s.fx.convert(fill.fee, fill.fee_ccy, report.ccy)
            if converted is not None:
                self.cost_fees += converted
        opp = self.opps.get(report.opportunity_id)
        if opp is not None:
            self.cost_latency += opp.costs.latency_penalty
        if report.status in FAILURE_STATUSES and report.realized_net < 0:
            self.cost_failed += -report.realized_net

    def start(self) -> list[asyncio.Task[None]]:
        """Subscribe to the bus and start the consumer and overview tasks."""
        tasks: list[asyncio.Task[None]] = []
        for topic in (
            Topic.OPPORTUNITY,
            Topic.EXECUTION,
            Topic.ALERT,
            Topic.VENUE_STATUS,
            Topic.FUNDING,
        ):
            sub: Subscription = self.s.bus.subscribe(topic, f"api.{topic}", maxsize=10_000)
            tasks.append(asyncio.ensure_future(consume(sub, self._handler(str(topic)))))
        tasks.append(asyncio.ensure_future(self._tick_loop()))
        return tasks

    def _handler(self, topic: str) -> Callable[[Any], None]:
        def handle(event: Any) -> None:
            self.ingest(topic, event)

        return handle

    async def _tick_loop(self) -> None:
        while True:
            try:
                self.sample_equity()
                self.hub.broadcast("overview", self.overview())
            except Exception:
                log.exception("overview_tick_failed")
            await self.s.clock.sleep(self.s.overview_interval_s)

    # -------------------------------------------------------------- derived

    def equity(self) -> Decimal | None:
        """Current portfolio equity in the report currency, if rates are known."""
        return self.s.portfolio.equity(self.s.config.report_ccy, self.s.fx)

    def starting_equity(self) -> Decimal | None:
        """Equity at start: configured starting balances, else the first equity seen."""
        if self._starting is not None:
            return self._starting
        cfg = self.s.config
        total = ZERO
        ok = True
        balances: dict[str, dict[str, Decimal]] = {v: dict(b) for v, b in cfg.execution.starting_balances.items()}
        for venue in cfg.enabled_venues():
            if venue not in balances and cfg.execution.default_balances:
                balances[venue] = dict(cfg.execution.default_balances)
        for assets in balances.values():
            for asset, amount in assets.items():
                value = self.s.fx.convert(amount, asset, cfg.report_ccy)
                if value is None:
                    ok = False
                else:
                    total += value
        if ok and balances:
            self._starting = total
            return total
        return self._first_equity

    def sample_equity(self, force: bool = False) -> None:
        """Append an equity point if the sampling interval has passed."""
        now = self.s.clock.now_ns()
        equity = self.equity()
        if equity is None:
            return
        if self._first_equity is None:
            self._first_equity = equity
        interval = int(self.s.equity_sample_interval_s * 1e9)
        if not force and self._last_sample_ns is not None and now - self._last_sample_ns < interval:
            return
        self._last_sample_ns = now
        self.points.append(EquityPoint(ts_ns=now, equity=equity, realized=self.realized_total))

    def overview(self) -> dict[str, Any]:
        """The ``GET /api/overview`` payload."""
        self._roll_day()
        now = self.s.clock.now_ns()
        equity = self.equity()
        starting = self.starting_equity()
        active = sum(
            1
            for o in self.opps.values()
            if o.status in ACTIVE_STATUSES and (o.expires_ns is None or o.expires_ns > now)
        )
        enabled = self.s.config.enabled_venues()
        healthy = sum(1 for v in enabled if self.venue_state(v) == VenueState.HEALTHY)
        pnl_total = equity - starting if equity is not None and starting is not None else None
        return {
            "ccy": self.s.config.report_ccy,
            "equity": None if equity is None else fmt(equity),
            "starting_equity": None if starting is None else fmt(starting),
            "pnl_today": fmt(self.pnl_today),
            "pnl_total": None if pnl_total is None else fmt(pnl_total),
            "opportunities_active": active,
            "opportunities_today": self.opps_today,
            "executions_today": self.execs_today,
            "win_rate": self.wins / self.finished if self.finished else 0.0,
            "venues_healthy": healthy,
            "venues_total": len(enabled),
            "kill_switch": self.s.risk.kill_switch_engaged,
        }

    def venue_state(self, venue: str) -> VenueState:
        """Health state of a venue, ``disabled`` when it is switched off in config."""
        if venue in self.s.config.venues and not self.s.config.venues[venue].enabled:
            return VenueState.DISABLED
        try:
            return self.s.health.state(venue)
        except Exception:
            log.exception("venue_state_failed", venue=venue)
            return VenueState.FAILED

    def venues(self) -> list[dict[str, Any]]:
        """The ``GET /api/venues`` payload."""
        snap = self.s.health.snapshot()
        names = list(dict.fromkeys([*self.s.config.venues, *snap]))
        now = self.s.clock.now_ns()
        out: list[dict[str, Any]] = []
        for venue in names:
            info = snap.get(venue, {})
            instruments = self.s.instruments.venue_instruments(venue)
            asset_class = info.get("asset_class")
            if asset_class is None and instruments:
                asset_class = str(instruments[0].asset_class)
            books_fresh = info.get("books_fresh")
            if books_fresh is None:
                books_fresh = sum(1 for i in instruments if self.s.books.is_fresh(venue, i.symbol, now))
            out.append(
                {
                    "venue": venue,
                    "display_name": info.get("display_name") or venue.replace("_", " ").title(),
                    "asset_class": None if asset_class is None else str(asset_class),
                    "state": str(self.venue_state(venue)),
                    "reason": info.get("reason"),
                    "latency_ms": self.s.health.latency_ms(venue),
                    "quality": self.s.health.quality(venue),
                    "msg_rate": info.get("msg_rate", 0.0),
                    "instruments": info.get("instruments", len(instruments)),
                    "subscribed": info.get("subscribed", 0),
                    "books_fresh": books_fresh,
                    "last_update_ms": ns_to_ms(info.get("last_update_ns")),
                    "reconnects": info.get("reconnects", 0),
                }
            )
        return out

    def memory_pnl(self) -> PnlBreakdown:
        """PnL breakdown from the in-memory execution buffer."""
        return PnlBreakdown(
            by_strategy=dict(self.by_strategy),
            by_venue=dict(self.by_venue),
            costs={
                "fees": self.cost_fees,
                "latency_penalty": self.cost_latency,
                "failed_legs": self.cost_failed,
            },
        )

    def funding_rows(self) -> list[dict[str, Any]]:
        """The ``GET /api/funding`` payload, largest annualised rate first."""
        rows: list[dict[str, Any]] = []
        for upd in self.funding.values():
            inst = self.s.instruments.get(upd.venue, upd.symbol)
            annual = upd.rate * Decimal(31_536_000) / Decimal(upd.interval_s) * 100
            rows.append(
                {
                    "venue": upd.venue,
                    "symbol": upd.symbol,
                    "base": inst.base if inst else None,
                    "rate": fmt(upd.rate),
                    "interval_s": upd.interval_s,
                    "annualised_pct": fmt(annual.quantize(Decimal("0.01"))),
                    "next_funding_ms": ns_to_ms(upd.next_funding_ns),
                    "mark_price": None if upd.mark_price is None else fmt(upd.mark_price),
                }
            )
        rows.sort(key=lambda r: abs(Decimal(r["annualised_pct"])), reverse=True)
        return rows

    def mapping_json(self, group: EventGroup) -> dict[str, Any]:
        """One mapping in the ``/api/mappings`` shape."""
        legs: list[dict[str, Any]] = []
        for link in group.links:
            insts = [
                i
                for i in (
                    self.s.instruments.by_event(group.canonical_event) or self.s.instruments.by_event(link.event_key)
                )
                if i.venue == link.venue
            ]
            expiries = [i.expiry_ns for i in insts if i.expiry_ns is not None]
            named = next((i.display_name for i in insts if i.display_name), None)
            legs.append(
                {
                    "venue": link.venue,
                    "event_key": link.event_key,
                    "title": named or group.title,
                    "outcomes": list(dict.fromkeys(link.outcome_map.values())),
                    "close_ms": ns_to_ms(min(expiries)) if expiries else None,
                    "rules": None,
                }
            )
        return {
            "id": mapping_id(group.canonical_event),
            "canonical_event": group.canonical_event,
            "status": group.status,
            "confidence": group.confidence,
            "legs": legs,
            "warnings": list(group.warnings),
        }
