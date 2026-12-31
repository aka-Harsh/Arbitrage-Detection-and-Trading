"""Backtesting helper: replay a recording through freshly built components.

``run_backtest`` creates a new bus and ``SimulatedClock``, lets the caller
attach components (strategies, execution, risk...) through a ``setup``
callable, replays market data and returns what those components produced. The
same recording and setup always give the same ``BacktestResult.fingerprint``.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Protocol

import structlog

from arbiter.bus.bus import WILDCARD, EventBus, consume
from arbiter.core.clock import SimulatedClock
from arbiter.core.events import encode_event
from arbiter.core.models import Alert, Event, ExecutionReport, Fill, Opportunity
from arbiter.core.numeric import ZERO
from arbiter.replay.engine import ReplayEngine, ReplayStats
from arbiter.storage.recorder import list_recordings

log = structlog.get_logger(__name__)


class Component(Protocol):
    """Anything with an async lifecycle, such as a strategy runner or the execution engine."""

    async def start(self) -> None:
        """Subscribe to the bus and begin work."""
        ...

    async def stop(self) -> None:
        """Stop and release resources."""
        ...


Setup = Callable[[EventBus, SimulatedClock], Sequence[Component]]
"""Builds the components under test. Called once with the run's own bus and clock."""


@dataclass
class BacktestResult:
    """Everything the components published during a replay, in publication order."""

    stats: ReplayStats
    opportunities: list[Opportunity] = field(default_factory=list)
    """Every opportunity event, including repeated updates of the same id."""
    executions: list[ExecutionReport] = field(default_factory=list)
    fills: list[Fill] = field(default_factory=list)
    alerts: list[Alert] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    """All non-market events, in the order they were published."""

    @property
    def latest_opportunities(self) -> dict[str, Opportunity]:
        """Final state of each opportunity id."""
        return {opp.id: opp for opp in self.opportunities}

    @property
    def realized_net(self) -> Decimal:
        """Sum of realised net profit over all execution reports."""
        return sum((r.realized_net for r in self.executions), ZERO)

    @property
    def fingerprint(self) -> str:
        """SHA-256 over the encoded events. Equal fingerprints mean identical output."""
        digest = hashlib.sha256()
        for event in self.events:
            digest.update(encode_event(event))
            digest.update(b"\n")
        return digest.hexdigest()


@dataclass(frozen=True)
class Comparison:
    """Difference between two backtest results, for example two parameter sets."""

    opportunity_delta: int
    execution_delta: int
    realized_net_delta: Decimal
    identical: bool


def compare(a: BacktestResult, b: BacktestResult) -> Comparison:
    """Compare ``b`` against ``a`` (deltas are ``b - a``)."""
    return Comparison(
        opportunity_delta=len(b.latest_opportunities) - len(a.latest_opportunities),
        execution_delta=len(b.executions) - len(a.executions),
        realized_net_delta=b.realized_net - a.realized_net,
        identical=a.fingerprint == b.fingerprint,
    )


async def run_backtest(
    data_dir: Path,
    setup: Setup,
    *,
    start_ns: int | None = None,
    end_ns: int | None = None,
    speed: float = 0.0,
    drain_s: float = 0.0,
) -> BacktestResult:
    """Replay ``[start_ns, end_ns)`` of the recordings under ``data_dir`` through ``setup``'s components.

    The collector subscribes before the components start, so nothing they
    publish is missed. Components are always stopped, even if the replay fails.
    """
    clock_start = start_ns
    if clock_start is None:
        files = list_recordings(data_dir)
        clock_start = files[0].start_ns if files else 0
    clock = SimulatedClock(start_ns=clock_start)
    bus = EventBus()
    result = BacktestResult(stats=ReplayStats())

    def collect(item: tuple[str, Event]) -> None:
        _, event = item
        if isinstance(event, Opportunity):
            result.opportunities.append(event)
        elif isinstance(event, ExecutionReport):
            result.executions.append(event)
        elif isinstance(event, Fill):
            result.fills.append(event)
        elif isinstance(event, Alert):
            result.alerts.append(event)
        else:
            return
        result.events.append(event)

    sub = bus.subscribe(WILDCARD, "backtest-collector", maxsize=10_000_000)
    collector = asyncio.get_running_loop().create_task(consume(sub, collect), name="backtest-collector")
    components = list(setup(bus, clock))
    started: list[Component] = []
    engine = ReplayEngine(bus, clock, data_dir, speed=speed, drain_s=drain_s)
    try:
        for component in components:
            await component.start()
            started.append(component)
        result.stats = await engine.run(start_ns, end_ns)
    finally:
        for component in reversed(started):
            try:
                await component.stop()
            except Exception:
                log.exception("backtest_component_stop_failed", component=type(component).__name__)
        # Let the collector see anything published during shutdown, then stop it.
        while len(sub):  # noqa: ASYNC110 - the bus queue has no drained event
            await asyncio.sleep(0)
        collector.cancel()
        await asyncio.gather(collector, return_exceptions=True)
        bus.close()
    return result


__all__ = ["BacktestResult", "Comparison", "Component", "Setup", "compare", "run_backtest"]
