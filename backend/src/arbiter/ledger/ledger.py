"""Double-entry ledger.

Every balance change in the paper portfolio is a :class:`Transaction` made of
signed :class:`Entry` lines: positive amounts are debits, negative amounts are
credits. A transaction is accepted only when, for every asset it touches, the
debits equal the credits, so the sum of every account balance per asset is
always exactly zero. Amounts are ``Decimal`` and never rounded by the ledger.

Running balances are summed with unbounded precision (see
:data:`EXACT_CONTEXT`), so no amount is ever lost to rounding however many
decimal places the postings carry.

Accounts are either venue accounts, ``(venue, asset, bucket)``, holding funds
that sit on a venue, or system accounts per asset:

* ``equity:<asset>``: opening balances and deposits (the owner's capital).
* ``fees:<asset>``: trading, settlement and transfer fees paid.
* ``pnl:<asset>``: the other side of trades, settlements and funding. Using one
  trading account per asset keeps every posting balanced per asset even when a
  trade swaps one asset for another (the "trading account" method).

Posting a transaction id that was already posted is a no-op, which makes
replays and duplicate events harmless.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from decimal import (
    MAX_EMAX,
    MAX_PREC,
    MIN_EMIN,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    localcontext,
)
from enum import StrEnum
from functools import wraps

import structlog

from arbiter.core.errors import ArbiterError
from arbiter.core.numeric import ZERO

log = structlog.get_logger(__name__)

EXACT_CONTEXT = Context(
    prec=MAX_PREC,
    Emax=MAX_EMAX,
    Emin=MIN_EMIN,
    rounding=ROUND_HALF_EVEN,
    traps=[InvalidOperation, DivisionByZero, Overflow, Inexact],
)
"""Unbounded precision with every rounding trapped.

