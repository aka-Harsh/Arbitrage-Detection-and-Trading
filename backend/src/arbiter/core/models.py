"""Domain models and events.

All models are immutable ``msgspec.Struct`` types so they are fast to create,
safe to share between tasks and trivially serialisable for recording and
replay. Monetary values and quantities are always ``Decimal``. Timestamps are
Unix nanoseconds (UTC) and end in ``_ns``.

Events carry a ``type`` tag when encoded, which lets the recorder write one
mixed stream and the replay engine decode it back into the right classes.
"""

from __future__ import annotations

from decimal import Decimal

import msgspec

from arbiter.core.enums import (
    AssetClass,
    ExecutionStatus,
    InstrumentKind,
    LegStatus,
    LiquidityRole,
    OpportunityStatus,
    Severity,
    Side,
    StrategyKind,
    VenueState,
)
from arbiter.core.numeric import ONE, ZERO

PriceLevel = tuple[Decimal, Decimal]
"""(price, size). Size is in the instrument's quantity unit."""


# ---------------------------------------------------------------------------
# Reference data
# ---------------------------------------------------------------------------


class Instrument(msgspec.Struct, frozen=True, kw_only=True):
    """A tradable thing on one venue.

    ``symbol`` is the venue's own identifier. ``base`` and ``quote`` use
    canonical asset codes (``BTC`` not ``XBT``), so the same asset matches
    across venues. For outcome contracts ``base`` is ``"OUTCOME"`` and the
    canonical identity comes from ``event_key`` and ``outcome_key``.
    """

    venue: str
    symbol: str
    kind: InstrumentKind
    asset_class: AssetClass
    base: str
    quote: str
    settle: str | None = None
    tick_size: Decimal = ZERO
    lot_size: Decimal = ZERO
    min_qty: Decimal = ZERO
    min_notional: Decimal = ZERO
    contract_size: Decimal = ONE
    is_inverse: bool = False
    expiry_ns: int | None = None
    event_key: str | None = None
    outcome_key: str | None = None
    display_name: str | None = None
    active: bool = True
    tags: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        """Globally unique id, for example ``binance:BTCUSDT``."""
        return f"{self.venue}:{self.symbol}"

    @property
    def pair(self) -> str:
        """Canonical pair, for example ``BTC/USDT``."""
        return f"{self.base}/{self.quote}"


class EventLink(msgspec.Struct, frozen=True, kw_only=True):
    """One venue's listing of a canonical event.

    ``outcome_map`` maps the venue's ``outcome_key`` values to canonical
    outcome names, for example ``{"YES": "YES", "NO": "NO"}`` or
    ``{"Arsenal": "HOME", "Draw": "DRAW", "Chelsea": "AWAY"}``.
    """

    venue: str
    event_key: str
    outcome_map: dict[str, str]


class EventGroup(msgspec.Struct, frozen=True, kw_only=True):
    """The same real-world event listed on several venues.

    ``outcomes`` is the complete, mutually exclusive set of canonical
    outcomes. Buying every outcome once guarantees exactly one payout.
    """

    canonical_event: str
    title: str
    outcomes: tuple[str, ...]
    links: tuple[EventLink, ...]
    confidence: float
    status: str = "pending"
    """``pending``, ``approved`` or ``rejected``. Only approved groups are traded."""
    warnings: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Market data events
# ---------------------------------------------------------------------------


class InstrumentUpdate(msgspec.Struct, frozen=True, kw_only=True, tag="instruments"):
    """Full instrument list for a venue. Replaces any previous list."""

    venue: str
    instruments: tuple[Instrument, ...]
    ts_ns: int


class BookUpdate(msgspec.Struct, frozen=True, kw_only=True, tag="book"):
    """Top-of-book depth snapshot after a validated update.

    Bids are sorted best (highest) first and asks best (lowest) first. A
    connector only publishes a book that passed its integrity checks.
    """

    venue: str
    symbol: str
    bids: tuple[PriceLevel, ...]
    asks: tuple[PriceLevel, ...]
    recv_ts_ns: int
    exchange_ts_ns: int | None = None
    seq: int | None = None

    @property
    def best_bid(self) -> PriceLevel | None:
        return self.bids[0] if self.bids else None

    @property
    def best_ask(self) -> PriceLevel | None:
        return self.asks[0] if self.asks else None

    @property
    def mid(self) -> Decimal | None:
        if not self.bids or not self.asks:
            return None
        return (self.bids[0][0] + self.asks[0][0]) / 2

    @property
    def key(self) -> str:
        return f"{self.venue}:{self.symbol}"


class TradeTick(msgspec.Struct, frozen=True, kw_only=True, tag="trade"):
    venue: str
    symbol: str
    price: Decimal
    size: Decimal
    side: Side | None
    recv_ts_ns: int
    exchange_ts_ns: int | None = None


