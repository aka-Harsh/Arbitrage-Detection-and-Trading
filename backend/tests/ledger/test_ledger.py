from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from arbiter.ledger.ledger import (
    Account,
    Bucket,
    Entry,
    Ledger,
    LedgerError,
    SystemAccount,
    Transaction,
    transfer,
)

ALPHA_USD = Account.on_venue("alpha", "USD")
ALPHA_USD_RESERVED = Account.on_venue("alpha", "USD", Bucket.RESERVED)
EQUITY_USD = Account.system(SystemAccount.EQUITY, "USD")


def seed_tx(tx_id: str = "seed", amount: str = "100") -> Transaction:
    return Transaction(id=tx_id, entries=transfer(ALPHA_USD, EQUITY_USD, Decimal(amount)))


def test_account_names_and_validation() -> None:
    assert str(ALPHA_USD) == "alpha:USD:available"
    assert str(EQUITY_USD) == "equity:USD"
    assert EQUITY_USD.is_system
    assert not ALPHA_USD.is_system
    with pytest.raises(LedgerError):
        Account(asset="USD", venue="alpha", bucket="nonsense")
    with pytest.raises(LedgerError):
        Account(asset="USD", venue="", bucket="available")
    with pytest.raises(LedgerError):
        Account.on_venue("alpha", "")
    with pytest.raises(LedgerError):
        transfer(ALPHA_USD, Account.system(SystemAccount.EQUITY, "BTC"), Decimal(1))


def test_post_balanced_transaction_updates_balances() -> None:
    ledger = Ledger()
    assert ledger.post(seed_tx())
    assert ledger.balance(ALPHA_USD) == Decimal(100)
    assert ledger.balance(EQUITY_USD) == Decimal(-100)
    assert ledger.venue_balance("alpha", "USD") == Decimal(100)
    assert ledger.trial_balance() == {}
    assert ledger.reconcile() == []
    assert len(ledger) == 1
    assert ledger.has("seed")
    assert ledger.get("seed") is not None


def test_posting_same_id_twice_is_a_noop() -> None:
    ledger = Ledger()
    assert ledger.post(seed_tx())
    assert not ledger.post(seed_tx())
    assert not ledger.post(seed_tx(amount="999"))  # different content, same id: still a no-op
    assert ledger.balance(ALPHA_USD) == Decimal(100)
    assert len(ledger) == 1


def test_unbalanced_transaction_is_rejected_and_not_recorded() -> None:
    ledger = Ledger()
    bad = Transaction(id="bad", entries=(Entry(ALPHA_USD, Decimal(5)), Entry(EQUITY_USD, Decimal(-4))))
    with pytest.raises(LedgerError, match="unbalanced"):
        ledger.post(bad)
    assert not ledger.has("bad")
    assert ledger.balances() == {}


def test_balance_is_per_asset_not_in_total() -> None:
    ledger = Ledger()
    tx = Transaction(
        id="cross",
        entries=(
            Entry(Account.on_venue("alpha", "BTC"), Decimal(1)),
            Entry(Account.system(SystemAccount.EQUITY, "USD"), Decimal(-1)),
        ),
    )
    with pytest.raises(LedgerError, match="unbalanced"):
        ledger.post(tx)


@pytest.mark.parametrize("amount", [Decimal(0), Decimal("NaN"), Decimal("Infinity")])
def test_zero_and_non_finite_amounts_are_rejected(amount: Decimal) -> None:
    ledger = Ledger()
    tx = Transaction(id="x", entries=(Entry(ALPHA_USD, amount), Entry(EQUITY_USD, -amount)))
    with pytest.raises(LedgerError):
        ledger.post(tx)


def test_empty_id_is_rejected_and_empty_marker_transaction_is_allowed() -> None:
    ledger = Ledger()
    with pytest.raises(LedgerError):
        ledger.post(Transaction(id="", entries=()))
    assert ledger.post(Transaction(id="marker", entries=()))
    assert ledger.has("marker")


