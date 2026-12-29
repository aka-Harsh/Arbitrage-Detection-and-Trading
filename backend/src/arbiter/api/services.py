"""Dependencies the API reads from.

The API depends only on the protocols in ``arbiter.contracts`` plus the small
extensions defined here, so the runtime can wire any implementation in and
tests can use fakes.
"""

from __future__ import annotations

import builtins
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol

import msgspec

from arbiter import __version__
from arbiter.bus.bus import EventBus
from arbiter.config.schema import AppConfig
from arbiter.contracts import (
    BookView,
    EventMapping,
    FxConverter,
    InstrumentDirectory,
    Portfolio,
    RiskEngine,
    VenueHealth,
)
from arbiter.core.clock import Clock
from arbiter.core.models import Alert, EventGroup, ExecutionReport, Opportunity, RiskDecision


class VenueHealthView(VenueHealth, Protocol):
    """Venue health plus a per-venue snapshot for the dashboard."""

    def snapshot(self) -> Mapping[str, Mapping[str, Any]]:
        """Per venue, any of: ``reason``, ``msg_rate``, ``instruments``,
        ``subscribed``, ``books_fresh``, ``last_update_ns``, ``reconnects``,
        ``display_name`` and ``asset_class``. Missing keys are filled in by the API."""
        ...


class MappingService(EventMapping, Protocol):
    """Event mappings with review: list by status and approve or reject."""

    def list(self, status: str | None = None) -> builtins.list[EventGroup]:
        """Every mapping, or only those with this status."""
        ...

    def decide(self, canonical_event: str, decision: Literal["approve", "reject"]) -> EventGroup | None:
        """Record a decision and return the updated group, or None if unknown."""
        ...


class EquityPoint(msgspec.Struct, frozen=True, kw_only=True):
    """One point of the equity curve."""

    ts_ns: int
    equity: Decimal
    realized: Decimal


class PnlBreakdown(msgspec.Struct, frozen=True, kw_only=True):
    """Realised profit and loss split by strategy and venue, plus cost totals."""

    by_strategy: dict[str, Decimal]
    by_venue: dict[str, Decimal]
    costs: dict[str, Decimal]


class QueryRepository(Protocol):
    """Persistent history. Optional: the API falls back to in-memory buffers."""

    async def recent_opportunities(
        self, limit: int, status: str | None = None, strategy: str | None = None
    ) -> list[Opportunity]: ...

    async def get_opportunity(self, opportunity_id: str) -> Opportunity | None: ...

    async def recent_executions(self, limit: int) -> list[ExecutionReport]: ...

    async def get_execution(self, opportunity_id: str) -> ExecutionReport | None: ...

    async def get_risk_decision(self, opportunity_id: str) -> RiskDecision | None: ...

    async def equity_points(self, limit: int) -> list[EquityPoint]:
        """Oldest first."""
        ...

    async def pnl_breakdown(self) -> PnlBreakdown | None: ...

    async def recent_alerts(self, limit: int) -> list[Alert]: ...


@dataclass
class ApiServices:
    """Everything the API needs. Built by the runtime."""

    books: BookView
    instruments: InstrumentDirectory
    health: VenueHealthView
    portfolio: Portfolio
    risk: RiskEngine
    fx: FxConverter
    mapping: MappingService
    bus: EventBus
    clock: Clock
    config: AppConfig
    repo: QueryRepository | None = None
    mode: Literal["live", "replay"] = "live"
    version: str = __version__
    started_ns: int | None = None
    """Start time; defaults to the clock time when the app is created."""
    overview_interval_s: float = 2.0
    equity_sample_interval_s: float = 30.0
    buffer_size: int = 5_000
