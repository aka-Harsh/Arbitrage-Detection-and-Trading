"""Paper execution engine.

:class:`PaperExecutionEngine` implements :class:`arbiter.contracts.ExecutionEngine`
by simulating every leg of an opportunity against the order book as it looks
*after* a simulated latency:

1. Before anything is sent, every leg is sized (``qty Ãƒâ€” scale`` rounded down to
   the lot size) and its funds are reserved: quote to buy, base (or outcome
   shares) to sell, margin for perpetuals. If any leg cannot be sized or
   funded, nothing is traded and the report is ``failed``.
2. Legs then run concurrently. Each sleeps for its sampled latency, reads the
   current book, and walks depth up to its limit price widened by
   ``slippage_tolerance_bps``, filling immediate-or-cancel. Stale or missing
   books, unhealthy venues, minimum size or notional, and seeded random
   rejections all reject the leg.
3. Each consumed price level becomes one :class:`Fill` with its fee from the
   :class:`FeeModel`. Fills are booked in the portfolio and published on the
   bus, and leftover reservations are released.
4. If legs end unbalanced (different fill ratios), the ``leg_risk_policy``
   applies: ``unwind`` trades the excess back at the current book, ``hedge``
   trades the shortfall on the best other fresh venue and unwinds whatever it
   could not cover, ``hold`` keeps the exposure.
5. ``realized_net`` values every asset change from the actual fills and fees
   in the report currency, marking any open exposure at current FX rates.

All randomness comes from seeded generators drawn in leg order before any
order is in flight, so a run with a :class:`SimulatedClock` and a fixed seed is
fully deterministic.
"""

from __future__ import annotations

import asyncio
import random
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol, runtime_checkable

import structlog

from arbiter.bus.bus import EventBus
from arbiter.config.schema import ExecutionConfig
from arbiter.contracts import BookView, FeeModel, FxConverter, InstrumentDirectory, Portfolio, VenueHealth
from arbiter.core.clock import Clock
from arbiter.core.enums import (
    ExecutionStatus,
    InstrumentKind,
    LegStatus,
    LiquidityRole,
    Side,
    StrategyKind,
    VenueState,
)
from arbiter.core.events import Topic
from arbiter.core.ids import IdGenerator
from arbiter.core.models import ExecutionReport, Fill, Instrument, LegResult, Opportunity, PriceLevel
from arbiter.core.numeric import ONE, ZERO, floor_to_step, from_bps
from arbiter.execution.latency import LatencyModel
from arbiter.ledger.portfolio import divide, holding_asset, is_position_instrument, settle_asset

log = structlog.get_logger(__name__)

TRADABLE_STATES: frozenset[VenueState] = frozenset({VenueState.HEALTHY, VenueState.DEGRADED})
"""Venue states in which simulated orders are accepted."""

_MAX_AFFORDABILITY_PASSES = 8


@runtime_checkable
class FundsEstimator(Protocol):
    """Optional portfolio extension that knows how much an order consumes.

    :class:`arbiter.ledger.portfolio.PaperPortfolio` implements it, taking
    open positions and leverage into account. Without it the engine assumes
    unlevered margin for positions.
    """

    def funds_required(self, instrument: Instrument, side: Side, qty: Decimal, price: Decimal) -> tuple[str, Decimal]:
        """Asset and amount an order of ``qty`` at ``price`` consumes, excluding fees."""
        ...


@dataclass
class _Order:
    """One simulated order: an opportunity leg or a leg-risk unwind or hedge."""

    leg_index: int
    instrument: Instrument
    side: Side
    qty: Decimal
    limit_price: Decimal | None
    """Worst acceptable price including slippage tolerance; None trades at any price in the book."""
    reservation_id: str
    purpose: str
    """``leg``, ``unwind`` or ``hedge``."""
    latency_s: float = 0.0
    reject_draw: float = 1.0


@dataclass
class _OrderResult:
    order: _Order
    status: LegStatus
    filled_qty: Decimal = ZERO
    fills: list[Fill] = field(default_factory=list)
    reason: str | None = None

    @property
    def avg_price(self) -> Decimal | None:
        if self.filled_qty == ZERO:
            return None
        notional = sum((fill.qty * fill.price for fill in self.fills), ZERO)
        return divide(notional, self.filled_qty)