def test_reconcile_reports_negative_venue_balance_and_tampering() -> None:
    ledger = Ledger()
    ledger.post(Transaction(id="overdraw", entries=transfer(EQUITY_USD, ALPHA_USD, Decimal(3))))
    problems = ledger.reconcile()
    assert any("negative" in p for p in problems)
    ledger._balances[ALPHA_USD] += Decimal(1)  # simulate corruption of the running balances
    problems = ledger.reconcile()
    assert any("journal gives" in p for p in problems)
    assert any("trial balance for USD" in p for p in problems)
    assert ledger.trial_balance() == {"USD": Decimal(1)}


def test_replay_rebuilds_identical_balances() -> None:
    ledger = Ledger()
    ledger.post(seed_tx())
    ledger.post(Transaction(id="r1", entries=transfer(ALPHA_USD_RESERVED, ALPHA_USD, Decimal(30))))
    rebuilt = Ledger.replay(ledger.journal + ledger.journal)
    assert rebuilt.balances() == ledger.balances()
    assert len(rebuilt) == len(ledger)
    assert [tx.id for tx in rebuilt] == ["seed", "r1"]


def test_balances_filter_and_venue_accounts() -> None:
    ledger = Ledger()
    ledger.post(seed_tx())
    ledger.post(Transaction(id="back", entries=transfer(EQUITY_USD, ALPHA_USD, Decimal(100))))
    assert ledger.balances() == {}
    assert ALPHA_USD in ledger.balances(include_zero=True)
    ledger.post(seed_tx("again", "7"))
    assert ledger.venue_accounts() == {ALPHA_USD: Decimal(7)}


# -- property-based ------------------------------------------------------------

ASSETS = ["USD", "USDT", "BTC", "ETH"]
VENUES = ["alpha", "beta", "gamma"]

amounts = st.decimals(min_value=Decimal("0.00000001"), max_value=Decimal("1000000"), places=8, allow_nan=False)
accounts = st.one_of(
    st.builds(Account.on_venue, st.sampled_from(VENUES), st.sampled_from(ASSETS), st.sampled_from(list(Bucket))),
    st.builds(Account.system, st.sampled_from(list(SystemAccount)), st.sampled_from(ASSETS)),
)


@st.composite
def balanced_transactions(draw: st.DrawFn) -> Transaction:
    """A transaction of 1-4 legs per asset, each leg a transfer between two accounts of that asset."""
    entries: list[Entry] = []
    for _ in range(draw(st.integers(min_value=1, max_value=4))):
        debit = draw(accounts)
        credit_choice = draw(accounts)
        credit = Account(asset=debit.asset, venue=credit_choice.venue, bucket=credit_choice.bucket)
        entries.extend(transfer(debit, credit, draw(amounts)))
    tx_id = draw(st.text(alphabet="abcdef0123456789", min_size=1, max_size=6))
    return Transaction(id=tx_id, entries=tuple(entries))


@settings(max_examples=200, deadline=None)
@given(st.lists(balanced_transactions(), max_size=40))
def test_property_ledger_always_balances(transactions: list[Transaction]) -> None:
    ledger = Ledger()
    for tx in transactions:
        ledger.post(tx)
    assert ledger.trial_balance() == {}
    assert [p for p in ledger.reconcile() if "negative" not in p] == []
    for asset in ASSETS:
        assert sum((amount for acc, amount in ledger.balances().items() if acc.asset == asset), Decimal(0)) == 0


@settings(max_examples=100, deadline=None)
@given(st.lists(balanced_transactions(), max_size=30), st.randoms(use_true_random=False))
def test_property_reposting_is_idempotent(transactions: list[Transaction], rnd: object) -> None:
    ledger = Ledger()
    for tx in transactions:
        ledger.post(tx)
    before = ledger.balances()
    count = len(ledger)
    replayed = list(transactions)
    rnd.shuffle(replayed)  # type: ignore[attr-defined]
    for tx in replayed:
        assert not ledger.post(tx)
    assert ledger.balances() == before
    assert len(ledger) == count


@settings(max_examples=100, deadline=None)
@given(balanced_transactions(), amounts, accounts)
def test_property_unbalanced_transactions_never_change_state(tx: Transaction, extra: Decimal, account: Account) -> None:
    ledger = Ledger()
    broken = Transaction(id=tx.id, entries=(*tx.entries, Entry(account, extra)))
    with pytest.raises(LedgerError):
        ledger.post(broken)
    assert len(ledger) == 0
    assert ledger.balances(include_zero=True) == {}
