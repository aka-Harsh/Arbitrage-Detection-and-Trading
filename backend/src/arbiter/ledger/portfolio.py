"""Paper portfolio backed by the double-entry ledger.

:class:`PaperPortfolio` implements :class:`arbiter.contracts.Portfolio`. Every
balance change is a balanced ledger transaction, so the books can be proven
correct at any time with :meth:`PaperPortfolio.reconcile`.

How instruments are booked:

* **Spot-like** (spot, equity, FX pairs): a buy moves ``qty × contract_size``
  of the base asset in and ``qty × contract_size × price`` of the quote asset
  out; a sell does the reverse.
* **Outcome contracts** (prediction shares, sports bets): bought shares are
  held as the venue asset ``OUTCOME:<symbol>`` and cost quote currency now.
  :meth:`PaperPortfolio.settle_outcome` pays 1 quote unit per share when the
  outcome wins (minus any settlement fee) and nothing when it loses.
* **Perpetuals and futures**: no asset changes hands. The portfolio tracks a
  signed position and its entry cost per venue and symbol, locks margin
  (notional divided by leverage) in the ``margin`` bucket, and books realised
  profit or loss in the settlement asset when the position is reduced.
  Inverse contracts settle in the base asset.

Fees are charged from the ``available`` bucket in the fill's ``fee_ccy``.
"""

from __future__ import annotations

import itertools
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_EVEN, Context, Decimal, DivisionByZero, InvalidOperation, Overflow

import structlog

from arbiter.config.schema import AppConfig, ExecutionConfig
from arbiter.contracts import FeeModel, FxConverter
from arbiter.core.clock import Clock
from arbiter.core.enums import InstrumentKind, Side
from arbiter.core.models import Fill, Instrument
from arbiter.core.numeric import ONE, ZERO
from arbiter.ledger.ledger import (
    Account,
    Bucket,
    Entry,
    Ledger,
    SystemAccount,
    Transaction,
    exact,
    exactly,
    transfer,
)
from arbiter.mapping.assets import canonical_asset

log = structlog.get_logger(__name__)

OUTCOME_PREFIX = "OUTCOME:"
"""Prefix of the venue asset that holds shares of an outcome contract."""

POSITION_KINDS: frozenset[InstrumentKind] = frozenset({InstrumentKind.PERPETUAL, InstrumentKind.FUTURE})
"""Instrument kinds booked as positions with margin rather than asset swaps."""


def is_position_instrument(instrument: Instrument) -> bool:
    """True for perpetuals and futures, which are booked as margined positions."""
    return instrument.kind in POSITION_KINDS


def holding_asset(instrument: Instrument) -> str:
    """The venue asset a spot-like buy receives and a sell gives up.

    ``OUTCOME:<symbol>`` for outcome contracts, the base asset otherwise.
    """
    if instrument.kind is InstrumentKind.OUTCOME:
        return f"{OUTCOME_PREFIX}{instrument.symbol}"
    return instrument.base


def settle_asset(instrument: Instrument) -> str:
    """Asset that margin, profit and loss of a position are paid in."""
    if instrument.settle:
        return instrument.settle
    return instrument.base if instrument.is_inverse else instrument.quote


AMOUNT_QUANTUM = Decimal("1e-18")
"""Finest amount kept from a division (margin, cost portions, inverse values)."""
_QUANTUM_EXPONENT = -18

_DIVISION_CONTEXT = Context(prec=60, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow])


def divide(numerator: Decimal, denominator: Decimal) -> Decimal:
    """Quotient rounded half-even to at most 18 decimal places.

    Every division in the portfolio goes through here, so the rounding is
    explicit and identical in live runs and replays. Exact quotients keep
    their natural exponent.
    """
    quotient = _DIVISION_CONTEXT.divide(numerator, denominator)
    exponent = quotient.as_tuple().exponent
    if isinstance(exponent, int) and exponent < _QUANTUM_EXPONENT:
        quotient = quotient.quantize(AMOUNT_QUANTUM, context=_DIVISION_CONTEXT)
    return quotient


