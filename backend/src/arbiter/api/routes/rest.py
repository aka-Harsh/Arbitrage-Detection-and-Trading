"""REST routes under ``/api``."""

from __future__ import annotations

from typing import Any, Literal

import structlog
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from arbiter.api.routes.state import ApiState, fmt, mapping_id
from arbiter.api.serialize import ns_to_ms, serialize
from arbiter.core.enums import InstrumentKind, OpportunityStatus, Severity, StrategyKind
from arbiter.core.models import Alert, ExecutionReport, Opportunity, RiskDecision
from arbiter.mapping.assets import canonical_asset

log = structlog.get_logger(__name__)


class KillSwitchBody(BaseModel):
    """Body of ``POST /api/risk/kill-switch``."""

    engaged: bool
    reason: str = "manual"


class MappingDecisionBody(BaseModel):
    """Body of ``POST /api/mappings/{id}``."""

    decision: Literal["approve", "reject"]


def _strip_env(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_env(v) for k, v in value.items() if not str(k).endswith("_env")}
    if isinstance(value, list):
        return [_strip_env(v) for v in value]
    return value


def make_router(state: ApiState) -> APIRouter:
    """Build the ``/api`` router bound to ``state``."""
    r = APIRouter(prefix="/api")
    s = state.s

    async def opportunities(limit: int, status: str | None = None, strategy: str | None = None) -> list[Opportunity]:
        items = {
            o.id: o
            for o in state.opps.values()
            if (status is None or o.status == status) and (strategy is None or o.strategy == strategy)
        }
        if s.repo is not None:
            try:
                for o in await s.repo.recent_opportunities(limit, status, strategy):
                    items.setdefault(o.id, o)
            except Exception:
                log.exception("repo_opportunities_failed")
        ordered = sorted(items.values(), key=lambda o: (o.detected_ns, o.updated_ns), reverse=True)
        return ordered[:limit]

    async def executions(limit: int) -> list[ExecutionReport]:
        items = dict(state.execs)
        if s.repo is not None:
            try:
                for e in await s.repo.recent_executions(limit):
                    items.setdefault(e.opportunity_id, e)
            except Exception:
                log.exception("repo_executions_failed")
        return sorted(items.values(), key=lambda e: e.finished_ns, reverse=True)[:limit]

    def risk_payload() -> dict[str, Any]:
        snap = s.risk.snapshot()
        cfg = s.config.risk
        limits = snap.get("limits") or {
            "max_notional_per_trade": cfg.max_notional_per_trade,
            "daily_loss_limit": cfg.daily_loss_limit,
            "max_drawdown": cfg.max_drawdown,
        }
        usage = {
            "daily_pnl": "0",
            "drawdown": "0",
            "open_positions": 0,
            "exposure_by_venue": {},
            "exposure_by_asset": {},
            **(snap.get("usage") or {}),
        }
        engaged = s.risk.kill_switch_engaged
        reason = snap.get("kill_switch_reason", state.kill_reason) if engaged else None
        return {
            "kill_switch": engaged,
            "kill_switch_reason": reason,
            "limits": serialize(limits),
            "usage": serialize(usage),
            "breakers": serialize(list(snap.get("breakers") or [])),
        }

    @r.get("/health")
    async def health() -> dict[str, Any]:
        now = s.clock.now_ns()
        return {
            "status": "ok",
            "version": s.version,
            "uptime_s": max(0.0, (now - state.started_ns) / 1e9),
            "kill_switch": s.risk.kill_switch_engaged,
            "mode": s.mode,
            "started_at_ms": ns_to_ms(state.started_ns),
        }

    @r.get("/overview")
    async def overview() -> dict[str, Any]:
        return state.overview()

    @r.get("/venues")
    async def venues() -> list[dict[str, Any]]:
        return state.venues()

    @r.get("/opportunities")
    async def list_opportunities(
        status: OpportunityStatus | None = None,
        strategy: StrategyKind | None = None,
        limit: int = Query(100, ge=1, le=1000),
    ) -> Any:
        items = await opportunities(
            limit,
            None if status is None else str(status),
            None if strategy is None else str(strategy),
        )
        return serialize(items)

    @r.get("/opportunities/{opportunity_id}")
    async def opportunity_detail(opportunity_id: str) -> dict[str, Any]:
        opp = state.opps.get(opportunity_id)
        if opp is None and s.repo is not None:
            opp = await s.repo.get_opportunity(opportunity_id)
        if opp is None:
            raise HTTPException(404, f"opportunity {opportunity_id} not found")
        execution = state.execs.get(opportunity_id)
        if execution is None and s.repo is not None:
            execution = await s.repo.get_execution(opportunity_id)
        decision: RiskDecision | None = None
        try:
            if s.repo is not None:
                decision = await s.repo.get_risk_decision(opportunity_id)
            if decision is None:
                decision = s.risk.check(opp, s.clock.now_ns())
        except Exception:
            log.exception("risk_decision_failed", opportunity_id=opportunity_id)
        return {
            "opportunity": serialize(opp),
            "execution": serialize(execution),
            "risk": serialize(decision),
        }

    @r.get("/executions")
    async def list_executions(limit: int = Query(100, ge=1, le=1000)) -> Any:
        return serialize(await executions(limit))

    @r.get("/balances")
    async def balances() -> dict[str, Any]:
        ccy = s.config.report_ccy
        equity = state.equity()
        venues: dict[str, dict[str, dict[str, str | None]]] = {}
        for venue, assets in s.portfolio.balances().items():
            venues[venue] = {}
            for asset, total in assets.items():
                available = s.portfolio.available(venue, asset)
                value = s.fx.convert(total, asset, ccy)
                venues[venue][asset] = {
                    "total": fmt(total),
                    "available": fmt(available),
                    "reserved": fmt(total - available),
                    "value": None if value is None else fmt(value),
                }
        return {"ccy": ccy, "equity": None if equity is None else fmt(equity), "venues": venues}

    @r.get("/pnl")
    async def pnl() -> dict[str, Any]:
        points = list(state.points)
        breakdown = state.memory_pnl()
        if s.repo is not None:
            try:
                stored = await s.repo.equity_points(500)
                if stored:
                    points = stored
                stored_breakdown = await s.repo.pnl_breakdown()
                if stored_breakdown is not None:
                    breakdown = stored_breakdown
            except Exception:
                log.exception("repo_pnl_failed")
        if not points:
            state.sample_equity(force=True)
            points = list(state.points)
        return {
            "ccy": s.config.report_ccy,
            "points": serialize(points[-500:]),
            "by_strategy": serialize(breakdown.by_strategy),
            "by_venue": serialize(breakdown.by_venue),
            "costs": serialize(breakdown.costs),
        }

    @r.get("/risk")
    async def get_risk() -> dict[str, Any]:
        return risk_payload()

    @r.post("/risk/kill-switch")
    async def kill_switch(body: KillSwitchBody) -> dict[str, Any]:
        now = s.clock.now_ns()
        if body.engaged:
            state.kill_reason = body.reason
            s.risk.engage_kill_switch(body.reason)
        else:
            state.kill_reason = None
            s.risk.release_kill_switch()
        word = "engaged" if body.engaged else "released"
        alert = Alert(
            severity=Severity.CRITICAL if body.engaged else Severity.WARNING,
            code=f"kill_switch_{word}",
            message=f"kill switch {word}: {body.reason}",
            ts_ns=now,
        )
        s.bus.publish("alert", alert)
        return risk_payload()

    @r.get("/funding")
    async def funding() -> list[dict[str, Any]]:
        return state.funding_rows()

    @r.get("/prices/{base}")
    async def prices(base: str, kind: InstrumentKind = InstrumentKind.SPOT) -> dict[str, Any]:
        base = canonical_asset(base)
        ccy = s.config.report_ccy
        now = s.clock.now_ns()
        rows: list[dict[str, Any]] = []
        for inst in s.instruments.by_base(base, kind):
            book = s.books.get(inst.venue, inst.symbol)
            if book is None:
                continue
            bid = book.best_bid[0] if book.best_bid else None
            ask = book.best_ask[0] if book.best_ask else None
            bid_ccy = None if bid is None else s.fx.convert(bid, inst.quote, ccy)
            ask_ccy = None if ask is None else s.fx.convert(ask, inst.quote, ccy)
            age = s.books.age_ms(inst.venue, inst.symbol, now)
            rows.append(
                {
                    "venue": inst.venue,
                    "symbol": inst.symbol,
                    "quote": inst.quote,
                    "bid": None if bid is None else fmt(bid),
                    "ask": None if ask is None else fmt(ask),
                    "bid_ccy": None if bid_ccy is None else fmt(bid_ccy),
                    "ask_ccy": None if ask_ccy is None else fmt(ask_ccy),
                    "age_ms": None if age is None else int(age),
                    "fresh": s.books.is_fresh(inst.venue, inst.symbol, now),
                }
            )
        rows.sort(key=lambda row: (row["venue"], row["symbol"]))
        return {"base": base, "ccy": ccy, "rows": rows}

    @r.get("/books/{venue}/{symbol:path}")
    async def book(venue: str, symbol: str) -> Any:
        update = s.books.get(venue, symbol)
        if update is None:
            raise HTTPException(404, f"no book for {venue}:{symbol}")
        return serialize(update)

    @r.get("/mappings")
    async def mappings(status: Literal["pending", "approved", "rejected"] | None = None) -> Any:
        return [state.mapping_json(g) for g in s.mapping.list(status)]

    @r.post("/mappings/{mapping_id_}")
    async def decide_mapping(mapping_id_: str, body: MappingDecisionBody) -> Any:
        group = next(
            (g for g in s.mapping.list(None) if mapping_id(g.canonical_event) == mapping_id_),
            None,
        )
        if group is None:
            raise HTTPException(404, f"mapping {mapping_id_} not found")
        updated = s.mapping.decide(group.canonical_event, body.decision)
        if updated is None:
            raise HTTPException(404, f"mapping {mapping_id_} not found")
        return state.mapping_json(updated)

    @r.get("/alerts")
    async def alerts(limit: int = Query(100, ge=1, le=1000)) -> Any:
        items: dict[tuple[int, str, str], Alert] = {(a.ts_ns, a.code, a.message): a for a in state.alerts}
        if s.repo is not None:
            try:
                for a in await s.repo.recent_alerts(limit):
                    items.setdefault((a.ts_ns, a.code, a.message), a)
            except Exception:
                log.exception("repo_alerts_failed")
        ordered = sorted(items.values(), key=lambda a: a.ts_ns, reverse=True)[:limit]
        return serialize(ordered)

    @r.get("/config")
    async def config() -> Any:
        return _strip_env(s.config.model_dump(mode="json"))

    return r
