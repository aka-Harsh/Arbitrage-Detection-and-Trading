"""Small adapters that let independently built modules talk to each other.

The API defines the shapes it reads; storage and mapping were built in
parallel with their own method names. These adapters bridge them without
changing either side.
"""

from __future__ import annotations

import builtins
from typing import Literal

from arbiter.api.services import EquityPoint as ApiEquityPoint
from arbiter.api.services import PnlBreakdown
from arbiter.core.models import Alert, EventGroup, ExecutionReport, Opportunity, RiskDecision
from arbiter.mapping.store import MappingStore
from arbiter.storage.repository import Repository


class MappingServiceAdapter:
    """Exposes :class:`MappingStore` as the API's ``MappingService``."""

    def __init__(self, store: MappingStore) -> None:
        self.store = store

    def approved_groups(self) -> builtins.list[EventGroup]:
        return self.store.approved_groups()

    def group_for(self, event_key: str) -> EventGroup | None:
        return self.store.group_for(event_key)

    def list(self, status: str | None = None) -> builtins.list[EventGroup]:
        return [entry.group for entry in self.store.list(status)]

    def decide(self, canonical_event: str, decision: Literal["approve", "reject"]) -> EventGroup | None:
        for entry in self.store.list(None):
            if entry.group.canonical_event == canonical_event:
                updated = self.store.decide(entry.id, decision == "approve", by="dashboard")
                return updated.group
        return None


class RepositoryAdapter:
    """Exposes the storage :class:`Repository` as the API's ``QueryRepository``."""

    def __init__(self, repo: Repository) -> None:
        self.repo = repo

    async def recent_opportunities(
        self, limit: int, status: str | None = None, strategy: str | None = None
    ) -> list[Opportunity]:
        return await self.repo.list_opportunities(status=status, strategy=strategy, limit=limit)

    async def get_opportunity(self, opportunity_id: str) -> Opportunity | None:
        return await self.repo.get_opportunity(opportunity_id)

    async def recent_executions(self, limit: int) -> list[ExecutionReport]:
        return await self.repo.list_executions(limit=limit)

    async def get_execution(self, opportunity_id: str) -> ExecutionReport | None:
        return await self.repo.get_execution(opportunity_id)

    async def get_risk_decision(self, opportunity_id: str) -> RiskDecision | None:
        return await self.repo.get_risk(opportunity_id)

    async def equity_points(self, limit: int) -> list[ApiEquityPoint]:
        points = await self.repo.equity_points(max_points=limit)
        return [ApiEquityPoint(ts_ns=p.ts_ns, equity=p.equity, realized=p.realized) for p in points]

    async def pnl_breakdown(self) -> PnlBreakdown | None:
        costs = await self.repo.cost_totals()
        return PnlBreakdown(
            by_strategy=await self.repo.pnl_by_strategy(),
            by_venue=await self.repo.pnl_by_venue(),
            costs={
                "fees": costs.fees,
                "latency_penalty": costs.latency_penalty,
                "failed_legs": costs.failed_legs,
            },
        )

    async def recent_alerts(self, limit: int) -> list[Alert]:
        return await self.repo.list_alerts(limit=limit)
