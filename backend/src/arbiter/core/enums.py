"""Enumerations shared across the whole platform."""

from __future__ import annotations

from enum import StrEnum


class AssetClass(StrEnum):
    CRYPTO = "crypto"
    PREDICTION = "prediction"
    SPORTS = "sports"
    EQUITY = "equity"
    FX = "fx"


class InstrumentKind(StrEnum):
    SPOT = "spot"
    PERPETUAL = "perpetual"
    FUTURE = "future"
    OUTCOME = "outcome"
    """A contract that pays 1 unit of quote currency if an outcome happens.

    Used for prediction market shares and sports bets. The book price is the
    cost of 1 unit of payout, so decimal odds of 2.5 become a price of 0.4.
    """
    EQUITY = "equity"
    FX_PAIR = "fx_pair"


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"

    @property
    def opposite(self) -> Side:
        return Side.SELL if self is Side.BUY else Side.BUY


class LiquidityRole(StrEnum):
    MAKER = "maker"
    TAKER = "taker"


class VenueState(StrEnum):
    DISABLED = "disabled"
    STARTING = "starting"
    CONNECTING = "connecting"
    SYNCING = "syncing"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    STALE = "stale"
    RATE_LIMITED = "rate_limited"
    MAINTENANCE = "maintenance"
    DISCONNECTED = "disconnected"
    FAILED = "failed"


class StrategyKind(StrEnum):
    CROSS_VENUE = "cross_venue"
    TRIANGULAR = "triangular"
    FUNDING = "funding"
    COMPLETE_SET = "complete_set"
    """Buy every outcome of an event across venues for less than the payout.

    Covers prediction market YES/NO pairs and sports surebets.
    """


class OpportunityStatus(StrEnum):
    DETECTED = "detected"
    REJECTED = "rejected"
    APPROVED = "approved"
    EXECUTING = "executing"
    EXECUTED = "executed"
    MISSED = "missed"
    EXPIRED = "expired"


class ExecutionStatus(StrEnum):
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    LEG_RISK_UNWOUND = "leg_risk_unwound"
    LEG_RISK_HEDGED = "leg_risk_hedged"
    LEG_RISK_HELD = "leg_risk_held"


class LegStatus(StrEnum):
    FILLED = "filled"
    PARTIAL = "partial"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"