def _sign(value: Decimal) -> int:
    return (value > ZERO) - (value < ZERO)


@dataclass(slots=True)
class PerpPosition:
    """A perpetual or futures position on one venue.

    ``size`` is signed (positive long, negative short) in contracts. ``cost``
    is the signed entry value of the open size: ``Σ qty × price`` for linear
    contracts and ``Σ qty / price`` for inverse contracts, so the average entry
    price never has to be stored rounded.
    """

    venue: str
    symbol: str
    settle: str
    contract_size: Decimal
    inverse: bool
    size: Decimal = ZERO
    cost: Decimal = ZERO
    margin: Decimal = ZERO
    realized_pnl: Decimal = ZERO
    funding: Decimal = ZERO

    @property
    def avg_entry(self) -> Decimal | None:
        """Average entry price of the open size, or None when flat."""
        if self.size == ZERO or self.cost == ZERO:
            return None
        return self.size / self.cost if self.inverse else self.cost / self.size

    def unrealized_pnl(self, mark: Decimal) -> Decimal:
        """Profit or loss of the open size at ``mark``, in the settlement asset."""
        if self.size == ZERO:
            return ZERO
        if self.inverse:
            return self.contract_size * (self.cost - self.size / mark)
        return self.contract_size * (self.size * mark - self.cost)

    def notional(self, price: Decimal) -> Decimal:
        """Absolute notional of the open size at ``price``, in the settlement asset."""
        if self.inverse:
            return abs(self.size) * self.contract_size / price
        return abs(self.size) * self.contract_size * price


@dataclass(slots=True)
class OutcomePosition:
    """Shares held in one outcome contract, with their total cost in quote currency."""

    venue: str
    symbol: str
    quote: str
    shares: Decimal = ZERO
    cost: Decimal = ZERO

    @property
    def avg_cost(self) -> Decimal | None:
        """Average price paid per share, or None when no shares are held."""
        if self.shares == ZERO:
            return None
        return self.cost / self.shares


@dataclass(frozen=True, slots=True)
class PendingTransfer:
    """Funds moving between venues: debited at the source, not yet credited at the destination."""

    transfer_id: str
    from_venue: str
    to_venue: str
    asset: str
    amount: Decimal
    fee: Decimal


