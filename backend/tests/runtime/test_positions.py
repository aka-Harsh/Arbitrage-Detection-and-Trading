"""Position manager: funding accrual, exits and rebalancing."""

from __future__ import annotations

import asyncio
from decimal import Decimal

from arbiter.config.loader import load_config
from arbiter.core.clock import NS_PER_SECOND, SimulatedClock
from arbiter.core.enums import (
    ExecutionStatus,
    InstrumentKind,
    LiquidityRole,
    OpportunityStatus,
    Side,
    StrategyKind,
)
from arbiter.core.ids import IdGenerator
from arbiter.core.models import (
    CostBreakdown,
    ExecutionReport,
    Fill,
    FundingUpdate,
    Instrument,
    Leg,
    Opportunity,
)
from arbiter.ledger.portfolio import PaperPortfolio
from arbiter.runtime.positions import PositionManager
from tests.conftest import T0, make_book, make_instrument

PERP = make_instrument("perpv", "BTCUSDT", kind=InstrumentKind.PERPETUAL, settle="USDT")


class _Books:
    def __init__(self) -> None:
        self.book = make_book("perpv", "BTCUSDT", bids=[("100", "10")], asks=[("101", "10")])

    def get(self, venue: str, symbol: str):  # type: ignore[no-untyped-def]
        return self.book

    def age_ms(self, venue: str, symbol: str, now_ns: int) -> float:
        return 0.0

    def is_fresh(self, venue: str, symbol: str, now_ns: int) -> bool:
        return True


class _Instruments:
    def get(self, venue: str, symbol: str) -> Instrument:
        return PERP


class _Execution:
    def __init__(self) -> None:
        self.calls: list[Opportunity] = []

    async def execute(self, opportunity: Opportunity, scale: Decimal) -> ExecutionReport:
        self.calls.append(opportunity)
        return _report(opportunity, ExecutionStatus.COMPLETED, ())


class _Risk:
    def __init__(self) -> None:
        self.reports: list[ExecutionReport] = []

    def on_execution(self, report: ExecutionReport) -> None:
        self.reports.append(report)


def _report(opp: Opportunity, status: ExecutionStatus, fills: tuple[Fill, ...]) -> ExecutionReport:
    return ExecutionReport(
        opportunity_id=opp.id,
        strategy=opp.strategy,
        status=status,
        legs=(),
        fills=fills,
        ccy="USD",
        expected_net=Decimal(0),
        realized_net=Decimal(0),
        started_ns=T0,
        finished_ns=T0,
    )


def _manager(clock: SimulatedClock) -> tuple[PositionManager, PaperPortfolio, _Execution]:
    config = load_config(overrides={"execution": {"default_balances": {"USDT": "10000", "BTC": "1"}}})
    portfolio = PaperPortfolio(config.execution, ["perpv", "spotv"], clock=clock)
    execution = _Execution()
    manager = PositionManager(
        config=config,
        portfolio=portfolio,
        books=_Books(),
        instruments=_Instruments(),  # type: ignore[arg-type]
        execution=execution,
        risk=_Risk(),  # type: ignore[arg-type]
        clock=clock,
        ids=IdGenerator(1),
        venues=["perpv", "spotv"],
        transfer_delay_s=60,
    )
    return manager, portfolio, execution


def _funding_opp() -> Opportunity:
    leg = Leg(
        venue="perpv",
        symbol="BTCUSDT",
        side=Side.SELL,
        qty=Decimal(1),
        price=Decimal(100),
        limit_price=Decimal(99),
        quote="USDT",
    )
    return Opportunity(
        id="opp_f",
        key="funding:x",
        strategy=StrategyKind.FUNDING,
        status=OpportunityStatus.EXECUTING,
        legs=(leg,),
        ccy="USD",
        notional=Decimal(100),
        costs=CostBreakdown(gross=Decimal(1)),
        net_profit=Decimal(1),
        net_profit_bps=Decimal(100),
        confidence=0.9,
        detected_ns=T0,
        data_ts_ns=T0,
        meta={"hold_hours": "1"},
    )


def _short_fill() -> Fill:
    return Fill(
        id="f1",
        opportunity_id="opp_f",
        leg_index=0,
        venue="perpv",
        symbol="BTCUSDT",
        side=Side.SELL,
        qty=Decimal(1),
        price=Decimal(100),
        fee=Decimal(0),
        fee_ccy="USDT",
        liquidity=LiquidityRole.TAKER,
        ts_ns=T0,
    )


def _funding(rate: str, next_ns: int) -> FundingUpdate:
    return FundingUpdate(
        venue="perpv",
        symbol="BTCUSDT",
        rate=Decimal(rate),
        interval_s=3600,
        recv_ts_ns=T0,
        next_funding_ns=next_ns,
        mark_price=Decimal(100),
    )


def test_funding_is_booked_once_when_the_funding_time_passes() -> None:
    clock = SimulatedClock(T0)
    manager, portfolio, _ = _manager(clock)
    portfolio.apply_fill(_short_fill(), PERP)
    before = portfolio.available("perpv", "USDT")
    manager.on_funding(_funding("0.001", T0 + 3600 * NS_PER_SECOND))
    assert portfolio.available("perpv", "USDT") == before
    rolled = _funding("0.002", T0 + 7200 * NS_PER_SECOND)
    manager.on_funding(rolled)
    manager.on_funding(rolled)
    # Short 1 BTC at mark 100 receives 0.1% of 100 exactly once.
    assert portfolio.available("perpv", "USDT") == before + Decimal("0.1")
    assert portfolio.reconcile() == []


async def test_funding_position_is_closed_after_its_holding_period() -> None:
    clock = SimulatedClock(T0)
    manager, _portfolio, execution = _manager(clock)
    opp = _funding_opp()
    manager.on_execution(opp, _report(opp, ExecutionStatus.COMPLETED, (_short_fill(),)))
    assert "opp_f" in manager.held
    manager.check_exits()
    assert execution.calls == []
    clock.advance_to(T0 + 3601 * NS_PER_SECOND)
    manager.check_exits()
    for task in list(manager._tasks):
        await task
    (exit_opp,) = execution.calls
    assert exit_opp.legs[0].side is Side.BUY
    assert exit_opp.legs[0].qty == Decimal(1)
    assert "opp_f" not in manager.held


async def test_rebalance_moves_inventory_to_drained_venue() -> None:
    clock = SimulatedClock(T0)
    manager, portfolio, _ = _manager(clock)
    assert portfolio.start_transfer("seed", "spotv", "perpv", "BTC", Decimal("0.9"))
    assert portfolio.complete_transfer("seed")
    manager.rebalance()
    assert portfolio.available("spotv", "BTC") == Decimal("0.1")
    await asyncio.sleep(0)  # let the transfer task start waiting on the clock
    clock.advance_to(T0 + 61 * NS_PER_SECOND)
    for task in list(manager._tasks):
        await task
    assert portfolio.available("spotv", "BTC") == Decimal(1)
    assert portfolio.reconcile() == []
