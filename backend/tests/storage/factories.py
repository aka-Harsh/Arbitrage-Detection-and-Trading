"""Event builders shared by the storage and replay tests."""

from __future__ import annotations

from decimal import Decimal

from arbiter.core.enums import (
    ExecutionStatus,
    LegStatus,
    LiquidityRole,
    OpportunityStatus,
    Severity,
    Side,
    StrategyKind,
)
from arbiter.core.models import (
    Alert,
    CostBreakdown,
    ExecutionReport,
    Fill,
    Leg,
    LegResult,
    Opportunity,
)
from tests.conftest import T0


def make_opp(
    opp_id: str = "opp1",
    *,
    status: OpportunityStatus = OpportunityStatus.DETECTED,
    strategy: StrategyKind = StrategyKind.CROSS_VENUE,
    venues: tuple[str, str] = ("alpha", "beta"),
    detected_ns: int = T0,
    updated_ns: int = 0,
    net: str = "1.5",
) -> Opportunity:
    legs = tuple(
        Leg(
            venue=v,
            symbol="BTCUSDT",
            side=Side.BUY if i == 0 else Side.SELL,
            qty=Decimal("0.1"),
            price=Decimal("100.123456789"),
            limit_price=Decimal("101"),
            quote="USDT",
        )
        for i, v in enumerate(venues)
    )
    return Opportunity(
        id=opp_id,
        key=f"{strategy}:BTC:{venues[0]}>{venues[1]}",
        strategy=strategy,
        status=status,
        legs=legs,
        ccy="USD",
        notional=Decimal("1000"),
        costs=CostBreakdown(gross=Decimal("4"), fees=Decimal("2"), latency_penalty=Decimal("0.5")),
        net_profit=Decimal(net),
        net_profit_bps=Decimal("15"),
        confidence=0.9,
        detected_ns=detected_ns,
        data_ts_ns=detected_ns - 1000,
        updated_ns=updated_ns,
    )


def make_fill(
    fill_id: str = "f1",
    opp_id: str = "opp1",
    *,
    venue: str = "alpha",
    qty: str = "0.1",
    price: str = "100",
    ts: int = T0,
    leg: int = 0,
) -> Fill:
    return Fill(
        id=fill_id,
        opportunity_id=opp_id,
        leg_index=leg,
        venue=venue,
        symbol="BTCUSDT",
        side=Side.BUY,
        qty=Decimal(qty),
        price=Decimal(price),
        fee=Decimal("0.01"),
        fee_ccy="USDT",
        liquidity=LiquidityRole.TAKER,
        ts_ns=ts,
    )


def make_report(
    opp_id: str = "opp1",
    *,
    strategy: StrategyKind = StrategyKind.CROSS_VENUE,
    status: ExecutionStatus = ExecutionStatus.COMPLETED,
    realized: str = "1.0",
    finished_ns: int = T0 + 1000,
    fills: tuple[Fill, ...] = (),
) -> ExecutionReport:
    return ExecutionReport(
        opportunity_id=opp_id,
        strategy=strategy,
        status=status,
        legs=(
            LegResult(
                leg_index=0,
                status=LegStatus.FILLED,
                requested_qty=Decimal("0.1"),
                filled_qty=Decimal("0.1"),
                avg_price=Decimal("100"),
            ),
        ),
        fills=fills,
        ccy="USD",
        expected_net=Decimal("1.5"),
        realized_net=Decimal(realized),
        started_ns=finished_ns - 500,
        finished_ns=finished_ns,
    )


def make_alert(code: str = "venue_stale", ts: int = T0, severity: Severity = Severity.WARNING) -> Alert:
    return Alert(severity=severity, code=code, message="stale", ts_ns=ts, venue="alpha")