Additions, subtractions and multiplications are exact in this context, and
anything that would round raises ``decimal.Inexact`` instead of silently
losing value. Never divide in it: a non-terminating quotient cannot be held.
"""


def exact() -> AbstractContextManager[Context]:
    """Context manager running decimal arithmetic in :data:`EXACT_CONTEXT`."""
    return localcontext(EXACT_CONTEXT)


def exactly[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    """Decorator running ``func`` in :data:`EXACT_CONTEXT`.

    Only for code that adds, subtracts and multiplies; it must not call
    other modules, which may legitimately round.
    """

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with exact():
            return func(*args, **kwargs)

    return wrapper


class Bucket(StrEnum):
    """Where funds on a venue sit."""

    AVAILABLE = "available"
    """Free to trade."""
    RESERVED = "reserved"
    """Locked for a pending order."""
    IN_TRANSIT = "in_transit"
    """Moving between venues. Counts towards equity but cannot be traded."""
    MARGIN = "margin"
    """Posted as collateral for open perpetual or futures positions."""


class SystemAccount(StrEnum):
    """Per-asset accounts that are not held on a venue."""

    EQUITY = "equity"
    FEES = "fees"
    PNL = "pnl"


class LedgerError(ArbiterError):
    """A transaction was malformed or would unbalance the books."""


@dataclass(frozen=True, slots=True, order=True)
class Account:
    """A ledger account.

    Venue accounts have a ``venue`` and a :class:`Bucket`. System accounts have
    an empty ``venue`` and a :class:`SystemAccount` kind in ``bucket``. Use
    :meth:`on_venue` and :meth:`system` rather than the constructor.
    """

    asset: str
    venue: str
    bucket: str

    def __post_init__(self) -> None:
        if not self.asset:
            raise LedgerError("account asset must not be empty")
        if self.venue:
            if self.bucket not in Bucket.__members__.values():
                raise LedgerError(f"unknown venue bucket {self.bucket!r}")
        elif self.bucket not in SystemAccount.__members__.values():
            raise LedgerError(f"unknown system account {self.bucket!r}")

    @classmethod
    def on_venue(cls, venue: str, asset: str, bucket: Bucket = Bucket.AVAILABLE) -> Account:
        """The account holding ``asset`` on ``venue`` in ``bucket``."""
        if not venue:
            raise LedgerError("venue account needs a venue name")
        return cls(asset=asset, venue=venue, bucket=str(bucket))

    @classmethod
    def system(cls, kind: SystemAccount, asset: str) -> Account:
        """The system account ``<kind>:<asset>``."""
        return cls(asset=asset, venue="", bucket=str(kind))

    @property
    def is_system(self) -> bool:
        """True for ``equity``, ``fees`` and ``pnl`` accounts."""
        return not self.venue

    def __str__(self) -> str:
        if self.is_system:
            return f"{self.bucket}:{self.asset}"
        return f"{self.venue}:{self.asset}:{self.bucket}"


@dataclass(frozen=True, slots=True)
class Entry:
    """One line of a transaction. Positive ``amount`` debits, negative credits."""

    account: Account
    amount: Decimal


@dataclass(frozen=True, slots=True)
class Transaction:
    """A balanced set of entries recorded atomically under a unique id.

    A transaction with no entries is allowed: it records that an event (such
    as a fill that netted to nothing) was processed, so it stays idempotent.
    """

    id: str
    entries: tuple[Entry, ...]
    ts_ns: int = 0
    memo: str = ""
    refs: dict[str, str] = field(default_factory=dict, compare=False, hash=False)
    """Free-form references such as the fill or reservation id, for audit."""

    @exactly
    def imbalance(self) -> dict[str, Decimal]:
        """Sum of entries per asset, only where it is not zero."""
        totals: dict[str, Decimal] = defaultdict(Decimal)
        for entry in self.entries:
            totals[entry.account.asset] += entry.amount
        return {asset: amount for asset, amount in totals.items() if amount != ZERO}

    @property
    def assets(self) -> frozenset[str]:
        """Every asset this transaction touches."""
        return frozenset(entry.account.asset for entry in self.entries)


def transfer(debit: Account, credit: Account, amount: Decimal) -> tuple[Entry, Entry]:
    """Two entries moving ``amount`` from ``credit`` into ``debit`` (same asset)."""
    if debit.asset != credit.asset:
        raise LedgerError(f"transfer between different assets: {debit} and {credit}")
    return Entry(debit, amount), Entry(credit, -amount)


class Ledger:
    """An in-memory, append-only double-entry journal with running balances.

    ``post`` validates and records a transaction; balances are kept up to date
    incrementally and ``reconcile`` checks them against a full recomputation
    from the journal.
    """

    def __init__(self) -> None:
        self._journal: list[Transaction] = []
        self._by_id: dict[str, Transaction] = {}
        self._balances: dict[Account, Decimal] = {}

    # -- writing -----------------------------------------------------------

    @exactly
    def post(self, tx: Transaction) -> bool:
        """Validate and record ``tx``.

        Returns True when recorded and False when a transaction with the same
        id already exists (a no-op). Raises :class:`LedgerError` when the
        transaction is malformed or unbalanced; nothing is recorded then.
        """
        if not tx.id:
            raise LedgerError("transaction id must not be empty")
        existing = self._by_id.get(tx.id)
        if existing is not None:
            if existing.entries != tx.entries:
                log.warning("ledger_duplicate_id_differs", tx_id=tx.id)
            return False
        self._validate(tx)
        for entry in tx.entries:
            self._balances[entry.account] = self._balances.get(entry.account, ZERO) + entry.amount
        self._journal.append(tx)
        self._by_id[tx.id] = tx
        return True

    @staticmethod
    def _validate(tx: Transaction) -> None:
        for entry in tx.entries:
            if not isinstance(entry.amount, Decimal):
                raise LedgerError(f"transaction {tx.id}: amount for {entry.account} is not a Decimal")
            if not entry.amount.is_finite():
                raise LedgerError(f"transaction {tx.id}: amount for {entry.account} is not finite")
            if entry.amount == ZERO:
                raise LedgerError(f"transaction {tx.id}: zero amount for {entry.account}")
        imbalance = tx.imbalance()
        if imbalance:
            detail = ", ".join(f"{asset} {amount}" for asset, amount in sorted(imbalance.items()))
            raise LedgerError(f"transaction {tx.id} is unbalanced: {detail}")

    @classmethod
    def replay(cls, transactions: Iterable[Transaction]) -> Ledger:
        """Rebuild a ledger from a journal, for example after a restart."""
        ledger = cls()
        for tx in transactions:
            ledger.post(tx)
        return ledger

    # -- reading -----------------------------------------------------------

    def has(self, tx_id: str) -> bool:
        """True when a transaction with this id was posted."""
        return tx_id in self._by_id

    def get(self, tx_id: str) -> Transaction | None:
        """The transaction with this id, if posted."""
        return self._by_id.get(tx_id)

    @property
    def journal(self) -> tuple[Transaction, ...]:
        """Every posted transaction, oldest first."""
        return tuple(self._journal)

    def __len__(self) -> int:
        return len(self._journal)

    def __iter__(self) -> Iterator[Transaction]:
        return iter(tuple(self._journal))

    def balance(self, account: Account) -> Decimal:
        """Signed balance of ``account``: debits minus credits."""
        return self._balances.get(account, ZERO)

    def venue_balance(self, venue: str, asset: str, bucket: Bucket = Bucket.AVAILABLE) -> Decimal:
        """Balance of the ``(venue, asset, bucket)`` account."""
        return self._balances.get(Account.on_venue(venue, asset, bucket), ZERO)

    def balances(self, *, include_zero: bool = False) -> dict[Account, Decimal]:
        """Every account's balance, sorted by account."""
        return {account: amount for account, amount in sorted(self._balances.items()) if include_zero or amount != ZERO}

    def venue_accounts(self) -> dict[Account, Decimal]:
        """Non-zero balances of venue accounts only."""
        return {account: amount for account, amount in self.balances().items() if not account.is_system}

    # -- checks ------------------------------------------------------------

    @exactly
    def trial_balance(self) -> dict[str, Decimal]:
        """Sum of every account balance per asset, only where it is not zero.

        In a healthy ledger this is always empty.
        """
        totals: dict[str, Decimal] = defaultdict(Decimal)
        for account, amount in self._balances.items():
            totals[account.asset] += amount
        return {asset: amount for asset, amount in sorted(totals.items()) if amount != ZERO}

    @exactly
    def reconcile(self) -> list[str]:
        """Describe every inconsistency found. Empty means the books are healthy.

        Checks that every asset balances, that the running balances equal a
        full recomputation from the journal, and that no venue account is
        negative (a venue never lets a balance go below zero).
        """
        problems: list[str] = []
        for asset, amount in self.trial_balance().items():
            problems.append(f"trial balance for {asset} is off by {amount}")
        recomputed: dict[Account, Decimal] = defaultdict(Decimal)
        for tx in self._journal:
            for entry in tx.entries:
                recomputed[entry.account] += entry.amount
        for account in sorted(set(recomputed) | set(self._balances)):
            running = self._balances.get(account, ZERO)
            expected = recomputed.get(account, ZERO)
            if running != expected:
                problems.append(f"balance of {account} is {running} but the journal gives {expected}")
        for account, amount in sorted(self._balances.items()):
            if not account.is_system and amount < ZERO:
                problems.append(f"venue account {account} is negative: {amount}")
        return problems
