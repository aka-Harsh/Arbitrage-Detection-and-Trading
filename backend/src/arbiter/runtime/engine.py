"""The trading loop: market events to strategies, tracker, risk and execution.

Book updates arrive through a conflating subscription, so when strategies are
slower than the feeds they always evaluate the newest book per instrument
instead of falling behind. Each newly detected opportunity is risk-checked
exactly once; approved ones execute concurrently up to the configured limit.
Every decision is persisted and every outcome is fed back to the risk engine
and the tracker.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from decimal import Decimal

import structlog

from arbiter.bus.bus import EventBus
from arbiter.contracts import ExecutionEngine, RiskEngine
from arbiter.core.clock import Clock
from arbiter.core.enums import ExecutionStatus, OpportunityStatus
from arbiter.core.events import Topic
from arbiter.core.models import (
    BookUpdate,
    ExecutionReport,
    FundingUpdate,
    InstrumentUpdate,
    Opportunity,
    RiskDecision,
)
from arbiter.strategies.base import Strategy
from arbiter.strategies.tracker import OpportunityTracker

log = structlog.get_logger(__name__)

DecisionSink = Callable[[str, RiskDecision], Awaitable[None]]
ExecutionObserver = Callable[[Opportunity, ExecutionReport], None]


class TradingEngine:
    def __init__(
        self,
        *,
        bus: EventBus,
        clock: Clock,
        strategies: Sequence[Strategy],
        tracker: OpportunityTracker,
        risk: RiskEngine,
        execution: ExecutionEngine,
        max_concurrent_executions: int = 4,
        decision_sink: DecisionSink | None = None,
        execution_observers: Sequence[ExecutionObserver] = (),
        trading_enabled: bool = True,
    ) -> None:
        self.bus = bus
        self.clock = clock
        self.strategies = list(strategies)
        self.tracker = tracker
        self.risk = risk
        self.execution = execution
        self.decision_sink = decision_sink
        self.execution_observers = list(execution_observers)
        self.trading_enabled = trading_enabled
        self._slots = asyncio.Semaphore(max(1, max_concurrent_executions))
        self._handled: set[str] = set()
        self._decisions: dict[str, RiskDecision] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._runners: list[asyncio.Task[None]] = []
        self._decision_queue: asyncio.Queue[tuple[str, RiskDecision]] = asyncio.Queue(maxsize=50_000)
        self.stats: dict[str, int] = {
            "evaluations": 0,
            "strategy_errors": 0,
            "risk_approved": 0,
            "risk_rejected": 0,
            "executions": 0,
            "execution_errors": 0,
        }

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        books = self.bus.subscribe(Topic.BOOK, "engine.books", conflate=lambda b: b.key, maxsize=50_000)
        funding = self.bus.subscribe(Topic.FUNDING, "engine.funding", conflate=lambda f: (f.venue, f.symbol))
        instruments = self.bus.subscribe(Topic.INSTRUMENTS, "engine.instruments")
        self._runners = [
            asyncio.create_task(self._loop(books, self.on_book), name="engine.books"),
            asyncio.create_task(self._loop(funding, self.on_funding), name="engine.funding"),
            asyncio.create_task(self._loop(instruments, self.on_instruments), name="engine.instruments"),
            asyncio.create_task(self._timer(), name="engine.timer"),
            asyncio.create_task(self._decision_writer(), name="engine.decisions"),
        ]

    async def stop(self) -> None:
        for task in self._runners:
            task.cancel()
        await asyncio.gather(*self._runners, return_exceptions=True)
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=10)

    async def _loop(self, sub: object, handler: Callable[[object], None]) -> None:
        get = sub.get  # type: ignore[attr-defined]
        while True:
            event = await get()
            try:
                handler(event)
            except Exception:
                log.exception("engine_handler_failed")
            # Yield so execution tasks and the API get time between bursts.
            await asyncio.sleep(0)

    async def _timer(self) -> None:
        while True:
            await self.clock.sleep(1.0)
            now = self.clock.now_ns()
            self.tracker.on_timer(now)
            for strategy in self.strategies:
                try:
                    self._process(strategy, strategy.on_timer(now), None)
                except Exception:
                    self.stats["strategy_errors"] += 1
                    log.exception("strategy_timer_failed", strategy=strategy.name)

    # -- event handlers ----------------------------------------------------------

    def on_instruments(self, update: object) -> None:
        assert isinstance(update, InstrumentUpdate)
        for strategy in self.strategies:
            try:
                strategy.on_instruments(update)
            except Exception:
                self.stats["strategy_errors"] += 1
                log.exception("strategy_instruments_failed", strategy=strategy.name)

    def on_book(self, update: object) -> None:
        assert isinstance(update, BookUpdate)
        trigger = (update.venue, update.symbol)
        for strategy in self.strategies:
            self.stats["evaluations"] += 1
            try:
                candidates = strategy.on_book(update)
            except Exception:
                self.stats["strategy_errors"] += 1
                log.exception("strategy_failed", strategy=strategy.name, venue=update.venue, symbol=update.symbol)
                continue
            self._process(strategy, candidates, trigger)

    def on_funding(self, update: object) -> None:
        assert isinstance(update, FundingUpdate)
        trigger = (update.venue, update.symbol)
        for strategy in self.strategies:
            try:
                candidates = strategy.on_funding(update)
            except Exception:
                self.stats["strategy_errors"] += 1
                log.exception("strategy_funding_failed", strategy=strategy.name)
                continue
            self._process(strategy, candidates, trigger)

    # -- pipeline ---------------------------------------------------------------

    def _process(self, strategy: Strategy, candidates: list[Opportunity], trigger: tuple[str, str] | None) -> None:
        tracked = self.tracker.submit(candidates, kind=strategy.kind, trigger=trigger)
        for opp in tracked:
            if opp.status is OpportunityStatus.DETECTED and opp.id not in self._handled:
                self._handled.add(opp.id)
                self._decide(opp)
        if len(self._handled) > 200_000:
            self._handled.clear()

    def _decide(self, opp: Opportunity) -> None:
        now = self.clock.now_ns()
        decision = self.risk.check(opp, now)
        self._decisions[opp.id] = decision
        if len(self._decisions) > 20_000:
            self._decisions.pop(next(iter(self._decisions)))
        if self.decision_sink is not None:
            try:
                self._decision_queue.put_nowait((opp.id, decision))
            except asyncio.QueueFull:
                log.warning("decision_queue_full", correlation_id=opp.id)
        if not decision.approved:
            self.stats["risk_rejected"] += 1
            self.tracker.set_status(opp.id, OpportunityStatus.REJECTED, "; ".join(decision.reasons) or "risk")
            return
        self.stats["risk_approved"] += 1
        if not self.trading_enabled:
            # Detection-only mode: release the risk reservation without counting a failure.
            self.tracker.set_status(opp.id, OpportunityStatus.EXPIRED, "trading disabled: detection only")
            self.risk.on_execution(_not_executed(opp, now, "trading disabled", ExecutionStatus.COMPLETED))
            return
        self.tracker.set_status(opp.id, OpportunityStatus.APPROVED)
        self._spawn(self._execute(opp, decision.scale))

    async def _execute(self, opp: Opportunity, scale: Decimal) -> None:
        async with self._slots:
            self.tracker.set_status(opp.id, OpportunityStatus.EXECUTING)
            try:
                report = await self.execution.execute(opp, scale)
            except Exception as exc:
                self.stats["execution_errors"] += 1
                log.exception("execution_failed", correlation_id=opp.id)
                report = _not_executed(opp, self.clock.now_ns(), f"engine error: {type(exc).__name__}")
                self.bus.publish(Topic.EXECUTION, report)
            self.stats["executions"] += 1
            self.risk.on_execution(report)
            self.tracker.on_execution(report)
            for observer in self.execution_observers:
                try:
                    observer(opp, report)
                except Exception:
                    log.exception("execution_observer_failed")

    async def _decision_writer(self) -> None:
        """Persist risk decisions one at a time so they never contend for the database."""
        while True:
            opp_id, decision = await self._decision_queue.get()
            if self.decision_sink is None:
                continue
            for attempt in range(3):
                try:
                    await self.decision_sink(opp_id, decision)
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if attempt == 2:
                        log.warning("decision_persist_failed", correlation_id=opp_id, error=str(exc))
                    else:
                        await asyncio.sleep(0.2 * (attempt + 1))

    def decision_for(self, opportunity_id: str) -> RiskDecision | None:
        return self._decisions.get(opportunity_id)

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Future[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("engine_task_failed", error=repr(task.exception()))


def _not_executed(
    opp: Opportunity, now_ns: int, note: str, status: ExecutionStatus = ExecutionStatus.FAILED
) -> ExecutionReport:
    return ExecutionReport(
        opportunity_id=opp.id,
        strategy=opp.strategy,
        status=status,
        legs=(),
        fills=(),
        ccy=opp.ccy,
        expected_net=opp.net_profit,
        realized_net=Decimal(0),
        started_ns=now_ns,
        finished_ns=now_ns,
        notes=(note,),
    )
