"""Lifecycle of positions after the opening trade.

* **Funding accrual**: when a perpetual's funding time passes, the payment at
  the rate that was in force is booked on any open position. Each payment has
  a stable id so it can never be booked twice.
* **Marks**: open perpetual positions are marked to the latest book mid so
  equity can always be valued, even for assets with no spot market.
* **Exits**: funding trades are closed when their planned holding period ends
  or the funding spread turns against them.
* **Rebalancing**: cross-venue arbitrage drains inventory on one venue and
  piles it up on another. Crypto inventory is moved back with a realistic
  transfer delay and withdrawal fee, during which the funds are unavailable.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import structlog

from arbiter.config.schema import AppConfig
from arbiter.contracts import BookView, ExecutionEngine, InstrumentDirectory, RiskEngine
from arbiter.core.clock import NS_PER_SECOND, Clock
from arbiter.core.enums import ExecutionStatus, OpportunityStatus, Side, StrategyKind
from arbiter.core.ids import IdGenerator
from arbiter.core.models import CostBreakdown, ExecutionReport, FundingUpdate, Leg, Opportunity
from arbiter.ledger.portfolio import PaperPortfolio
from arbiter.mapping.assets import is_fiat

log = structlog.get_logger(__name__)

ZERO = Decimal(0)
EXIT_SLIPPAGE = Decimal("0.02")
"""Exit orders accept up to 2% slippage: getting flat matters more than price."""


@dataclass
class HeldPosition:
    opportunity_id: str
    legs: list[tuple[str, str, Side, Decimal]]
    """(venue, symbol, side, net filled quantity) of the opening trade."""
    opened_ns: int
    hold_ns: int
    ccy: str


class PositionManager:
    def __init__(
        self,
        *,
        config: AppConfig,
        portfolio: PaperPortfolio,
        books: BookView,
        instruments: InstrumentDirectory,
        execution: ExecutionEngine,
        risk: RiskEngine,
        clock: Clock,
        ids: IdGenerator,
        venues: list[str],
        transfer_delay_s: float = 600.0,
        rebalance_low: Decimal = Decimal("0.3"),
        rebalance_high: Decimal = Decimal("1.3"),
    ) -> None:
        self.config = config
        self.portfolio = portfolio
        self.books = books
        self.instruments = instruments
        self.execution = execution
        self.risk = risk
        self.clock = clock
        self.ids = ids
        self.venues = venues
        self.transfer_delay_s = transfer_delay_s
        self.rebalance_low = rebalance_low
        self.rebalance_high = rebalance_high
        self.held: dict[str, HeldPosition] = {}
        self._funding: dict[tuple[str, str], FundingUpdate] = {}
        self._closing: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self.stats: dict[str, int] = defaultdict(int)

    # -- funding ----------------------------------------------------------------

    def on_funding(self, update: FundingUpdate) -> None:
        key = (update.venue, update.symbol)
        previous = self._funding.get(key)
        self._funding[key] = update
        if update.mark_price is not None and update.mark_price > ZERO:
            self.portfolio.set_mark(update.venue, update.symbol, update.mark_price)
        if previous is None or previous.next_funding_ns is None or update.next_funding_ns is None:
            return
        if update.next_funding_ns <= previous.next_funding_ns:
            return
        # The funding time in `previous` has passed: book it at the rate then in force.
        position = self.portfolio.position(update.venue, update.symbol)
        if position is None or position.size == ZERO:
            return
        mark = update.mark_price or previous.mark_price or self._mid(update.venue, update.symbol)
        if mark is None or mark <= ZERO:
            return
        event_id = f"{update.venue}:{update.symbol}:{previous.next_funding_ns}"
        paid = self.portfolio.apply_funding(update.venue, update.symbol, previous.rate, mark, event_id=event_id)
        self.stats["funding_payments"] += 1
        log.info("funding_booked", venue=update.venue, symbol=update.symbol, rate=str(previous.rate), amount=str(paid))

    # -- opening trades ------------------------------------------------------------

    def on_execution(self, opportunity: Opportunity, report: ExecutionReport) -> None:
        """Remember funding trades so they can be closed later."""
        if opportunity.strategy is not StrategyKind.FUNDING or report.status is not ExecutionStatus.COMPLETED:
            return
        if opportunity.key.startswith("exit:"):
            return
        net: dict[tuple[str, str], Decimal] = defaultdict(lambda: ZERO)
        for fill in report.fills:
            signed = fill.qty if fill.side is Side.BUY else -fill.qty
            net[(fill.venue, fill.symbol)] += signed
        legs = [
            (venue, symbol, Side.BUY if qty > 0 else Side.SELL, abs(qty))
            for (venue, symbol), qty in net.items()
            if qty != ZERO
        ]
        if not legs:
            return
        hours = Decimal(opportunity.meta.get("hold_hours", "24"))
        self.held[opportunity.id] = HeldPosition(
            opportunity_id=opportunity.id,
            legs=legs,
            opened_ns=report.finished_ns,
            hold_ns=int(hours * 3600 * NS_PER_SECOND),
            ccy=report.ccy,
        )
        self.stats["positions_opened"] += 1

    # -- periodic work -----------------------------------------------------------

    async def run(self, interval_s: float = 15.0) -> None:
        while True:
            await self.clock.sleep(interval_s)
            try:
                self.refresh_marks()
                self.check_exits()
                self.rebalance()
            except Exception:
                log.exception("position_manager_failed")

    def refresh_marks(self) -> None:
        for position in self.portfolio.positions():
            if position.size == ZERO:
                continue
            mid = self._mid(position.venue, position.symbol)
            if mid is not None:
                self.portfolio.set_mark(position.venue, position.symbol, mid)

    def check_exits(self) -> None:
        now = self.clock.now_ns()
        for opp_id, held in list(self.held.items()):
            if opp_id in self._closing:
                continue
            reason = None
            if now - held.opened_ns >= held.hold_ns:
                reason = "holding period ended"
            elif self._funding_turned_adverse(held):
                reason = "funding turned adverse"
            if reason is not None:
                self._closing.add(opp_id)
                self._spawn(self._close(held, reason))

    def _funding_turned_adverse(self, held: HeldPosition) -> bool:
        """True when the position now pays more funding than it receives."""
        hourly = ZERO
        for venue, symbol, side, _ in held.legs:
            funding = self._funding.get((venue, symbol))
            if funding is None or funding.interval_s <= 0:
                continue
            per_hour = funding.rate * 3600 / funding.interval_s
            # Positive rates mean longs pay shorts.
            hourly += per_hour if side is Side.SELL else -per_hour
        return hourly < ZERO

    async def _close(self, held: HeldPosition, reason: str) -> None:
        legs: list[Leg] = []
        for venue, symbol, side, qty in held.legs:
            exit_side = side.opposite
            book = self.books.get(venue, symbol)
            instrument = self.instruments.get(venue, symbol)
            if book is None or instrument is None:
                continue
            top = book.best_bid if exit_side is Side.SELL else book.best_ask
            if top is None:
                continue
            price = top[0]
            limit = price * (1 - EXIT_SLIPPAGE) if exit_side is Side.SELL else price * (1 + EXIT_SLIPPAGE)
            legs.append(
                Leg(
                    venue=venue,
                    symbol=symbol,
                    side=exit_side,
                    qty=qty,
                    price=price,
                    limit_price=limit,
                    quote=instrument.quote,
                )
            )
        if len(legs) != len(held.legs):
            self._closing.discard(held.opportunity_id)
            log.warning("exit_deferred_no_books", correlation_id=held.opportunity_id)
            return
        now = self.clock.now_ns()
        exit_opp = Opportunity(
            id=self.ids.new("exit", now),
            key=f"exit:{held.opportunity_id}",
            strategy=StrategyKind.FUNDING,
            status=OpportunityStatus.APPROVED,
            legs=tuple(legs),
            ccy=held.ccy,
            notional=sum((leg.qty * leg.price for leg in legs), ZERO),
            costs=CostBreakdown(gross=ZERO),
            net_profit=ZERO,
            net_profit_bps=ZERO,
            confidence=1.0,
            detected_ns=now,
            data_ts_ns=now,
            reason=reason,
            meta={"closes": held.opportunity_id},
        )
        report = await self.execution.execute(exit_opp, Decimal(1))
        self.risk.on_execution(report)
        if report.status is ExecutionStatus.COMPLETED:
            self.held.pop(held.opportunity_id, None)
            self.stats["positions_closed"] += 1
            log.info("position_closed", correlation_id=held.opportunity_id, reason=reason)
        else:
            log.warning("position_close_incomplete", correlation_id=held.opportunity_id, status=report.status.value)
        self._closing.discard(held.opportunity_id)

    # -- inventory rebalancing ---------------------------------------------------

    def rebalance(self) -> None:
        """Move crypto inventory from over-stocked venues to drained ones."""
        balances = self.portfolio.balances()
        targets = self.config.execution.default_balances
        for asset, target in targets.items():
            if is_fiat(asset) or target <= ZERO:
                continue
            levels = {v: self.portfolio.available(v, asset) for v in self.venues if asset in balances.get(v, {})}
            if len(levels) < 2:
                continue
            for poor, amount in levels.items():
                if amount >= target * self.rebalance_low:
                    continue
                rich = max(levels, key=lambda v: levels[v])
                surplus = levels[rich] - target
                if rich == poor or levels[rich] < target * self.rebalance_high or surplus <= ZERO:
                    continue
                move = min(surplus, target - amount)
                fee = self.config.venue(rich).fees.withdrawal.get(asset, ZERO)
                transfer_id = self.ids.new("xfer", self.clock.now_ns())
                if self.portfolio.start_transfer(transfer_id, rich, poor, asset, move, fee):
                    levels[rich] -= move + fee
                    self.stats["transfers"] += 1
                    log.info("rebalance_started", asset=asset, source=rich, dest=poor, amount=str(move))
                    self._spawn(self._finish_transfer(transfer_id))

    async def _finish_transfer(self, transfer_id: str) -> None:
        await self.clock.sleep(self.transfer_delay_s)
        self.portfolio.complete_transfer(transfer_id)

    # -- helpers --------------------------------------------------------------------

    def _mid(self, venue: str, symbol: str) -> Decimal | None:
        book = self.books.get(venue, symbol)
        return book.mid if book is not None else None

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task: asyncio.Task[None] = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("position_task_failed", error=repr(task.exception()))


FundingHandler = Callable[[FundingUpdate], None]
