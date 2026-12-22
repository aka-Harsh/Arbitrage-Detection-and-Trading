"""Interfaces between the platform's modules.

Each module depends on these protocols, never on another module's concrete
classes. That keeps modules independently testable with simple fakes and lets
them be built in parallel. The runtime in ``arbiter.app`` wires the concrete
implementations together.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from arbiter.core.enums import InstrumentKind, LiquidityRole, VenueState
from arbiter.core.models import (
    BookUpdate,
    EventGroup,
    ExecutionReport,
    Fill,
    Instrument,
    Opportunity,
    RiskDecision,
)


@runtime_checkable
class BookView(Protocol):
    """Read access to the latest validated book of every instrument."""

    def get(self, venue: str, symbol: str) -> BookUpdate | None: ...

    def age_ms(self, venue: str, symbol: str, now_ns: int) -> float | None:
        """Milliseconds since the book was received, or None if unknown."""
        ...

    def is_fresh(self, venue: str, symbol: str, now_ns: int) -> bool:
        """True when the book exists and is younger than the venue's freshness threshold."""
        ...


@runtime_checkable
class InstrumentDirectory(Protocol):
    def get(self, venue: str, symbol: str) -> Instrument | None: ...

    def venue_instruments(self, venue: str) -> list[Instrument]: ...

    def by_base(self, base: str, kind: InstrumentKind | None = None) -> list[Instrument]:
        """Every instrument across venues with this canonical base asset."""
        ...

    def by_event(self, event_key: str) -> list[Instrument]:
        """Every outcome instrument across venues mapped to this canonical event."""
        ...

    def all(self) -> Iterable[Instrument]: ...


@runtime_checkable
class EventMapping(Protocol):
    """Cross-venue matches of outcome events (prediction markets, sports)."""

    def approved_groups(self) -> list[EventGroup]: ...

    def group_for(self, event_key: str) -> EventGroup | None:
        """The approved group containing this venue event, if any."""
        ...


@runtime_checkable
class FeeModel(Protocol):
    def rate(self, instrument: Instrument, role: LiquidityRole = LiquidityRole.TAKER) -> Decimal:
        """Fee as a fraction of notional for a trade."""
        ...

    def trade_fee(
        self,
        instrument: Instrument,
        qty: Decimal,
        price: Decimal,
        role: LiquidityRole = LiquidityRole.TAKER,
    ) -> Decimal:
        """Fee for a trade in the instrument's quote currency. Handles venue-specific formulas."""
        ...

    def settlement_fee(self, instrument: Instrument, payout: Decimal, cost: Decimal) -> Decimal:
        """Fee charged on winnings when an outcome contract settles, in quote currency."""
        ...

    def withdrawal_fee(self, venue: str, asset: str) -> Decimal | None: ...


@runtime_checkable
class FxConverter(Protocol):
    def rate(self, from_ccy: str, to_ccy: str) -> Decimal | None:
        """Units of ``to_ccy`` per one ``from_ccy``, or None when unknown or stale."""
        ...

    def convert(self, amount: Decimal, from_ccy: str, to_ccy: str) -> Decimal | None: ...

    def is_depegged(self, asset: str) -> bool:
        """True when a stablecoin trades away from its peg beyond the configured threshold."""
        ...


@runtime_checkable
class VenueHealth(Protocol):
    def state(self, venue: str) -> VenueState: ...

    def latency_ms(self, venue: str) -> float | None:
        """Recent median feed latency, exchange timestamp to local receive."""
        ...

    def quality(self, venue: str) -> float:
        """Rolling data quality score between 0 and 1."""
        ...


@runtime_checkable
class BalanceView(Protocol):
    def available(self, venue: str, asset: str) -> Decimal:
        """Free balance that is not reserved or in transit."""
        ...


@runtime_checkable
class Portfolio(BalanceView, Protocol):
    """Virtual balances backed by the double-entry ledger."""

    def reserve(self, reservation_id: str, venue: str, asset: str, amount: Decimal) -> bool:
        """Lock funds for a pending trade. Returns False when not enough is available."""
        ...

    def release(self, reservation_id: str) -> None:
        """Release every amount still reserved under ``reservation_id``."""
        ...

    def apply_fill(self, fill: Fill, instrument: Instrument) -> None:
        """Book a fill: move base and quote balances and charge the fee. Idempotent by fill id."""
        ...

    def balances(self) -> Mapping[str, Mapping[str, Decimal]]:
        """Total balance per venue per asset, including reserved funds."""
        ...

    def equity(self, ccy: str, fx: FxConverter) -> Decimal | None: ...

    def reconcile(self) -> list[str]:
        """Return descriptions of any ledger inconsistencies. Empty means healthy."""
        ...


@runtime_checkable
class RiskEngine(Protocol):
    def check(self, opportunity: Opportunity, now_ns: int) -> RiskDecision: ...

    def on_execution(self, report: ExecutionReport) -> None:
        """Update exposure, profit and loss, and circuit breakers after a trade."""
        ...

    @property
    def kill_switch_engaged(self) -> bool: ...

    def engage_kill_switch(self, reason: str) -> None: ...

    def release_kill_switch(self) -> None: ...

    def snapshot(self) -> dict[str, Any]:
        """Limits, current usage and breaker states for the dashboard."""
        ...


@runtime_checkable
class ExecutionEngine(Protocol):
    async def execute(self, opportunity: Opportunity, scale: Decimal) -> ExecutionReport:
        """Simulate executing every leg, scaled by ``scale``, and return what happened."""
        ...