@dataclass
class _Execution:
    """Mutable state of one ``execute`` call."""

    opportunity: Opportunity
    exec_id: str
    started_ns: int
    fills: list[Fill] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    fill_seq: int = 0
    order_seq: int = 0

    def next_fill_id(self) -> str:
        self.fill_seq += 1
        return f"fill_{self.exec_id.removeprefix('exe_')}_{self.fill_seq}"

    def next_reservation_id(self, purpose: str, leg_index: int) -> str:
        self.order_seq += 1
        return f"{self.exec_id}:{purpose}:{leg_index}:{self.order_seq}"


class PaperExecutionEngine:
    """Simulates opportunities against live books with latency, slippage, fees and leg risk.

    ``books``, ``instruments``, ``fees``, ``fx``, ``portfolio`` and ``health``
    are the platform services behind the :mod:`arbiter.contracts` protocols.
    ``latency`` defaults to a :class:`LatencyModel` with default settings
    seeded from ``config.seed``; ``ids`` defaults to an :class:`IdGenerator`
    with the same seed. Fills and reports are published on ``bus`` when given.
    """

    def __init__(
        self,
        config: ExecutionConfig,
        *,
        clock: Clock,
        books: BookView,
        instruments: InstrumentDirectory,
        fees: FeeModel,
        fx: FxConverter,
        portfolio: Portfolio,
        report_ccy: str,
        latency: LatencyModel | None = None,
        health: VenueHealth | None = None,
        bus: EventBus | None = None,
        ids: IdGenerator | None = None,
    ) -> None:
        self._config = config
        self._clock = clock
        self._books = books
        self._instruments = instruments
        self._fees = fees
        self._fx = fx
        self._portfolio = portfolio
        self._report_ccy = report_ccy.upper()
        self._latency = latency or LatencyModel(seed=config.seed, health=health)
        self._health = health
        self._bus = bus
        self._ids = ids or IdGenerator(config.seed)
        self._rng = random.Random(config.seed)
        self._tolerance = from_bps(config.slippage_tolerance_bps)

    # -- public ------------------------------------------------------------

    async def execute(self, opportunity: Opportunity, scale: Decimal) -> ExecutionReport:
        """Simulate every leg of ``opportunity`` at ``scale`` of its size and return what happened."""
        started = self._clock.now_ns()
        run = _Execution(opportunity=opportunity, exec_id=self._ids.new("exe", started), started_ns=started)
        expected_net = opportunity.net_profit * scale if scale.is_finite() else ZERO
        if not opportunity.legs:
            return self._finish(run, ExecutionStatus.FAILED, (), expected_net, ["opportunity has no legs"])
        if not scale.is_finite() or scale <= ZERO or scale > ONE:
            legs = tuple(
                LegResult(
                    leg_index=i,
                    status=LegStatus.CANCELLED,
                    requested_qty=ZERO,
                    filled_qty=ZERO,
                    avg_price=None,
                    reason="invalid scale",
                )
                for i in range(len(opportunity.legs))
            )
            return self._finish(run, ExecutionStatus.FAILED, legs, expected_net, [f"scale {scale} is not in (0, 1]"])

        orders, abort = self._prepare_legs(run, scale)
        if abort is not None:
            return self._finish(run, ExecutionStatus.FAILED, abort, expected_net, run.notes)

        self._draw(orders)
        results = list(await asyncio.gather(*(self._run_order(run, order) for order in orders)))
        legs = tuple(
            LegResult(
                leg_index=result.order.leg_index,
                status=result.status,
                requested_qty=result.order.qty,
                filled_qty=result.filled_qty,
                avg_price=result.avg_price,
                reason=result.reason,
            )
            for result in results
        )
        for result in results:
            if result.reason is not None and result.status is not LegStatus.FILLED:
                run.notes.append(f"leg {result.order.leg_index} {result.status}: {result.reason}")
        status = await self._settle_leg_risk(run, orders, results)
        return self._finish(run, status, legs, expected_net, run.notes)

    # -- preparation -------------------------------------------------------

    def _prepare_legs(self, run: _Execution, scale: Decimal) -> tuple[list[_Order], tuple[LegResult, ...] | None]:
        """Size and fund every leg. On any failure release everything and return the failed leg results."""
        orders: list[_Order] = []
        failure: tuple[int, str] | None = None
        for index, leg in enumerate(run.opportunity.legs):
            instrument = self._instruments.get(leg.venue, leg.symbol)
            if instrument is None:
                failure = (index, f"unknown instrument {leg.venue}:{leg.symbol}")
                break
            if not instrument.active:
                failure = (index, f"instrument {instrument.key} is not active")
                break
            qty = floor_to_step(leg.qty * scale, instrument.lot_size)
            if qty <= ZERO or qty < instrument.min_qty:
                failure = (index, f"size {leg.qty * scale} is below the minimum after lot rounding")
                break
            limit = self._widen(leg.limit_price, leg.side)
            order = _Order(
                leg_index=index,
                instrument=instrument,
                side=leg.side,
                qty=qty,
                limit_price=limit,
                reservation_id=run.next_reservation_id("leg", index),
                purpose="leg",
            )
            try:
                reason = self._reserve(order, limit)
            except Exception:
                for reserved in orders:
                    self._portfolio.release(reserved.reservation_id)
                raise
            if reason is not None:
                failure = (index, reason)
                break
            orders.append(order)
        if failure is None:
            return orders, None
        for order in orders:
            self._portfolio.release(order.reservation_id)
        failed_index, reason = failure
        run.notes.append(f"execution aborted before sending orders: leg {failed_index}: {reason}")
        legs = tuple(
            LegResult(
                leg_index=i,
                status=LegStatus.REJECTED if i == failed_index else LegStatus.CANCELLED,
                requested_qty=ZERO,
                filled_qty=ZERO,
                avg_price=None,
                reason=reason if i == failed_index else "execution aborted",
            )
            for i in range(len(run.opportunity.legs))
        )
        return [], legs

    def _widen(self, limit: Decimal, side: Side) -> Decimal:
        """Limit price widened by the slippage tolerance in the direction that allows more fills."""
        return limit * (ONE + self._tolerance) if side is Side.BUY else limit * (ONE - self._tolerance)

    def _required(self, instrument: Instrument, side: Side, qty: Decimal, price: Decimal) -> tuple[str, Decimal]:
        """Funds an order consumes including its fee when the fee is paid in the same asset."""
        if isinstance(self._portfolio, FundsEstimator):
            asset, amount = self._portfolio.funds_required(instrument, side, qty, price)
        elif is_position_instrument(instrument):
            notional = qty * instrument.contract_size
            asset = settle_asset(instrument)
            amount = divide(notional, price) if instrument.is_inverse else notional * price
        elif side is Side.BUY:
            asset, amount = instrument.quote, qty * instrument.contract_size * price
        else:
            asset, amount = holding_asset(instrument), qty * instrument.contract_size
        fee_asset, fee = self._fee(instrument, qty, price)
        if fee_asset == asset and fee > ZERO:
            amount += fee
        return asset, amount

    def _reserve(self, order: _Order, price: Decimal) -> str | None:
        """Reserve funds for ``order`` priced at ``price``. Returns a rejection reason or None."""
        asset, amount = self._required(order.instrument, order.side, order.qty, price)
        venue = order.instrument.venue
        if self._portfolio.reserve(order.reservation_id, venue, asset, amount):
            return None
        available = self._portfolio.available(venue, asset)
        return f"insufficient {asset} on {venue}: need {amount}, available {available}"

    def _draw(self, orders: Sequence[_Order]) -> None:
        """Draw latency and the rejection roll for each order, in order, before any is in flight."""
        for order in orders:
            order.latency_s = self._latency.sample_s(order.instrument.venue)
            order.reject_draw = self._rng.random()

    # -- running orders ----------------------------------------------------

    async def _run_order(self, run: _Execution, order: _Order) -> _OrderResult:
        """Wait for the latency, then fill against the current book. Always releases the reservation."""
        try:
            await self._clock.sleep(order.latency_s)
            return self._fill(run, order)
        finally:
            self._portfolio.release(order.reservation_id)

    def _fill(self, run: _Execution, order: _Order) -> _OrderResult:
        """Fill ``order`` against the current book. Synchronous, so it is atomic within the event loop."""
        instrument = order.instrument
        result = _OrderResult(order=order, status=LegStatus.REJECTED)
        try:
            reason = self._check_market(order)
            if reason is not None:
                result.reason = reason
                return result
            book = self._books.get(instrument.venue, instrument.symbol)
            assert book is not None  # checked by _check_market
            levels = book.asks if order.side is Side.BUY else book.bids
            pieces, reason = self._match(order, levels)
            if reason is not None:
                result.reason = reason
                return result
            self._portfolio.release(order.reservation_id)
            pieces, reason = self._affordable(order, levels, pieces)
            if reason is not None:
                result.reason = reason
                return result
            now = self._clock.now_ns()
            for price, qty in pieces:
                fee_asset, fee = self._fee(instrument, qty, price)
                fill = Fill(
                    id=run.next_fill_id(),
                    opportunity_id=run.opportunity.id,
                    leg_index=order.leg_index,
                    venue=instrument.venue,
                    symbol=instrument.symbol,
                    side=order.side,
                    qty=qty,
                    price=price,
                    fee=fee,
                    fee_ccy=fee_asset,
                    liquidity=LiquidityRole.TAKER,
                    ts_ns=now,
                    is_unwind=order.purpose == "unwind",
                )
                self._portfolio.apply_fill(fill, instrument)
                result.fills.append(fill)
                result.filled_qty += qty
                run.fills.append(fill)
                if self._bus is not None:
                    self._bus.publish(Topic.FILL, fill)
            result.status = LegStatus.FILLED if result.filled_qty >= order.qty else LegStatus.PARTIAL
            if result.status is LegStatus.PARTIAL:
                result.reason = f"filled {result.filled_qty} of {order.qty}: not enough depth within the limit"
            return result
        except Exception as exc:
            log.exception("paper_fill_failed", order=order.reservation_id, instrument=instrument.key)
            result.reason = f"internal error: {type(exc).__name__}"
            if result.filled_qty > ZERO:
                result.status = LegStatus.PARTIAL
            return result

    def _check_market(self, order: _Order) -> str | None:
        """Reason the venue or book cannot accept the order right now, or None."""
        instrument = order.instrument
        if self._health is not None:
            state = self._health.state(instrument.venue)
            if state not in TRADABLE_STATES:
                return f"venue {instrument.venue} is {state}"
        book = self._books.get(instrument.venue, instrument.symbol)
        if book is None:
            return f"no book for {instrument.key}"
        now = self._clock.now_ns()
        if not self._books.is_fresh(instrument.venue, instrument.symbol, now):
            age = self._books.age_ms(instrument.venue, instrument.symbol, now)
            return f"stale book for {instrument.key}" + (f" ({age:.0f} ms old)" if age is not None else "")
        if order.reject_draw < self._config.random_reject_probability:
            return "rejected by venue (simulated random rejection)"
        return None

    def _match(self, order: _Order, levels: Sequence[PriceLevel]) -> tuple[list[tuple[Decimal, Decimal]], str | None]:
        """Price levels and quantities the order takes, after lot, size and notional rules."""
        instrument = order.instrument
        limit = order.limit_price
        if limit is not None:
            available = ZERO
            for price, size in levels:
                if (order.side is Side.BUY and price > limit) or (order.side is Side.SELL and price < limit):
                    break
                available += size
        else:
            available = sum((size for _, size in levels), ZERO)
        qty = floor_to_step(min(order.qty, available), instrument.lot_size)
        if qty <= ZERO:
            if not levels:
                return [], f"no {'asks' if order.side is Side.BUY else 'bids'} in the book"
            if limit is not None and available == ZERO:
                return [], f"price moved beyond the limit: best {levels[0][0]}, limit {limit}"
            return [], "not enough depth for one lot"
        if qty < instrument.min_qty:
            return [], f"fillable size {qty} is below the minimum {instrument.min_qty}"
        pieces = self._take(levels, qty)
        if self._quote_notional(instrument, pieces) < instrument.min_notional:
            return [], f"fill notional is below the minimum {instrument.min_notional}"
        return pieces, None

    @staticmethod
    def _take(levels: Sequence[PriceLevel], qty: Decimal) -> list[tuple[Decimal, Decimal]]:
        """Consume ``qty`` from ``levels`` best first, one piece per level."""
        pieces: list[tuple[Decimal, Decimal]] = []
        remaining = qty
        for price, size in levels:
            if remaining <= ZERO:
                break
            take = min(size, remaining)
            if take > ZERO:
                pieces.append((price, take))
                remaining -= take
        return pieces

    @staticmethod
    def _quote_notional(instrument: Instrument, pieces: Sequence[tuple[Decimal, Decimal]]) -> Decimal:
        if instrument.is_inverse:
            return sum((qty for _, qty in pieces), ZERO) * instrument.contract_size
        return sum((qty * price for price, qty in pieces), ZERO) * instrument.contract_size

    def _affordable(
        self,
        order: _Order,
        levels: Sequence[PriceLevel],
        pieces: list[tuple[Decimal, Decimal]],
    ) -> tuple[list[tuple[Decimal, Decimal]], str | None]:
        """Shrink the fill until the portfolio can pay for it. Reservations make this rare."""
        instrument = order.instrument
        for _ in range(_MAX_AFFORDABILITY_PASSES):
            qty = sum((q for _, q in pieces), ZERO)
            worst = pieces[-1][0]
            asset, needed = self._required(instrument, order.side, qty, worst)
            available = self._portfolio.available(instrument.venue, asset)
            if needed <= available:
                return pieces, None
            if available <= ZERO:
                break
            smaller = floor_to_step(divide(qty * available, needed), instrument.lot_size)
            if smaller <= ZERO or smaller < instrument.min_qty or smaller >= qty:
                break
            pieces = self._take(levels, smaller)
        return [], f"insufficient balance on {instrument.venue} at fill time"

    def _fee(self, instrument: Instrument, qty: Decimal, price: Decimal) -> tuple[str, Decimal]:
        """Fee asset and amount for a fill. Inverse contracts pay fees in their settlement asset."""
        fee = self._fees.trade_fee(instrument, qty, price, LiquidityRole.TAKER)
        if instrument.is_inverse:
            return settle_asset(instrument), divide(fee, price)
        if is_position_instrument(instrument):
            return settle_asset(instrument), fee
        return instrument.quote, fee

    # -- leg risk ----------------------------------------------------------

    async def _settle_leg_risk(
        self, run: _Execution, orders: list[_Order], results: list[_OrderResult]
    ) -> ExecutionStatus:
        """Classify the outcome and apply the leg-risk policy when legs are unbalanced."""
        requested = [order.qty for order in orders]
        filled = [result.filled_qty for result in results]
        if all(qty == ZERO for qty in filled):
            return ExecutionStatus.FAILED
        excess = self._excess(orders, requested, filled)
        if not any(excess):
            if all(f >= r for f, r in zip(filled, requested, strict=True)):
                return ExecutionStatus.COMPLETED
            run.notes.append("all legs reduced in proportion: partial execution")
            return ExecutionStatus.PARTIAL

        policy = self._config.leg_risk_policy
        run.notes.append(f"legs unbalanced, applying leg-risk policy '{policy}'")
        if policy == "hold":
            self._note_exposure(run, orders, excess)
            return ExecutionStatus.LEG_RISK_HELD
        effective = list(filled)
        if policy == "hedge":
            hedged = await self._hedge(run, orders, requested, effective)
            effective = [f + h for f, h in zip(effective, hedged, strict=True)]
            excess = self._excess(orders, requested, effective)
            if not any(excess):
                return ExecutionStatus.LEG_RISK_HEDGED
            run.notes.append("hedge did not cover the imbalance, unwinding the remainder")
        unwound = await self._unwind(run, orders, excess)
        effective = [f - u for f, u in zip(effective, unwound, strict=True)]
        remaining = self._excess(orders, requested, effective)
        if not any(remaining):
            return ExecutionStatus.LEG_RISK_UNWOUND
        self._note_exposure(run, orders, remaining)
        return ExecutionStatus.LEG_RISK_HELD

    @staticmethod
    def _excess(orders: Sequence[_Order], requested: Sequence[Decimal], filled: Sequence[Decimal]) -> list[Decimal]:
        """Quantity of each leg above the least-filled leg's ratio, rounded down to whole lots.

        Uses cross-multiplication so a balanced execution gives exactly zero.
        """
        low = min(range(len(orders)), key=lambda i: (divide(filled[i], requested[i]), i))
        excess: list[Decimal] = []
        for i, order in enumerate(orders):
            scaled = filled[i] * requested[low] - filled[low] * requested[i]
            if scaled <= ZERO:
                excess.append(ZERO)
                continue
            excess.append(floor_to_step(divide(scaled, requested[low]), order.instrument.lot_size))
        return excess

    @staticmethod
    def _shortfall(orders: Sequence[_Order], requested: Sequence[Decimal], filled: Sequence[Decimal]) -> list[Decimal]:
        """Quantity each leg is missing to match the most-filled leg's ratio (not lot-rounded)."""
        high = max(range(len(orders)), key=lambda i: (divide(filled[i], requested[i]), -i))
        shortfall: list[Decimal] = []
        for i in range(len(orders)):
            scaled = filled[high] * requested[i] - filled[i] * requested[high]
            shortfall.append(divide(scaled, requested[high]) if scaled > ZERO else ZERO)
        return shortfall

    def _note_exposure(self, run: _Execution, orders: Sequence[_Order], excess: Sequence[Decimal]) -> None:
        for order, qty in zip(orders, excess, strict=True):
            if qty > ZERO:
                run.notes.append(f"open exposure on leg {order.leg_index}: {order.side} {qty} {order.instrument.key}")

    async def _unwind(self, run: _Execution, orders: Sequence[_Order], excess: Sequence[Decimal]) -> list[Decimal]:
        """Trade each leg's excess back on its own venue at the current book. Returns the unwound quantity."""
        unwinds: list[_Order] = []
        for order, qty in zip(orders, excess, strict=True):
            if qty <= ZERO:
                continue
            unwind = _Order(
                leg_index=order.leg_index,
                instrument=order.instrument,
                side=order.side.opposite,
                qty=qty,
                limit_price=None,
                reservation_id=run.next_reservation_id("unwind", order.leg_index),
                purpose="unwind",
            )
            reason = self._reserve_market(unwind)
            if reason is not None:
                run.notes.append(f"unwind of leg {order.leg_index} not sent: {reason}")
                continue
            unwinds.append(unwind)
        unwound = [ZERO] * len(orders)
        self._draw(unwinds)
        for result in await asyncio.gather(*(self._run_order(run, unwind) for unwind in unwinds)):
            unwind = result.order
            unwound[unwind.leg_index] += result.filled_qty
            if result.filled_qty > ZERO:
                run.notes.append(
                    f"unwound {result.filled_qty} of leg {unwind.leg_index} on {unwind.instrument.key} "
                    f"({unwind.side} at {result.avg_price})"
                )
            if result.status is not LegStatus.FILLED:
                run.notes.append(f"unwind of leg {unwind.leg_index} {result.status}: {result.reason}")
        return unwound

    async def _hedge(
        self, run: _Execution, orders: Sequence[_Order], requested: Sequence[Decimal], filled: Sequence[Decimal]
    ) -> list[Decimal]:
        """Trade each leg's shortfall on the best other fresh venue. Returns hedged quantity in leg units."""
        hedged = [ZERO] * len(orders)
        shortfall = self._shortfall(orders, requested, filled)
        excluded = set(run.opportunity.venues)
        hedges: list[_Order] = []
        for order, missing in zip(orders, shortfall, strict=True):
            if missing <= ZERO:
                continue
            hedge = self._place_hedge(run, order, missing, excluded)
            if hedge is None:
                run.notes.append(f"no venue available to hedge leg {order.leg_index} ({order.side} {missing})")
                continue
            hedges.append(hedge)
        self._draw(hedges)
        for result in await asyncio.gather(*(self._run_order(run, hedge) for hedge in hedges)):
            hedge = result.order
            leg = orders[hedge.leg_index]
            in_leg_units = divide(result.filled_qty * hedge.instrument.contract_size, leg.instrument.contract_size)
            hedged[hedge.leg_index] += in_leg_units
            if result.filled_qty > ZERO:
                run.notes.append(
                    f"hedged {result.filled_qty} of leg {hedge.leg_index} on {hedge.instrument.key} "
                    f"({hedge.side} at {result.avg_price})"
                )
            if result.status is not LegStatus.FILLED:
                run.notes.append(f"hedge of leg {hedge.leg_index} {result.status}: {result.reason}")
        return hedged

    def _place_hedge(self, run: _Execution, order: _Order, missing: Decimal, excluded: set[str]) -> _Order | None:
        """Reserve a hedge order on the best candidate venue that can fund it."""
        for candidate in self._hedge_candidates(order, excluded):
            qty = floor_to_step(
                divide(missing * order.instrument.contract_size, candidate.contract_size), candidate.lot_size
            )
            if qty <= ZERO or qty < candidate.min_qty:
                continue
            hedge = _Order(
                leg_index=order.leg_index,
                instrument=candidate,
                side=order.side,
                qty=qty,
                limit_price=None,
                reservation_id=run.next_reservation_id("hedge", order.leg_index),
                purpose="hedge",
            )
            reason = self._reserve_market(hedge)
            if reason is None:
                return hedge
            run.notes.append(f"hedge candidate {candidate.key} skipped: {reason}")
        return None

    def _hedge_candidates(self, order: _Order, excluded: set[str]) -> list[Instrument]:
        """Instruments on other fresh, healthy venues for the same asset, best price first."""
        leg = order.instrument
        if leg.kind is InstrumentKind.OUTCOME:
            if leg.event_key is None:
                return []
            pool = [i for i in self._instruments.by_event(leg.event_key) if i.outcome_key == leg.outcome_key]
        else:
            pool = self._instruments.by_base(leg.base, leg.kind)
        now = self._clock.now_ns()
        scored: list[tuple[Decimal, str, Instrument]] = []
        for candidate in pool:
            if candidate.venue in excluded or not candidate.active or candidate.is_inverse != leg.is_inverse:
                continue
            if self._health is not None and self._health.state(candidate.venue) not in TRADABLE_STATES:
                continue
            if not self._books.is_fresh(candidate.venue, candidate.symbol, now):
                continue
            book = self._books.get(candidate.venue, candidate.symbol)
            if book is None:
                continue
            best = book.best_ask if order.side is Side.BUY else book.best_bid
            if best is None:
                continue
            value = self._fx.convert(best[0], candidate.quote, self._report_ccy)
            if value is None:
                continue
            scored.append((value if order.side is Side.BUY else -value, candidate.key, candidate))
        scored.sort(key=lambda item: (item[0], item[1]))
        return [candidate for _, _, candidate in scored]

    def _reserve_market(self, order: _Order) -> str | None:
        """Reserve funds for an order with no limit, priced from the current book plus the tolerance."""
        instrument = order.instrument
        book = self._books.get(instrument.venue, instrument.symbol)
        levels = () if book is None else (book.asks if order.side is Side.BUY else book.bids)
        pieces = self._take(levels, order.qty)
        if not pieces:
            return f"no {'asks' if order.side is Side.BUY else 'bids'} for {instrument.key}"
        price = self._widen(pieces[-1][0], order.side)
        return self._reserve(order, price)

    # -- reporting ---------------------------------------------------------

    def _finish(
        self,
        run: _Execution,
        status: ExecutionStatus,
        legs: tuple[LegResult, ...],
        expected_net: Decimal,
        notes: Sequence[str],
    ) -> ExecutionReport:
        realized, valuation_notes = self._realized_net(run)
        report = ExecutionReport(
            opportunity_id=run.opportunity.id,
            strategy=run.opportunity.strategy,
            status=status,
            legs=legs,
            fills=tuple(run.fills),
            ccy=self._report_ccy,
            expected_net=expected_net,
            realized_net=realized,
            started_ns=run.started_ns,
            finished_ns=self._clock.now_ns(),
            notes=(*notes, *valuation_notes),
        )
        if self._bus is not None:
            self._bus.publish(Topic.EXECUTION, report)
        log.info(
            "paper_execution",
            opportunity=run.opportunity.id,
            status=str(status),
            fills=len(run.fills),
            expected=str(expected_net),
            realized=str(realized),
        )
        return report

    def _realized_net(self, run: _Execution) -> tuple[Decimal, list[str]]:
        """Value of every asset change caused by the fills, in the report currency.

        Spot-like fills change asset balances, valued at current FX rates.
        Positions opened here are marked to the current FX price of their base.
        Outcome shares are valued at cost, except for complete sets, where the
        guaranteed payout of the matched sets counts, net of the worst-case
        settlement fee.
        """
        notes: list[str] = []
        deltas: dict[str, Decimal] = defaultdict(Decimal)
        positions: dict[str, list[Decimal]] = {}
        outcome_groups: dict[int, list[Fill]] = defaultdict(list)
        instruments: dict[str, Instrument] = {}
        for fill in run.fills:
            key = f"{fill.venue}:{fill.symbol}"
            instrument = instruments.get(key) or self._instruments.get(fill.venue, fill.symbol)
            if instrument is None:
                notes.append(f"cannot value fill {fill.id}: unknown instrument {key}")
                continue
            instruments[key] = instrument
            deltas[fill.fee_ccy] -= fill.fee
            sign = ONE if fill.side is Side.BUY else -ONE
            if is_position_instrument(instrument):
                size_cost = positions.setdefault(key, [ZERO, ZERO])
                size_cost[0] += sign * fill.qty
                size_cost[1] += sign * (
                    divide(fill.qty, fill.price) if instrument.is_inverse else fill.qty * fill.price
                )
                continue
            deltas[instrument.quote] -= sign * fill.qty * instrument.contract_size * fill.price
            if instrument.kind is InstrumentKind.OUTCOME:
                outcome_groups[fill.leg_index].append(fill)
            else:
                deltas[instrument.base] += sign * fill.qty * instrument.contract_size
        for key, (size, cost) in positions.items():
            instrument = instruments[key]
            cs = instrument.contract_size
            if size == ZERO:
                value = cs * cost if instrument.is_inverse else -cs * cost
            else:
                mark = self._fx.rate(instrument.base, instrument.quote)
                if mark is None or mark <= ZERO:
                    notes.append(f"no mark price for {key}: open position valued at entry")
                    continue
                value = cs * (cost - divide(size, mark)) if instrument.is_inverse else cs * (size * mark - cost)
            deltas[settle_asset(instrument)] += value
        if outcome_groups:
            self._value_outcomes(run, outcome_groups, instruments, deltas, notes)
        total = ZERO
        for asset, amount in sorted(deltas.items()):
            if amount == ZERO:
                continue
            converted = amount if asset == self._report_ccy else self._fx.convert(amount, asset, self._report_ccy)
            if converted is None:
                notes.append(f"cannot convert {amount} {asset} to {self._report_ccy}: left out of realized_net")
                continue
            total += converted
        return total, notes

    def _value_outcomes(
        self,
        run: _Execution,
        groups: dict[int, list[Fill]],
        instruments: dict[str, Instrument],
        deltas: dict[str, Decimal],
        notes: list[str],
    ) -> None:
        """Add the value of outcome shares bought by this execution to ``deltas``."""
        summary: dict[int, tuple[Instrument, Decimal, Decimal]] = {}
        for leg_index, fills in groups.items():
            shares = ZERO
            bought = ZERO
            spent = ZERO
            for fill in fills:
                if fill.side is Side.BUY:
                    shares += fill.qty
                    bought += fill.qty
                    spent += fill.qty * fill.price
                else:
                    shares -= fill.qty
            instrument = instruments[f"{fills[0].venue}:{fills[0].symbol}"]
            avg_cost = divide(spent, bought) if bought > ZERO else ZERO
            summary[leg_index] = (instrument, shares, avg_cost)
        complete_set = run.opportunity.strategy is StrategyKind.COMPLETE_SET and len(summary) == len(
            run.opportunity.legs
        )
        sets = min((max(shares, ZERO) for _, shares, _ in summary.values()), default=ZERO) if complete_set else ZERO
        if sets > ZERO:
            payout: Decimal | None = None
            worst_fee: Decimal | None = None
            for instrument, _, avg_cost in summary.values():
                paid = self._fx.convert(sets, instrument.quote, self._report_ccy)
                fee = self._fees.settlement_fee(instrument, sets, sets * avg_cost)
                fee_value = self._fx.convert(fee, instrument.quote, self._report_ccy)
                if paid is None or fee_value is None:
                    notes.append(f"cannot value the complete-set payout in {instrument.quote}")
                    sets = ZERO
                    break
                payout = paid if payout is None else min(payout, paid)
                worst_fee = fee_value if worst_fee is None else max(worst_fee, fee_value)
            if sets > ZERO and payout is not None and worst_fee is not None:
                deltas[self._report_ccy] += payout - worst_fee
                notes.append(f"{sets} complete sets locked in: payout valued net of worst-case settlement fee")
        for instrument, shares, avg_cost in summary.values():
            leftover = shares - sets
            if leftover != ZERO:
                deltas[instrument.quote] += leftover * avg_cost
