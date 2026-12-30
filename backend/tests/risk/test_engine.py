"""Tests for the risk manager's gates and accounting."""

from decimal import Decimal

import pytest

from arbiter.config.schema import RiskConfig
from arbiter.core.clock import SimulatedClock
from arbiter.core.enums import ExecutionStatus, OpportunityStatus, Side, StrategyKind, VenueState
from arbiter.core.models import CostBreakdown, ExecutionReport, Leg, Opportunity
from arbiter.risk.engine import RiskManager


class Health:
    """Minimal venue health fake."""

    state_value = VenueState.HEALTHY

    def state(self, venue: str) -> VenueState:
        return self.state_value

    def latency_ms(self, venue: str) -> float | None:
        return 1.0

    def quality(self, venue: str) -> float:
        return 1.0


class Fx:
    """Minimal FX fake."""

    depegged = False

    def rate(self, from_ccy: str, to_ccy: str) -> Decimal | None:
        return Decimal(1)

    def convert(self, amount: Decimal, from_ccy: str, to_ccy: str) -> Decimal | None:
        return amount

    def is_depegged(self, asset: str) -> bool:
        return self.depegged and asset == "USDT"


def make_opportunity(now_ns: int, **changes: object) -> Opportunity:
    """Build a small BTC/USDT opportunity."""
    values: dict[str, object] = {
        "id": "opp-1",
        "key": "key",
        "strategy": StrategyKind.CROSS_VENUE,
        "status": OpportunityStatus.DETECTED,
        "legs": (
            Leg(
                venue="venue-a",
                symbol="BTCUSDT",
                side=Side.BUY,
                qty=Decimal("1"),
                price=Decimal("10"),
                limit_price=Decimal("10"),
                quote="USDT",
            ),
        ),
        "ccy": "USD",
        "notional": Decimal("100"),
        "costs": CostBreakdown(gross=Decimal("2")),
        "net_profit": Decimal("2"),
        "net_profit_bps": Decimal("20"),
        "confidence": 0.9,
        "detected_ns": now_ns,
        "data_ts_ns": now_ns,
    }
    values.update(changes)
    return Opportunity(**values)  # type: ignore[arg-type]


def manager(now_ns: int, **config: object) -> tuple[RiskManager, Health, Fx, SimulatedClock]:
    """Create manager with deterministic dependencies."""
    clock = SimulatedClock(now_ns)
    health, fx = Health(), Fx()
    return RiskManager(RiskConfig(**config), clock, health, fx, "USD"), health, fx, clock


def report(now_ns: int, status: ExecutionStatus, pnl: str = "0", notes: tuple[str, ...] = ()) -> ExecutionReport:
    """Build a simple execution result."""
    return ExecutionReport(
        opportunity_id="opp-1",
        strategy=StrategyKind.CROSS_VENUE,
        status=status,
        legs=(),
        fills=(),
        ccy="USD",
        expected_net=Decimal("0"),
        realized_net=Decimal(pnl),
        started_ns=now_ns,
        finished_ns=now_ns,
        notes=notes,
    )


def test_all_checks_pass_and_oversize_trade_is_scaled() -> None:
    """Every gate passes and notional is safely rounded down."""
    now = 1_700_000_000_000_000_000
    risk, *_ = manager(now, max_notional_per_trade=Decimal("30"))
    decision = risk.check(make_opportunity(now), now)
    assert decision.approved
    assert all(decision.checks.values())
    assert decision.scale == Decimal("0.3000")


@pytest.mark.parametrize(
    ("check", "config", "changes"),
    [
        ("kill_switch", {}, {}),
        ("data_age", {"max_data_age_ms": 5}, {"data_ts_ns": 1}),
        ("confidence", {"min_confidence": 0.95}, {}),
        ("venue_health", {}, {}),
        ("circuit_breaker", {"circuit_breaker_failures": 1}, {}),
        ("venue_exposure", {"max_exposure_per_venue": Decimal("50")}, {}),
        ("asset_exposure", {"max_exposure_per_asset": Decimal("50")}, {}),
        ("open_positions", {"max_open_positions": 0}, {}),
        ("daily_loss", {"daily_loss_limit": Decimal("1")}, {}),
        ("drawdown", {"max_drawdown": Decimal("1")}, {}),
        ("depeg", {}, {}),
    ],
)
def test_each_guard_rejects_unsafe_conditions(
    check: str, config: dict[str, object], changes: dict[str, object]
) -> None:
    """Each safety guard rejects its unsafe condition."""
    now = 1_700_000_000_000_000_000
    risk, health, fx, _ = manager(now, **config)
    if check == "kill_switch":
        risk.engage_kill_switch("manual")
    if check == "venue_health":
        health.state_value = VenueState.DEGRADED
    if check == "circuit_breaker":
        risk._record_failure("venue-a", now)
    if check == "daily_loss":
        risk._daily_pnl[risk._utc_day(now)] = Decimal("-1")
    if check == "drawdown":
        risk._drawdown = Decimal("1")
    if check == "depeg":
        fx.depegged = True
    decision = risk.check(make_opportunity(now, **changes), now)
    assert not decision.checks[check]
    assert decision.reasons
    assert not decision.approved


def test_breaker_opens_and_closes_after_cooldown() -> None:
    """Failure threshold opens breaker and injected time closes it."""
    now = 1_700_000_000_000_000_000
    risk, _, _, clock = manager(now, circuit_breaker_failures=2, circuit_breaker_cooldown_s=10)
    risk._record_failure("venue-a", now)
    risk._record_failure("venue-a", now)
    assert risk.snapshot()["breakers"][0]["open"] is True
    clock.advance_to(now + 10_000_000_000)
    assert risk.snapshot()["breakers"] == []


def test_auto_kill_switch_and_utc_day_rollover() -> None:
    """Daily losses engage kill switch and daily accounting rolls at midnight."""
    midnight = 1_704_153_600_000_000_000
    risk, _, _, clock = manager(midnight, daily_loss_limit=Decimal("5"))
    risk.check(make_opportunity(midnight), midnight)
    risk.on_execution(report(midnight, ExecutionStatus.FAILED, "-5"))
    assert risk.kill_switch_engaged
    assert risk.snapshot()["usage"]["daily_pnl"] == "-5"
    clock.advance_to(midnight + 86_400_000_000_000)
    assert risk.snapshot()["usage"]["daily_pnl"] == "0"


def test_held_position_is_released_when_flat() -> None:
    """Held trades reserve exposure and a later flat report releases it."""
    now = 1_700_000_000_000_000_000
    risk, *_ = manager(now)
    risk.check(make_opportunity(now), now)
    risk.on_execution(report(now, ExecutionStatus.LEG_RISK_HELD, notes=("leg_risk_held",)))
    assert risk.snapshot()["usage"]["open_positions"] == 1
    risk.on_execution(report(now, ExecutionStatus.COMPLETED))
    assert risk.snapshot()["usage"]["open_positions"] == 0