class FundingUpdate(msgspec.Struct, frozen=True, kw_only=True, tag="funding"):
    """Funding state of a perpetual contract.

    ``rate`` is the rate charged per funding interval as a fraction, so
    0.0001 means 0.01%. Positive means longs pay shorts.
    """

    venue: str
    symbol: str
    rate: Decimal
    interval_s: int
    recv_ts_ns: int
    next_funding_ns: int | None = None
    predicted_rate: Decimal | None = None
    mark_price: Decimal | None = None
    index_price: Decimal | None = None


class VenueStatusUpdate(msgspec.Struct, frozen=True, kw_only=True, tag="venue_status"):
    venue: str
    state: VenueState
    ts_ns: int
    reason: str | None = None


# ---------------------------------------------------------------------------
# Opportunities
# ---------------------------------------------------------------------------


class Leg(msgspec.Struct, frozen=True, kw_only=True):
    """One trade inside an opportunity.

    ``price`` is the expected average fill price after walking the book.
    ``limit_price`` is the worst price the leg may fill at.
    """

    venue: str
    symbol: str
    side: Side
    qty: Decimal
    price: Decimal
    limit_price: Decimal
    quote: str
    fee_rate: Decimal = ZERO


class CostBreakdown(msgspec.Struct, frozen=True, kw_only=True):
    """Every cost that turns gross edge into net profit, in the report currency."""

    gross: Decimal
    fees: Decimal = ZERO
    conversion: Decimal = ZERO
    latency_penalty: Decimal = ZERO
    transfer: Decimal = ZERO
    funding: Decimal = ZERO
    other: Decimal = ZERO

    @property
    def total_costs(self) -> Decimal:
        return self.fees + self.conversion + self.latency_penalty + self.transfer + self.funding + self.other

    @property
    def net(self) -> Decimal:
        return self.gross - self.total_costs


class Opportunity(msgspec.Struct, frozen=True, kw_only=True, tag="opportunity"):
    """A candidate arbitrage with its full cost breakdown.

    ``key`` identifies the same opportunity across updates, so repeated
    detections update one record instead of creating duplicates.
    ``notional`` is the capital required, in ``ccy``.
    """

    id: str
    key: str
    strategy: StrategyKind
    status: OpportunityStatus
    legs: tuple[Leg, ...]
    ccy: str
    notional: Decimal
    costs: CostBreakdown
    net_profit: Decimal
    net_profit_bps: Decimal
    confidence: float
    detected_ns: int
    data_ts_ns: int
    """Timestamp of the oldest market data used. Drives freshness checks."""
    updated_ns: int = 0
    expires_ns: int | None = None
    reason: str | None = None
    meta: dict[str, str] = msgspec.field(default_factory=dict)

    @property
    def venues(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(leg.venue for leg in self.legs))


# ---------------------------------------------------------------------------
# Risk and execution
# ---------------------------------------------------------------------------


class RiskDecision(msgspec.Struct, frozen=True, kw_only=True):
    approved: bool
    checks: dict[str, bool]
    """Every check that ran and whether it passed."""
    reasons: tuple[str, ...] = ()
    scale: Decimal = ONE
    """Fraction of the requested size that may be traded, between 0 and 1."""


class Fill(msgspec.Struct, frozen=True, kw_only=True, tag="fill"):
    id: str
    opportunity_id: str
    leg_index: int
    venue: str
    symbol: str
    side: Side
    qty: Decimal
    price: Decimal
    fee: Decimal
    fee_ccy: str
    liquidity: LiquidityRole
    ts_ns: int
    is_unwind: bool = False


class LegResult(msgspec.Struct, frozen=True, kw_only=True):
    leg_index: int
    status: LegStatus
    requested_qty: Decimal
    filled_qty: Decimal
    avg_price: Decimal | None
    reason: str | None = None


class ExecutionReport(msgspec.Struct, frozen=True, kw_only=True, tag="execution"):
    opportunity_id: str
    strategy: StrategyKind
    status: ExecutionStatus
    legs: tuple[LegResult, ...]
    fills: tuple[Fill, ...]
    ccy: str
    expected_net: Decimal
    realized_net: Decimal
    started_ns: int
    finished_ns: int
    notes: tuple[str, ...] = ()


class Alert(msgspec.Struct, frozen=True, kw_only=True, tag="alert"):
    severity: Severity
    code: str
    message: str
    ts_ns: int
    venue: str | None = None
    context: dict[str, str] = msgspec.field(default_factory=dict)


Event = (
    InstrumentUpdate
    | BookUpdate
    | TradeTick
    | FundingUpdate
    | VenueStatusUpdate
    | Opportunity
    | Fill
    | ExecutionReport
    | Alert
)
"""Every event type that can travel on the bus and be recorded."""
