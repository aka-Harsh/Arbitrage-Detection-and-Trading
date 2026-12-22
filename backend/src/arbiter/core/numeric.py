"""Exact decimal helpers. Money and quantities never use binary floats."""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal, InvalidOperation

ZERO = Decimal(0)
ONE = Decimal(1)
BPS = Decimal(10_000)


def D(value: Decimal | str | int | float) -> Decimal:
    """Convert to Decimal without float artefacts.

    Floats go through ``repr`` so ``D(0.1)`` is exactly ``Decimal("0.1")``.
    Raises ``ValueError`` for values that are not finite numbers.
    """
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, float):
        result = Decimal(repr(value))
    else:
        try:
            result = Decimal(value)
        except (InvalidOperation, TypeError) as exc:
            raise ValueError(f"not a decimal number: {value!r}") from exc
    if not result.is_finite():
        raise ValueError(f"not a finite number: {value!r}")
    return result


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round down to a multiple of ``step``. A zero step returns the value unchanged."""
    if step <= ZERO:
        return value
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def ceil_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round up to a multiple of ``step``. A zero step returns the value unchanged."""
    if step <= ZERO:
        return value
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def round_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round half-even to a multiple of ``step``."""
    if step <= ZERO:
        return value
    return (value / step).to_integral_value(rounding=ROUND_HALF_EVEN) * step


def to_bps(numerator: Decimal, denominator: Decimal) -> Decimal:
    """Ratio expressed in basis points. Returns zero when the denominator is zero."""
    if denominator == ZERO:
        return ZERO
    return numerator / denominator * BPS


def from_bps(bps: Decimal) -> Decimal:
    return bps / BPS