class PaperPortfolio:
    """Virtual balances per venue and asset, booked in a :class:`Ledger`.

    ``venues`` are the venues to seed: each gets ``config.starting_balances``
    for that venue when present, otherwise ``config.default_balances``.
    ``fees`` is used for settlement fees on winning outcome contracts.
    ``leverage`` sets margin for perpetuals and futures, overridable per venue
    with ``venue_leverage``. ``clock`` timestamps transactions that are not
    caused by a fill.
    """

    def __init__(
        self,
        config: ExecutionConfig,
        venues: Iterable[str],
        *,
        fees: FeeModel | None = None,
        leverage: Decimal = ONE,
        venue_leverage: Mapping[str, Decimal] | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._config = config
        self._venues = tuple(dict.fromkeys(venues))
        self._fees = fees
        self._clock = clock
        self._leverage = self._check_leverage(leverage)
        self._venue_leverage = {venue: self._check_leverage(lev) for venue, lev in (venue_leverage or {}).items()}
        self._ledger = Ledger()
        self._seq = itertools.count(1)
        self._reservations: dict[str, dict[tuple[str, str], Decimal]] = {}
        self._positions: dict[tuple[str, str], PerpPosition] = {}
        self._outcomes: dict[tuple[str, str], OutcomePosition] = {}
        self._instruments: dict[tuple[str, str], Instrument] = {}
        self._marks: dict[tuple[str, str], Decimal] = {}
        self._transfers: dict[str, PendingTransfer] = {}
        self._seed()

    @classmethod
    def from_app_config(
        cls,
        config: AppConfig,
        *,
        fees: FeeModel | None = None,
        leverage: Decimal = ONE,
        venue_leverage: Mapping[str, Decimal] | None = None,
        clock: Clock | None = None,
    ) -> PaperPortfolio:
        """Build a portfolio seeded for every enabled venue of ``config``."""
        return cls(
            config.execution,
            config.enabled_venues(),
            fees=fees,
            leverage=leverage,
            venue_leverage=venue_leverage,
            clock=clock,
        )

    @staticmethod
    def _check_leverage(value: Decimal) -> Decimal:
        if not isinstance(value, Decimal) or not value.is_finite() or value <= ZERO:
            raise ValueError(f"leverage must be a positive Decimal, got {value!r}")
        return value

    # -- set-up ------------------------------------------------------------

    @exactly
    def _seed(self) -> None:
        ts = self._now()
        for venue in self._venues:
            assets = self._config.starting_balances.get(venue, self._config.default_balances)
            for raw_asset, amount in sorted(assets.items()):
                asset = canonical_asset(raw_asset)
                if amount < ZERO:
                    raise ValueError(f"negative starting balance for {venue} {asset}: {amount}")
                if amount == ZERO:
                    continue
                self._post(
                    f"seed:{venue}:{asset}",
                    transfer(Account.on_venue(venue, asset), Account.system(SystemAccount.EQUITY, asset), amount),
                    ts,
                    "opening balance",
                )

    def reset(self) -> None:
        """Discard every trade, reservation and position and reseed the opening balances."""
        self._ledger = Ledger()
        self._reservations.clear()
        self._positions.clear()
        self._outcomes.clear()
        self._instruments.clear()
        self._marks.clear()
        self._transfers.clear()
        self._seed()

    @property
    def ledger(self) -> Ledger:
        """The underlying ledger. Read it; do not post to it directly."""
        return self._ledger

    @property
    def venues(self) -> tuple[str, ...]:
        """Venues that were seeded."""
        return self._venues

    def leverage_for(self, venue: str) -> Decimal:
        """Leverage used for margin on ``venue``."""
        return self._venue_leverage.get(venue, self._leverage)

    # -- balances ----------------------------------------------------------

    def available(self, venue: str, asset: str) -> Decimal:
        """Free balance that is not reserved, in transit or posted as margin."""
        return self._ledger.venue_balance(venue, asset, Bucket.AVAILABLE)

    def reserved(self, venue: str, asset: str) -> Decimal:
        """Balance locked by reservations."""
        return self._ledger.venue_balance(venue, asset, Bucket.RESERVED)

    @exactly
    def balances(self) -> Mapping[str, Mapping[str, Decimal]]:
        """Total per venue per asset across every bucket, including reserved, margin and in-transit funds."""
        totals: dict[str, dict[str, Decimal]] = defaultdict(dict)
        for account, amount in self._ledger.venue_accounts().items():
            per_venue = totals[account.venue]
            per_venue[account.asset] = per_venue.get(account.asset, ZERO) + amount
        return {venue: dict(sorted(assets.items())) for venue, assets in sorted(totals.items())}

    @exactly
    def balance_detail(self) -> dict[str, dict[str, dict[str, Decimal]]]:
        """Per venue, per asset: every bucket's balance plus ``total``."""
        detail: dict[str, dict[str, dict[str, Decimal]]] = {}
        for account, amount in self._ledger.venue_accounts().items():
            buckets = detail.setdefault(account.venue, {}).setdefault(
                account.asset, {str(bucket): ZERO for bucket in Bucket}
            )
            buckets[account.bucket] += amount
        for assets in detail.values():
            for buckets in assets.values():
                buckets["total"] = sum((buckets[str(bucket)] for bucket in Bucket), ZERO)
        return detail

    # -- reservations ------------------------------------------------------

    @exactly
    def reserve(self, reservation_id: str, venue: str, asset: str, amount: Decimal) -> bool:
        """Move ``amount`` from available to reserved under ``reservation_id``.

        Returns False, changing nothing, when less than ``amount`` is
        available. Calling again with the same id adds to the reservation.
        """
        if not reservation_id:
            raise ValueError("reservation id must not be empty")
        if not amount.is_finite() or amount < ZERO:
            raise ValueError(f"reservation amount must be a non-negative number, got {amount}")
        if amount == ZERO:
            return True
        if self.available(venue, asset) < amount:
            return False
        self._post(
            f"reserve:{reservation_id}:{next(self._seq)}",
            transfer(
                Account.on_venue(venue, asset, Bucket.RESERVED),
                Account.on_venue(venue, asset, Bucket.AVAILABLE),
                amount,
            ),
            self._now(),
            "reserve",
            {"reservation": reservation_id},
        )
        held = self._reservations.setdefault(reservation_id, {})
        held[(venue, asset)] = held.get((venue, asset), ZERO) + amount
        return True

    @exactly
    def release(self, reservation_id: str) -> None:
        """Return everything still reserved under ``reservation_id`` to available. Unknown ids are ignored."""
        held = self._reservations.pop(reservation_id, None)
        if not held:
            return
        entries: list[Entry] = []
        for (venue, asset), amount in sorted(held.items()):
            if amount > ZERO:
                entries.extend(
                    transfer(
                        Account.on_venue(venue, asset, Bucket.AVAILABLE),
                        Account.on_venue(venue, asset, Bucket.RESERVED),
                        amount,
                    )
                )
        if entries:
            self._post(
                f"release:{reservation_id}:{next(self._seq)}",
                tuple(entries),
                self._now(),
                "release",
                {"reservation": reservation_id},
            )

    def reservation(self, reservation_id: str) -> dict[tuple[str, str], Decimal]:
        """Amounts still held per ``(venue, asset)`` under ``reservation_id``."""
        return dict(self._reservations.get(reservation_id, {}))

    # -- fills -------------------------------------------------------------

    def has_fill(self, fill_id: str) -> bool:
        """True when the fill was already booked."""
        return self._ledger.has(f"fill:{fill_id}")

    @exactly
    def funds_required(self, instrument: Instrument, side: Side, qty: Decimal, price: Decimal) -> tuple[str, Decimal]:
        """Asset and amount an order of ``qty`` at ``price`` consumes, excluding fees.

        Buying spot needs the quote notional and selling needs the base (or
        outcome shares). A position needs margin only for the part that opens
        or increases it; the part that reduces an existing position frees margin.
        """
        if is_position_instrument(instrument):
            position = self._positions.get((instrument.venue, instrument.symbol))
            current = position.size if position is not None else ZERO
            signed = qty if side is Side.BUY else -qty
            same_direction = current == ZERO or _sign(current) == _sign(signed)
            increasing = qty if same_direction else max(ZERO, qty - abs(current))
            return settle_asset(instrument), self._margin_for(instrument, increasing, price)
        if side is Side.BUY:
            return instrument.quote, qty * instrument.contract_size * price
        return holding_asset(instrument), qty * instrument.contract_size

    def _margin_for(self, instrument: Instrument, qty: Decimal, price: Decimal) -> Decimal:
        if qty == ZERO:
            return ZERO
        leverage = self.leverage_for(instrument.venue)
        if instrument.is_inverse:
            return divide(qty * instrument.contract_size, price * leverage)
        return divide(qty * instrument.contract_size * price, leverage)

    @exactly
    def apply_fill(self, fill: Fill, instrument: Instrument) -> None:
        """Book a fill: move balances or the position and charge the fee. Idempotent by fill id."""
        tx_id = f"fill:{fill.id}"
        if self._ledger.has(tx_id):
            log.debug("fill_already_booked", fill_id=fill.id)
            return
        if (fill.venue, fill.symbol) != (instrument.venue, instrument.symbol):
            raise ValueError(f"fill {fill.id} is for {fill.venue}:{fill.symbol}, not {instrument.key}")
        if fill.qty <= ZERO or fill.price <= ZERO:
            raise ValueError(f"fill {fill.id} needs a positive quantity and price")
        key = (instrument.venue, instrument.symbol)
        self._instruments[key] = instrument
        entries: list[Entry] = []
        if is_position_instrument(instrument):
            position = self._positions.get(key) or PerpPosition(
                venue=instrument.venue,
                symbol=instrument.symbol,
                settle=settle_asset(instrument),
                contract_size=instrument.contract_size,
                inverse=instrument.is_inverse,
            )
            updated, pos_entries = self._position_fill(position, fill, instrument)
            entries.extend(pos_entries)
            entries.extend(self._fee_entries(fill))
            self._post(tx_id, tuple(entries), fill.ts_ns, "position fill", {"fill": fill.id})
            self._positions[key] = updated
            return
        base_asset = holding_asset(instrument)
        base_amount = fill.qty * instrument.contract_size
        quote_amount = fill.qty * instrument.contract_size * fill.price
        signed_base = base_amount if fill.side is Side.BUY else -base_amount
        entries.extend(self._swap_entries(fill.venue, base_asset, signed_base))
        entries.extend(self._swap_entries(fill.venue, instrument.quote, -signed_base * fill.price))
        entries.extend(self._fee_entries(fill))
        outcome: OutcomePosition | None = None
        if instrument.kind is InstrumentKind.OUTCOME:
            current = self._outcomes.get(key) or OutcomePosition(
                venue=instrument.venue, symbol=instrument.symbol, quote=instrument.quote
            )
            outcome = replace(current)
            if fill.side is Side.BUY:
                outcome.shares += base_amount
                outcome.cost += quote_amount
            else:
                portion = (
                    outcome.cost
                    if base_amount >= outcome.shares
                    else divide(outcome.cost * base_amount, outcome.shares)
                )
                outcome.shares -= base_amount
                outcome.cost -= portion
        self._post(tx_id, tuple(entries), fill.ts_ns, "fill", {"fill": fill.id})
        if outcome is not None:
            if outcome.shares == ZERO:
                self._outcomes.pop(key, None)
            else:
                self._outcomes[key] = outcome

    @staticmethod
    def _swap_entries(venue: str, asset: str, signed_amount: Decimal) -> tuple[Entry, ...]:
        """Venue balance changes by ``signed_amount``; the asset's pnl account takes the other side."""
        if signed_amount == ZERO:
            return ()
        return (
            Entry(Account.on_venue(venue, asset), signed_amount),
            Entry(Account.system(SystemAccount.PNL, asset), -signed_amount),
        )

    @staticmethod
    def _fee_entries(fill: Fill) -> tuple[Entry, ...]:
        if fill.fee == ZERO:
            return ()
        fees_account = Account.system(SystemAccount.FEES, fill.fee_ccy)
        return transfer(fees_account, Account.on_venue(fill.venue, fill.fee_ccy), fill.fee)

    def _position_fill(
        self, position: PerpPosition, fill: Fill, instrument: Instrument
    ) -> tuple[PerpPosition, list[Entry]]:
        """New position state and the margin and profit entries for a fill. Does not mutate ``position``."""
        pos = replace(position)
        entries: list[Entry] = []
        signed = fill.qty if fill.side is Side.BUY else -fill.qty
        remaining = fill.qty
        margin_delta = ZERO
        realized = ZERO
        if pos.size != ZERO and _sign(pos.size) != _sign(signed):
            closing = min(fill.qty, abs(pos.size))
            fully = closing == abs(pos.size)
            cost_part = pos.cost if fully else divide(pos.cost * closing, abs(pos.size))
            margin_part = pos.margin if fully else divide(pos.margin * closing, abs(pos.size))
            direction = Decimal(_sign(pos.size))
            if pos.inverse:
                realized = pos.contract_size * (cost_part - direction * divide(closing, fill.price))
            else:
                realized = pos.contract_size * (direction * closing * fill.price - cost_part)
            pos.size -= direction * closing
            pos.cost -= cost_part
            pos.margin -= margin_part
            pos.realized_pnl += realized
            margin_delta -= margin_part
            remaining -= closing
            if pos.size == ZERO:
                pos.cost = ZERO
                pos.margin = ZERO
        if remaining > ZERO:
            direction = Decimal(_sign(signed))
            pos.size += direction * remaining
            pos.cost += direction * (divide(remaining, fill.price) if pos.inverse else remaining * fill.price)
            opened_margin = self._margin_for(instrument, remaining, fill.price)
            pos.margin += opened_margin
            margin_delta += opened_margin
        if margin_delta != ZERO:
            entries.extend(
                transfer(
                    Account.on_venue(pos.venue, pos.settle, Bucket.MARGIN),
                    Account.on_venue(pos.venue, pos.settle, Bucket.AVAILABLE),
                    margin_delta,
                )
            )
        entries.extend(self._swap_entries(pos.venue, pos.settle, realized))
        return pos, entries

    # -- positions ---------------------------------------------------------

    def position(self, venue: str, symbol: str) -> PerpPosition | None:
        """A copy of the perpetual or futures position, or None if never traded."""
        pos = self._positions.get((venue, symbol))
        return replace(pos) if pos is not None else None

    def positions(self) -> list[PerpPosition]:
        """Copies of every open perpetual or futures position."""
        return [replace(pos) for _, pos in sorted(self._positions.items()) if pos.size != ZERO]

    def outcome_position(self, venue: str, symbol: str) -> OutcomePosition | None:
        """A copy of the outcome contract holding, or None when no shares are held."""
        pos = self._outcomes.get((venue, symbol))
        return replace(pos) if pos is not None else None

    def outcome_positions(self) -> list[OutcomePosition]:
        """Copies of every outcome contract holding awaiting settlement."""
        return [replace(pos) for _, pos in sorted(self._outcomes.items())]

    def set_mark(self, venue: str, symbol: str, price: Decimal) -> None:
        """Record a mark price, used to value a position when no FX rate is available."""
        if price <= ZERO:
            raise ValueError("mark price must be positive")
        self._marks[(venue, symbol)] = price

    def settle_outcome(self, venue: str, symbol: str, won: bool) -> Decimal:
        """Settle an outcome holding. Returns the quote amount received, net of the settlement fee.

        A win pays 1 quote unit per share minus ``FeeModel.settlement_fee``; a
        loss pays nothing. Settling a symbol with no shares does nothing.
        """
        key = (venue, symbol)
        pos = self._outcomes.get(key)
        if pos is None or pos.shares <= ZERO:
            return ZERO
        instrument = self._instruments[key]
        share_asset = holding_asset(instrument)
        entries: list[Entry] = list(self._swap_entries(venue, share_asset, -pos.shares))
        received = ZERO
        if won:
            payout = pos.shares
            fee = self._fees.settlement_fee(instrument, payout, pos.cost) if self._fees is not None else ZERO
            entries.extend(self._swap_entries(venue, pos.quote, payout))
            if fee != ZERO:
                entries.extend(
                    transfer(Account.system(SystemAccount.FEES, pos.quote), Account.on_venue(venue, pos.quote), fee)
                )
            with exact():
                received = payout - fee
        self._post(
            f"settle:{venue}:{symbol}:{next(self._seq)}",
            tuple(entries),
            self._now(),
            "outcome won" if won else "outcome lost",
            {"venue": venue, "symbol": symbol},
        )
        del self._outcomes[key]
        return received

    @exactly
    def void_outcome(self, venue: str, symbol: str) -> Decimal:
        """Refund an outcome holding at cost, for a cancelled or voided market. Returns the refund."""
        key = (venue, symbol)
        pos = self._outcomes.get(key)
        if pos is None or pos.shares <= ZERO:
            return ZERO
        share_asset = holding_asset(self._instruments[key])
        entries = list(self._swap_entries(venue, share_asset, -pos.shares))
        entries.extend(self._swap_entries(venue, pos.quote, pos.cost))
        self._post(
            f"void:{venue}:{symbol}:{next(self._seq)}",
            tuple(entries),
            self._now(),
            "outcome void",
            {"venue": venue, "symbol": symbol},
        )
        del self._outcomes[key]
        return pos.cost

    @exactly
    def apply_funding(
        self,
        venue: str,
        symbol: str,
        rate: Decimal,
        mark_price: Decimal,
        *,
        event_id: str | None = None,
    ) -> Decimal:
        """Book a funding payment on an open position. Returns the amount received (negative when paid).

        Positive ``rate`` means longs pay shorts. Linear contracts pay
        ``size × contract_size × mark × rate`` in the settlement asset; inverse
        contracts pay ``size × contract_size / mark × rate``. With ``event_id``
        the payment is idempotent: booking the same id again changes nothing.
        """
        if mark_price <= ZERO:
            raise ValueError("mark price must be positive")
        key = (venue, symbol)
        self._marks[key] = mark_price
        pos = self._positions.get(key)
        tx_id = f"funding:{event_id}" if event_id else f"funding:{venue}:{symbol}:{next(self._seq)}"
        existing = self._ledger.get(tx_id)
        if existing is not None:
            return next(
                (e.amount for e in existing.entries if not e.account.is_system),
                ZERO,
            )
        if pos is None or pos.size == ZERO:
            return ZERO
        if pos.inverse:
            payment = -divide(pos.size * pos.contract_size * rate, mark_price)
        else:
            payment = -pos.size * pos.contract_size * mark_price * rate
        if payment == ZERO:
            return ZERO
        self._post(
            tx_id,
            self._swap_entries(venue, pos.settle, payment),
            self._now(),
            "funding",
            {"venue": venue, "symbol": symbol, "rate": str(rate)},
        )
        pos.funding += payment
        return payment

    # -- transfers ---------------------------------------------------------

    @exactly
    def start_transfer(
        self,
        transfer_id: str,
        from_venue: str,
        to_venue: str,
        asset: str,
        amount: Decimal,
        fee: Decimal = ZERO,
    ) -> bool:
        """Withdraw ``amount + fee`` from ``from_venue``; ``amount`` is in transit to ``to_venue``.

        Returns False when not enough is available. Repeating an id that is
        already in transit or completed changes nothing and returns True.
        """
        if amount <= ZERO or fee < ZERO:
            raise ValueError("transfer amount must be positive and fee non-negative")
        if self._ledger.has(f"transfer:{transfer_id}:start"):
            return True
        if self.available(from_venue, asset) < amount + fee:
            return False
        entries = [
            Entry(Account.on_venue(to_venue, asset, Bucket.IN_TRANSIT), amount),
            Entry(Account.on_venue(from_venue, asset), -(amount + fee)),
        ]
        if fee > ZERO:
            entries.append(Entry(Account.system(SystemAccount.FEES, asset), fee))
        self._post(f"transfer:{transfer_id}:start", tuple(entries), self._now(), "transfer start")
        self._transfers[transfer_id] = PendingTransfer(transfer_id, from_venue, to_venue, asset, amount, fee)
        return True

    @exactly
    def complete_transfer(self, transfer_id: str) -> bool:
        """Credit an in-transit transfer to its destination. Returns False for unknown ids."""
        pending = self._transfers.pop(transfer_id, None)
        if pending is None:
            return self._ledger.has(f"transfer:{transfer_id}:complete")
        self._post(
            f"transfer:{transfer_id}:complete",
            transfer(
                Account.on_venue(pending.to_venue, pending.asset),
                Account.on_venue(pending.to_venue, pending.asset, Bucket.IN_TRANSIT),
                pending.amount,
            ),
            self._now(),
            "transfer complete",
        )
        return True

    def pending_transfers(self) -> list[PendingTransfer]:
        """Transfers started but not yet completed."""
        return [self._transfers[key] for key in sorted(self._transfers)]

    # -- valuation ---------------------------------------------------------

    def equity(self, ccy: str, fx: FxConverter) -> Decimal | None:
        """Total value in ``ccy``: every venue balance, outcome holdings at cost and open position profit.

        Returns None when any non-zero holding cannot be converted, because a
        partial total would be misleading.
        """
        total = ZERO
        for venue_assets in self.balances().values():
            for asset, amount in venue_assets.items():
                if amount == ZERO or asset.startswith(OUTCOME_PREFIX):
                    continue
                value = self._convert(amount, asset, ccy, fx)
                if value is None:
                    return None
                total += value
        for outcome in self._outcomes.values():
            value = self._convert(outcome.cost, outcome.quote, ccy, fx)
            if value is None:
                return None
            total += value
        for key, pos in self._positions.items():
            if pos.size == ZERO:
                continue
            mark = self._mark(key, fx)
            if mark is None:
                return None
            value = self._convert(pos.unrealized_pnl(mark), pos.settle, ccy, fx)
            if value is None:
                return None
            total += value
        return total

    def _mark(self, key: tuple[str, str], fx: FxConverter) -> Decimal | None:
        instrument = self._instruments.get(key)
        if instrument is not None:
            rate = fx.rate(instrument.base, instrument.quote)
            if rate is not None and rate > ZERO:
                return rate
        return self._marks.get(key)

    @staticmethod
    def _convert(amount: Decimal, asset: str, ccy: str, fx: FxConverter) -> Decimal | None:
        if amount == ZERO:
            return ZERO
        if asset == ccy:
            return amount
        return fx.convert(amount, asset, ccy)

    # -- checks ------------------------------------------------------------

    def trial_balance(self) -> dict[str, Decimal]:
        """Per-asset imbalance of the ledger. Empty when the books balance."""
        return self._ledger.trial_balance()

    @exactly
    def reconcile(self) -> list[str]:
        """Ledger checks plus a comparison of ledger buckets with the portfolio's own records.

        Reserved funds must equal open reservations, margin must equal the
        margin of open positions, outcome share balances must equal holdings
        and in-transit funds must equal pending transfers.
        """
        problems = self._ledger.reconcile()
        expected: dict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
        for held in self._reservations.values():
            for (venue, asset), amount in held.items():
                expected[(venue, asset, str(Bucket.RESERVED))] += amount
        for pos in self._positions.values():
            expected[(pos.venue, pos.settle, str(Bucket.MARGIN))] += pos.margin
        for outcome_key, outcome in self._outcomes.items():
            asset = holding_asset(self._instruments[outcome_key])
            expected[(outcome.venue, asset, "total")] += outcome.shares
        for pending in self._transfers.values():
            expected[(pending.to_venue, pending.asset, str(Bucket.IN_TRANSIT))] += pending.amount
        actual: dict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
        for account, amount in self._ledger.venue_accounts().items():
            if account.bucket != Bucket.AVAILABLE:
                actual[(account.venue, account.asset, account.bucket)] += amount
            if account.asset.startswith(OUTCOME_PREFIX):
                actual[(account.venue, account.asset, "total")] += amount
        for key in sorted(set(expected) | set(actual)):
            if expected.get(key, ZERO) != actual.get(key, ZERO):
                venue, asset, bucket = key
                problems.append(
                    f"{venue}:{asset}:{bucket} holds {actual.get(key, ZERO)} "
                    f"but the portfolio expects {expected.get(key, ZERO)}"
                )
        return problems

    # -- internals ---------------------------------------------------------

    def _now(self) -> int:
        return self._clock.now_ns() if self._clock is not None else 0

    def _post(
        self,
        tx_id: str,
        entries: tuple[Entry, ...],
        ts_ns: int,
        memo: str,
        refs: dict[str, str] | None = None,
    ) -> bool:
        merged = self._merge(entries)
        return self._ledger.post(Transaction(id=tx_id, entries=merged, ts_ns=ts_ns, memo=memo, refs=refs or {}))

    @staticmethod
    @exactly
    def _merge(entries: tuple[Entry, ...]) -> tuple[Entry, ...]:
        """Combine entries on the same account and drop those that net to zero."""
        totals: dict[Account, Decimal] = {}
        for entry in entries:
            totals[entry.account] = totals.get(entry.account, ZERO) + entry.amount
        return tuple(Entry(account, amount) for account, amount in totals.items() if amount != ZERO)
