"""Risk checks and position accounting for paper executions."""

from __future__ import annotations

import re
from collections import defaultdict, deque
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal
from typing import Any

from arbiter.config.schema import RiskConfig
from arbiter.contracts import FxConverter, VenueHealth
from arbiter.core.clock import NS_PER_SECOND, Clock
from arbiter.core.enums import ExecutionStatus, VenueState
from arbiter.core.models import ExecutionReport, Opportunity, RiskDecision
from arbiter.mapping.assets import canonical_asset

_ZERO = Decimal("0")
_ONE = Decimal("1")
_FOUR_PLACES = Decimal("0.0001")


class RiskManager:
    """Apply deterministic risk gates and track realised paper-trading risk."""

    def __init__(self, config: RiskConfig, clock: Clock, health: VenueHealth, fx: FxConverter, report_ccy: str) -> None:
        """Create a risk manager using injected time and market state."""
        self.config = config
        self.clock = clock
        self.health = health
        self.fx = fx
        self.report_ccy = report_ccy.upper()
        self._kill_reason: str | None = None
        self._daily_pnl: dict[int, Decimal] = defaultdict(lambda: _ZERO)
        self._realized_total = _ZERO
        self._peak_pnl = _ZERO
        self._drawdown = _ZERO
        self._exposure_venue: dict[str, Decimal] = defaultdict(lambda: _ZERO)
        self._exposure_asset: dict[str, Decimal] = defaultdict(lambda: _ZERO)
        self._positions: set[str] = set()
        self._in_flight: set[str] = set()
        self._exposure_ids: set[str] = set()
        self._scales: dict[str, Decimal] = {}
        self._opportunities: dict[str, Opportunity] = {}
        self._failure_times: dict[str, deque[int]] = defaultdict(deque)
        self._breakers: dict[str, tuple[int, str]] = {}

    @property
    def kill_switch_engaged(self) -> bool:
        """Whether new trades are currently blocked by the kill switch."""
        return self._kill_reason is not None

    def engage_kill_switch(self, reason: str) -> None:
        """Stop new trades and retain the reason for the dashboard."""
        self._kill_reason = reason

    def release_kill_switch(self) -> None:
        """Allow new trades after an operator has reviewed the risk state."""
        self._kill_reason = None

    def check(self, opportunity: Opportunity, now_ns: int) -> RiskDecision:
        """Evaluate every configured risk gate for an opportunity."""
        self._expire_breakers(now_ns)
        checks: dict[str, bool] = {}
        reasons: list[str] = []

        def record(name: str, passed: bool, reason: str) -> None:
            checks[name] = passed
            if not passed:
                reasons.append(reason)

        record("kill_switch", not self.kill_switch_engaged, self._kill_reason or "kill switch is engaged")
        age_ns = now_ns - opportunity.data_ts_ns
        data_fresh = 0 <= age_ns < self.config.max_data_age_ms * 1_000_000
        record("data_age", data_fresh, "market data is stale or timestamp is in the future")
        confident = opportunity.confidence >= self.config.min_confidence
        record("confidence", confident, "confidence is below the configured minimum")
        states = [self.health.state(leg.venue) for leg in opportunity.legs]
        healthy = all(state is VenueState.HEALTHY for state in states)
        record("venue_health", healthy, "one or more leg venues are not healthy")
        scopes = {opportunity.strategy.value, *(leg.venue for leg in opportunity.legs)}
        blocked = sorted(scope for scope in scopes if self._breaker_open(scope, now_ns))
        record("circuit_breaker", not blocked, f"circuit breaker open for: {', '.join(blocked)}")
        over_notional = opportunity.notional > self.config.max_notional_per_trade
        scale = _ONE
        if over_notional and opportunity.notional > 0:
            scale = (self.config.max_notional_per_trade / opportunity.notional).quantize(
                _FOUR_PLACES, rounding=ROUND_DOWN
            )
        record("max_notional", True, "")
        venues = {leg.venue for leg in opportunity.legs}
        assets = self._assets(opportunity)
        existing_scale = self._scales.get(opportunity.id, _ZERO)
        reserved = opportunity.notional * existing_scale if opportunity.id in self._exposure_ids else _ZERO
        venue_ok = all(
            self._exposure_venue[v] - reserved + opportunity.notional * scale <= self.config.max_exposure_per_venue
            for v in venues
        )
        record("venue_exposure", venue_ok, "trade would exceed a venue exposure limit")
        asset_ok = all(
            self._exposure_asset[a] - reserved + opportunity.notional * scale <= self.config.max_exposure_per_asset
            for a in assets
        )
        record("asset_exposure", asset_ok, "trade would exceed an asset exposure limit")
        occupied = len((self._positions | self._in_flight) - {opportunity.id})
        record("open_positions", occupied < self.config.max_open_positions, "maximum open positions reached")
        day = self._utc_day(now_ns)
        record("daily_loss", self._daily_pnl[day] > -self.config.daily_loss_limit, "daily loss limit reached")
        record("drawdown", self._drawdown < self.config.max_drawdown, "maximum drawdown reached")
        depegged = sorted(
            {canonical_asset(leg.quote) for leg in opportunity.legs if self.fx.is_depegged(canonical_asset(leg.quote))}
        )
        record("depeg", not depegged, f"depegged quote asset(s): {', '.join(depegged)}")
        if not checks["daily_loss"]:
            self.engage_kill_switch("daily loss limit breached")
        if not checks["drawdown"]:
            self.engage_kill_switch("maximum drawdown breached")
        self._opportunities[opportunity.id] = opportunity
        if all(checks.values()):
            self._in_flight.add(opportunity.id)
            self._scales[opportunity.id] = scale
            self._add_exposure(opportunity)
        return RiskDecision(approved=all(checks.values()), checks=checks, reasons=tuple(reasons), scale=scale)

    def on_execution(self, report: ExecutionReport) -> None:
        """Update PnL, exposure, open positions and failure breakers."""
        now_ns = self.clock.now_ns()
        day = self._utc_day(now_ns)
        realized = report.realized_net
        if report.ccy.upper() != self.report_ccy:
            converted = self.fx.convert(realized, report.ccy, self.report_ccy)
            if converted is None:
                self.engage_kill_switch("unable to convert realized PnL")
                realized = _ZERO
            else:
                realized = converted
        self._daily_pnl[day] += realized
        self._realized_total += realized
        self._peak_pnl = max(self._peak_pnl, self._realized_total)
        self._drawdown = max(self._drawdown, self._peak_pnl - self._realized_total)
        opportunity = self._opportunities.get(report.opportunity_id)
        failing = (
            report.status is ExecutionStatus.FAILED
            or report.status.value.startswith("leg_risk_")
            or any(note.startswith("leg_risk_") for note in report.notes)
        )
        if failing and opportunity is not None:
            self._record_failure(opportunity.strategy.value, now_ns)
            for venue in opportunity.venues:
                self._record_failure(venue, now_ns)
        if opportunity is not None:
            self._remove_exposure(report.opportunity_id)
            self._in_flight.discard(report.opportunity_id)
            if report.status is ExecutionStatus.LEG_RISK_HELD:
                self._positions.add(report.opportunity_id)
                self._add_exposure(opportunity)
        if self._daily_pnl[day] <= -self.config.daily_loss_limit:
            self.engage_kill_switch("daily loss limit breached")
        if self._drawdown >= self.config.max_drawdown:
            self.engage_kill_switch("maximum drawdown breached")

    def snapshot(self) -> dict[str, Any]:
        """Return risk limits and current usage in the dashboard API shape."""
        now_ns = self.clock.now_ns()
        self._expire_breakers(now_ns)
        strategy_names = {"cross_venue", "triangular", "funding", "complete_set"}
        breakers = [
            {
                "scope": "strategy" if name in strategy_names else "venue",
                "name": name,
                "open": until > now_ns,
                "until_ms": until // 1_000_000,
                "reason": reason,
            }
            for name, (until, reason) in sorted(self._breakers.items())
        ]
        return {
            "kill_switch": self.kill_switch_engaged,
            "kill_switch_reason": self._kill_reason,
            "limits": {
                "max_notional_per_trade": str(self.config.max_notional_per_trade),
                "daily_loss_limit": str(self.config.daily_loss_limit),
                "max_drawdown": str(self.config.max_drawdown),
            },
            "usage": {
                "daily_pnl": str(self._daily_pnl[self._utc_day(now_ns)]),
                "drawdown": str(self._drawdown),
                "open_positions": len(self._positions | self._in_flight),
                "exposure_by_venue": {key: str(value) for key, value in sorted(self._exposure_venue.items()) if value},
                "exposure_by_asset": {key: str(value) for key, value in sorted(self._exposure_asset.items()) if value},
            },
            "breakers": breakers,
        }

    def _record_failure(self, scope: str, now_ns: int) -> None:
        """Count a failure and open its breaker after the configured threshold."""
        window_ns = int(self.config.circuit_breaker_window_s * NS_PER_SECOND)
        times = self._failure_times[scope]
        while times and now_ns - times[0] > window_ns:
            times.popleft()
        times.append(now_ns)
        if len(times) >= self.config.circuit_breaker_failures:
            until = now_ns + int(self.config.circuit_breaker_cooldown_s * NS_PER_SECOND)
            self._breakers[scope] = (until, f"{len(times)} failures in {self.config.circuit_breaker_window_s:g}s")
            times.clear()

    def _expire_breakers(self, now_ns: int) -> None:
        """Remove breakers whose cooldown has elapsed."""
        self._breakers = {name: value for name, value in self._breakers.items() if value[0] > now_ns}

    def _breaker_open(self, scope: str, now_ns: int) -> bool:
        """Check a scope's breaker after expiring elapsed cooldowns."""
        state = self._breakers.get(scope)
        return state is not None and state[0] > now_ns

    def _remove_exposure(self, opportunity_id: str) -> None:
        """Release tracked exposure when an opportunity is no longer held."""
        if opportunity_id not in self._exposure_ids:
            return
        opportunity = self._opportunities.get(opportunity_id)
        if opportunity is not None:
            amount = opportunity.notional * self._scales.get(opportunity_id, _ONE)
            for venue in opportunity.venues:
                self._exposure_venue[venue] = max(_ZERO, self._exposure_venue[venue] - amount)
            for asset in self._assets(opportunity):
                self._exposure_asset[asset] = max(_ZERO, self._exposure_asset[asset] - amount)
        self._positions.discard(opportunity_id)
        self._exposure_ids.discard(opportunity_id)

    def _add_exposure(self, opportunity: Opportunity) -> None:
        """Reserve notional against every represented venue and asset."""
        if opportunity.id in self._exposure_ids:
            return
        for venue in opportunity.venues:
            self._exposure_venue[venue] += opportunity.notional * self._scales.get(opportunity.id, _ONE)
        for asset in self._assets(opportunity):
            self._exposure_asset[asset] += opportunity.notional * self._scales.get(opportunity.id, _ONE)
        self._exposure_ids.add(opportunity.id)

    @staticmethod
    def _assets(opportunity: Opportunity) -> set[str]:
        """Return canonical base assets represented by an opportunity."""
        assets: set[str] = set()
        for leg in opportunity.legs:
            symbol = leg.symbol.upper()
            quote = canonical_asset(leg.quote)
            separated = re.split(r"[/\-_:]", symbol, maxsplit=1)
            if len(separated) == 2:
                base = separated[0]
            elif symbol.endswith(quote):
                base = symbol.removesuffix(quote)
            else:
                base = symbol
            assets.add(canonical_asset(base))
        return assets

    @staticmethod
    def _utc_day(now_ns: int) -> int:
        """Return the UTC calendar day ordinal for a nanosecond timestamp."""
        return datetime.fromtimestamp(now_ns // 1_000_000_000, UTC).date().toordinal()
