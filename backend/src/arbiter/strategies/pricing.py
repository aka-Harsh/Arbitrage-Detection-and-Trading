"""Shared pricing helpers for the arbitrage strategies.

Everything here is a pure function of its arguments (plus the injected
protocols in :class:`StrategyContext`), so strategies stay deterministic under
replay. All money is ``Decimal``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import structlog

from arbiter.config.schema import StrategyConfig
from arbiter.core.enums import VenueState
from arbiter.core.models import BookUpdate, Instrument, Leg, PriceLevel
from arbiter.core.numeric import ONE, ZERO, D, floor_to_step, to_bps
from arbiter.marketdata.depth import DepthFill, walk
from arbiter.strategies.base import StrategyContext

log = structlog.get_logger(__name__)

NS_PER_MS = 1_000_000
NS_PER_S = 1_000_000_000

DEFAULT_MAX_AGE_MS = 3_000.0
"""Age at which the freshness component of the confidence score reaches zero."""


# ---------------------------------------------------------------------------
# Config parameters
# ---------------------------------------------------------------------------


def param_decimal(cfg: StrategyConfig, name: str, default: str | int | Decimal) -> Decimal:
    """Read a ``Decimal`` strategy parameter, falling back to ``default``."""
    raw: Any = cfg.params.get(name, default)
    return D(str(raw))


def param_int(cfg: StrategyConfig, name: str, default: int) -> int:
    """Read an ``int`` strategy parameter, falling back to ``default``."""
    return int(cfg.params.get(name, default))


def reject(strategy: str, reason: str, **context: object) -> None:
    """Log why a candidate was dropped. Rejections are never silent."""
    log.debug("candidate_rejected", strategy=strategy, reason=reason, **context)


# ---------------------------------------------------------------------------
# Data validity
# ---------------------------------------------------------------------------


def _levels_valid(levels: Sequence[PriceLevel]) -> bool:
    return all(price > ZERO and size > ZERO for price, size in levels)


def usable_book(
    ctx: StrategyContext,
    venue: str,
    symbol: str,
    now_ns: int,
    *,
    book: BookUpdate | None = None,
    need_bids: bool = True,
    need_asks: bool = True,
) -> BookUpdate | None:
    """Return a book that is safe to trade on, or ``None``.

    Rejects: venue not healthy, book missing or stale, empty required side,
    non-positive prices or sizes, and crossed books (best bid at or above best
    ask), which indicate a bad feed rather than an opportunity. ``book`` lets a
    strategy pass the update that triggered it instead of re-reading the store.
    """
    if ctx.health.state(venue) is not VenueState.HEALTHY:
        return None
    if not ctx.books.is_fresh(venue, symbol, now_ns):
        return None
    current = book if book is not None else ctx.books.get(venue, symbol)
    if current is None:
        return None
    if need_bids and not current.bids:
        return None
    if need_asks and not current.asks:
        return None
    if not _levels_valid(current.bids) or not _levels_valid(current.asks):
        return None
    if current.bids and current.asks and current.bids[0][0] >= current.asks[0][0]:
        return None
    return current


def report_rate(ctx: StrategyContext, ccy: str) -> Decimal | None:
    """Units of the report currency per unit of ``ccy``, or ``None`` when unsafe.

    Returns ``None`` when no rate is known, when it is not positive, or when a
    stablecoin is depegged (a depegged stablecoin must never be treated as its
    peg).
    """
    if ccy == ctx.report_ccy:
        return ONE
    if ctx.fx.is_depegged(ccy):
        return None
    rate = ctx.fx.rate(ccy, ctx.report_ccy)
    if rate is None or rate <= ZERO:
        return None
    return rate


# ---------------------------------------------------------------------------
# Sizing helpers
# ---------------------------------------------------------------------------


def floor_common(qty: Decimal, *steps: Decimal) -> Decimal:
    """Floor ``qty`` so it is a multiple of every step (zero steps are ignored)."""
    result = qty
    for _ in range(8):
        before = result
        for step in steps:
            result = floor_to_step(result, step)
        if result == before:
            break
    return result


def is_multiple(qty: Decimal, step: Decimal) -> bool:
    """True when ``qty`` is an exact multiple of ``step`` (any qty when step is zero)."""
    if step <= ZERO:
        return True
    return qty % step == ZERO


def size_ok(inst: Instrument, qty: Decimal, avg_price: Decimal) -> bool:
    """Check lot size, minimum quantity and minimum notional for one leg."""
    if qty <= ZERO or qty < inst.min_qty:
        return False
    if not is_multiple(qty, inst.lot_size):
        return False
    return qty * avg_price >= inst.min_notional


def complete_fill(levels: Sequence[PriceLevel], qty: Decimal) -> DepthFill | None:
    """Walk ``levels`` for ``qty``; ``None`` unless the depth covers all of it."""
    if qty <= ZERO:
        return None
    fill = walk(levels, qty)
    if not fill.is_complete(qty) or fill.worst_price is None:
        return None
    return fill


def make_leg(
    inst: Instrument,
    side: Any,
    qty: Decimal,
    fill: DepthFill,
    fee_rate: Decimal,
) -> Leg:
    """Build a :class:`Leg` from a completed depth walk."""
    avg = fill.avg_price
    worst = fill.worst_price
    if avg is None or worst is None:
        raise ValueError("cannot build a leg from an empty fill")
    return Leg(
        venue=inst.venue,
        symbol=inst.symbol,
        side=side,
        qty=qty,
        price=avg,
        limit_price=worst,
        quote=inst.quote,
        fee_rate=fee_rate,
    )


def passes_thresholds(cfg: StrategyConfig, net: Decimal, bps: Decimal) -> bool:
    """Net profit and net bps both at or above the configured minimums, and positive."""
    return net > ZERO and net >= cfg.min_net_profit and bps >= cfg.min_net_bps


def net_bps(net: Decimal, notional: Decimal) -> Decimal:
    """Net profit in basis points of capital employed."""
    return to_bps(net, notional)


# ---------------------------------------------------------------------------
# Latency penalty
# ---------------------------------------------------------------------------


@dataclass
class VolatilityEstimator:
    """Rolling per-second price volatility from observed mid prices.

    Keeps an exponentially weighted mean of ``|return| / sqrt(dt)`` per key.
    Until ``min_samples`` returns have been seen for a key, callers fall back
    to the quoted spread as the volatility proxy.
    """

    alpha: Decimal = Decimal("0.1")
    min_samples: int = 5
    _last: dict[str, tuple[int, Decimal]] = field(default_factory=dict)
    _vol: dict[str, Decimal] = field(default_factory=dict)
    _count: dict[str, int] = field(default_factory=dict)

    def observe(self, key: str, ts_ns: int, mid: Decimal) -> None:
        """Record a mid price for ``key`` observed at ``ts_ns``."""
        if mid <= ZERO:
            return
        prev = self._last.get(key)
        self._last[key] = (ts_ns, mid)
        if prev is None:
            return
        dt_s = Decimal(ts_ns - prev[0]) / Decimal(NS_PER_S)
        if dt_s <= ZERO:
            return
        sample = abs(mid - prev[1]) / prev[1] / dt_s.sqrt()
        old = self._vol.get(key)
        self._vol[key] = sample if old is None else old + self.alpha * (sample - old)
        self._count[key] = self._count.get(key, 0) + 1

    def per_sqrt_second(self, key: str) -> Decimal | None:
        """Volatility as a fraction per square-root second, or ``None`` without history."""
        if self._count.get(key, 0) < self.min_samples:
            return None
        return self._vol.get(key)


@dataclass(frozen=True, slots=True)
class PenaltyItem:
    """One leg's exposure to price movement while its order is in flight."""

    venue: str
    symbol: str
    notional: Decimal
    """Leg notional in the report currency."""
    book: BookUpdate


