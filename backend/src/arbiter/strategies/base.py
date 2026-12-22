"""Strategy plugin interface.

A strategy reacts to market events and returns candidate opportunities. It
does not deduplicate, check risk or execute: the opportunity tracker and the
engine do that. Strategies must be pure functions of the context so they
replay deterministically.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from arbiter.config.schema import StrategyConfig
from arbiter.contracts import (
    BalanceView,
    BookView,
    EventMapping,
    FeeModel,
    FxConverter,
    InstrumentDirectory,
    VenueHealth,
)
from arbiter.core.clock import Clock
from arbiter.core.enums import StrategyKind
from arbiter.core.ids import IdGenerator
from arbiter.core.models import BookUpdate, FundingUpdate, InstrumentUpdate, Opportunity


@dataclass
class StrategyContext:
    books: BookView
    instruments: InstrumentDirectory
    fees: FeeModel
    fx: FxConverter
    balances: BalanceView
    health: VenueHealth
    clock: Clock
    ids: IdGenerator
    config: StrategyConfig
    report_ccy: str
    latency_ms: dict[str, float] | None = None
    """Configured simulated latency per venue, used for the latency penalty."""
    events: EventMapping | None = None
    """Cross-venue event matches, needed by the complete-set strategy."""


class Strategy:
    kind: ClassVar[StrategyKind]
    name: ClassVar[str]

    def __init__(self, ctx: StrategyContext) -> None:
        self.ctx = ctx

    def on_instruments(self, update: InstrumentUpdate) -> None:
        """Rebuild any indexes that depend on the instrument list."""

    def on_book(self, update: BookUpdate) -> list[Opportunity]:
        return []

    def on_funding(self, update: FundingUpdate) -> list[Opportunity]:
        return []

    def on_timer(self, now_ns: int) -> list[Opportunity]:
        """Called about once per second for strategies that re-evaluate on a schedule."""
        return []
