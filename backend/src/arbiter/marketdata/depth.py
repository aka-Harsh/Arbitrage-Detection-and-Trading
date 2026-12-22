"""Walking order book depth to price an order realistically."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from arbiter.core.models import PriceLevel
from arbiter.core.numeric import ZERO


@dataclass(frozen=True, slots=True)
class DepthFill:
    """Result of consuming book levels for a given quantity."""

    filled_qty: Decimal
    notional: Decimal
    worst_price: Decimal | None
    levels_used: int

    @property
    def avg_price(self) -> Decimal | None:
        if self.filled_qty == ZERO:
            return None
        return self.notional / self.filled_qty

    def is_complete(self, qty: Decimal) -> bool:
        return self.filled_qty >= qty


def walk(levels: Sequence[PriceLevel], qty: Decimal) -> DepthFill:
    """Consume ``levels`` (best first) until ``qty`` is filled or depth runs out.

    To buy, pass the asks. To sell, pass the bids.
    """
    remaining = qty
    notional = ZERO
    worst: Decimal | None = None
    used = 0
    for price, size in levels:
        if remaining <= ZERO:
            break
        take = size if size < remaining else remaining
        notional += take * price
        remaining -= take
        worst = price
        used += 1
    return DepthFill(filled_qty=qty - remaining, notional=notional, worst_price=worst, levels_used=used)


def walk_notional(levels: Sequence[PriceLevel], budget: Decimal) -> DepthFill:
    """Consume levels until ``budget`` of quote currency is spent."""
    remaining = budget
    filled = ZERO
    worst: Decimal | None = None
    used = 0
    for price, size in levels:
        if remaining <= ZERO or price <= ZERO:
            break
        level_cost = price * size
        if level_cost <= remaining:
            filled += size
            remaining -= level_cost
        else:
            filled += remaining / price
            remaining = ZERO
        worst = price
        used += 1
    return DepthFill(filled_qty=filled, notional=budget - remaining, worst_price=worst, levels_used=used)


def qty_within_limit(levels: Sequence[PriceLevel], limit_price: Decimal, *, buying: bool) -> Decimal:
    """Total size available at prices no worse than ``limit_price``."""
    total = ZERO
    for price, size in levels:
        if (buying and price > limit_price) or (not buying and price < limit_price):
            break
        total += size
    return total