def venue_latency_s(ctx: StrategyContext, venue: str) -> Decimal:
    """Configured plus measured latency of a venue, in seconds."""
    configured = (ctx.latency_ms or {}).get(venue, 0.0)
    measured = ctx.health.latency_ms(venue) or 0.0
    return D(str(configured + measured)) / Decimal(1000)


def spread_fraction(book: BookUpdate) -> Decimal:
    """Relative bid-ask spread, used as the volatility proxy without history."""
    bid, ask = book.best_bid, book.best_ask
    if bid is None or ask is None:
        return ZERO
    mid = (bid[0] + ask[0]) / 2
    return (ask[0] - bid[0]) / mid if mid > ZERO else ZERO


def latency_penalty(
    ctx: StrategyContext,
    vol: VolatilityEstimator,
    items: Sequence[PenaltyItem],
    *,
    sequential: bool = False,
) -> Decimal:
    """Expected cost of price movement during order latency, in the report currency.

    For each leg: ``notional x volatility x sqrt(latency)``, with volatility from
    the estimator or, when no history exists, the quoted spread. When legs run
    one after another (``sequential``) each leg is exposed for the cumulative
    latency of the legs before it.
    """
    total = ZERO
    elapsed = ZERO
    for item in items:
        lat = venue_latency_s(ctx, item.venue)
        horizon = elapsed + lat if sequential else lat
        elapsed += lat
        per_sqrt = vol.per_sqrt_second(f"{item.venue}:{item.symbol}")
        sigma = per_sqrt if per_sqrt is not None else spread_fraction(item.book)
        if horizon <= ZERO:
            continue
        total += item.notional * sigma * horizon.sqrt()
    return total


# ---------------------------------------------------------------------------
# Confidence
# ---------------------------------------------------------------------------


def confidence_score(
    ctx: StrategyContext,
    books: Sequence[BookUpdate],
    *,
    coverage: Decimal = ONE,
    mapping: float = 1.0,
    max_age_ms: float = DEFAULT_MAX_AGE_MS,
) -> float:
    """Confidence between 0 and 1 from data age, venue quality, depth and mapping.

    Weighted mean: 30% freshness of the oldest book, 30% worst venue quality,
    20% depth coverage of the intended size, 20% mapping confidence.
    """
    now = ctx.clock.now_ns()
    oldest_ms = max(((now - b.recv_ts_ns) / NS_PER_MS for b in books), default=0.0)
    freshness = min(1.0, max(0.0, 1.0 - oldest_ms / max_age_ms))
    quality = min((min(1.0, max(0.0, ctx.health.quality(b.venue))) for b in books), default=0.0)
    cover = min(1.0, max(0.0, float(coverage)))
    mapped = min(1.0, max(0.0, mapping))
    score = 0.3 * freshness + 0.3 * quality + 0.2 * cover + 0.2 * mapped
    return round(min(1.0, max(0.0, score)), 6)
