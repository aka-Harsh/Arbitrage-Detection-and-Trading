from __future__ import annotations

import itertools
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from arbiter.config.schema import AppConfig, ExecutionConfig, VenueConfig
from arbiter.contracts import Portfolio
from arbiter.core.enums import AssetClass, InstrumentKind, LiquidityRole, Side
from arbiter.core.models import Fill, Instrument
from arbiter.ledger.ledger import Account, Bucket, SystemAccount
from arbiter.ledger.portfolio import PaperPortfolio, holding_asset, settle_asset
from tests.conftest import T0, make_instrument
from tests.execution.fakes import FakeFees, FakeFx

D = Decimal
_ids = itertools.count()

SPOT = make_instrument(venue="alpha", symbol="BTCUSDT", base="BTC", quote="USDT")
PERP = make_instrument(
    venue="alpha", symbol="BTC-PERP", base="BTC", quote="USDT", kind=InstrumentKind.PERPETUAL, settle="USDT"
)
INVERSE = make_instrument(
    venue="alpha",
    symbol="BTCUSD-INV",
    base="BTC",
    quote="USD",
    kind=InstrumentKind.PERPETUAL,
    is_inverse=True,
    contract_size=D(100),
)
YES = Instrument(
    venue="alpha",
    symbol="ELECTION-YES",
    kind=InstrumentKind.OUTCOME,
    asset_class=AssetClass.PREDICTION,
    base="OUTCOME",
    quote="USD",
    event_key="election",
    outcome_key="YES",
)


def make_portfolio(**kwargs: object) -> PaperPortfolio:
    config = ExecutionConfig(
        starting_balances={"alpha": {"USDT": D(100_000), "BTC": D(2), "USD": D(10_000), "BNB": D(10)}},
        default_balances={"usdt": D(500)},
    )
    return PaperPortfolio(config, ["alpha", "beta"], **kwargs)  # type: ignore[arg-type]


def fill(
    instrument: Instrument,
    side: Side,
    qty: str,
    price: str,
    fee: str = "0",
    fee_ccy: str | None = None,
    fill_id: str | None = None,
) -> Fill:
    return Fill(
        id=fill_id or f"f{next(_ids)}",
        opportunity_id="opp",
        leg_index=0,
        venue=instrument.venue,
        symbol=instrument.symbol,
        side=side,
        qty=D(qty),
        price=D(price),
        fee=D(fee),
        fee_ccy=fee_ccy or instrument.quote,
        liquidity=LiquidityRole.TAKER,
        ts_ns=T0,
    )


def assert_healthy(portfolio: PaperPortfolio) -> None:
    assert portfolio.trial_balance() == {}
    assert portfolio.reconcile() == []


def test_implements_portfolio_protocol() -> None:
    assert isinstance(make_portfolio(), Portfolio)


def test_seeds_explicit_and_default_balances_with_canonical_assets() -> None:
    portfolio = make_portfolio()
    assert portfolio.available("alpha", "USDT") == D(100_000)
    assert portfolio.available("alpha", "BTC") == D(2)
    assert portfolio.available("beta", "USDT") == D(500)  # default_balances, alias upper-cased
    assert portfolio.balances()["beta"] == {"USDT": D(500)}
    assert portfolio.ledger.balance(Account.system(SystemAccount.EQUITY, "USDT")) == D(-100_500)
    assert_healthy(portfolio)


def test_from_app_config_seeds_only_enabled_venues() -> None:
    config = AppConfig(
        venues={"alpha": VenueConfig(), "off": VenueConfig(enabled=False)},
        execution=ExecutionConfig(default_balances={"USD": D(10)}),
    )
    portfolio = PaperPortfolio.from_app_config(config)
    assert portfolio.venues == ("alpha",)
    assert set(portfolio.balances()) == {"alpha"}


def test_negative_starting_balance_is_refused() -> None:
    with pytest.raises(ValueError):
        PaperPortfolio(ExecutionConfig(default_balances={"USD": D(-1)}), ["alpha"])


def test_invalid_leverage_is_refused() -> None:
    with pytest.raises(ValueError):
        make_portfolio(leverage=D(0))


def test_reserve_and_release() -> None:
    portfolio = make_portfolio()
    assert portfolio.reserve("r1", "alpha", "USDT", D(60_000))
    assert portfolio.available("alpha", "USDT") == D(40_000)
    assert portfolio.reserved("alpha", "USDT") == D(60_000)
    assert not portfolio.reserve("r2", "alpha", "USDT", D(40_001))  # cannot double-spend
    assert portfolio.reserve("r1", "alpha", "BTC", D("0.5"))  # same id, another asset
    assert portfolio.reservation("r1") == {("alpha", "USDT"): D(60_000), ("alpha", "BTC"): D("0.5")}
    assert portfolio.balances()["alpha"]["USDT"] == D(100_000)  # totals include reserved funds
    assert_healthy(portfolio)
    portfolio.release("r1")
    portfolio.release("r1")  # second release is a no-op
    portfolio.release("unknown")
    assert portfolio.available("alpha", "USDT") == D(100_000)
    assert portfolio.reserved("alpha", "BTC") == D(0)
    assert portfolio.reserve("zero", "alpha", "USDT", D(0))
    with pytest.raises(ValueError):
        portfolio.reserve("neg", "alpha", "USDT", D(-1))
    assert_healthy(portfolio)


def test_spot_buy_and_sell_move_base_quote_and_fees() -> None:
    portfolio = make_portfolio()
    portfolio.apply_fill(fill(SPOT, Side.BUY, "0.5", "60000", fee="30"), SPOT)
    assert portfolio.available("alpha", "BTC") == D("2.5")
    assert portfolio.available("alpha", "USDT") == D(100_000) - D(30_000) - D(30)
    portfolio.apply_fill(fill(SPOT, Side.SELL, "1", "61000", fee="61"), SPOT)
    assert portfolio.available("alpha", "BTC") == D("1.5")
    assert portfolio.available("alpha", "USDT") == D(69_970) + D(61_000) - D(61)
    assert portfolio.ledger.balance(Account.system(SystemAccount.FEES, "USDT")) == D(91)
    assert_healthy(portfolio)


def test_fee_in_third_currency() -> None:
    portfolio = make_portfolio()
    portfolio.apply_fill(fill(SPOT, Side.BUY, "0.1", "60000", fee="0.02", fee_ccy="BNB"), SPOT)
    assert portfolio.available("alpha", "BNB") == D("9.98")
    assert portfolio.available("alpha", "USDT") == D(94_000)
    assert portfolio.ledger.balance(Account.system(SystemAccount.FEES, "BNB")) == D("0.02")
    assert_healthy(portfolio)


def test_apply_fill_is_idempotent() -> None:
    portfolio = make_portfolio()
    f = fill(SPOT, Side.BUY, "0.5", "60000", fee="30")
    portfolio.apply_fill(f, SPOT)
    snapshot = portfolio.balances()
    journal = len(portfolio.ledger)
    portfolio.apply_fill(f, SPOT)
    portfolio.apply_fill(f, SPOT)
    assert portfolio.balances() == snapshot
    assert len(portfolio.ledger) == journal
    assert portfolio.has_fill(f.id)


def test_fill_validation() -> None:
    portfolio = make_portfolio()
    with pytest.raises(ValueError):
        portfolio.apply_fill(fill(SPOT, Side.BUY, "0", "1"), SPOT)
    with pytest.raises(ValueError):
        portfolio.apply_fill(fill(SPOT, Side.BUY, "1", "1"), PERP)


def test_outcome_buy_then_win_pays_out_minus_settlement_fee() -> None:
    portfolio = make_portfolio(fees=FakeFees(settlement="0.05"))
    portfolio.apply_fill(fill(YES, Side.BUY, "100", "0.40", fee="0.5"), YES)
    assert portfolio.available("alpha", "USD") == D(10_000) - D(40) - D("0.5")
    assert portfolio.available("alpha", holding_asset(YES)) == D(100)
    position = portfolio.outcome_position("alpha", "ELECTION-YES")
    assert position is not None
    assert position.avg_cost == D("0.40")
    assert_healthy(portfolio)
    received = portfolio.settle_outcome("alpha", "ELECTION-YES", won=True)
    assert received == D(100) - D(60) * D("0.05")
    assert portfolio.available("alpha", "USD") == D(10_000) - D("40.5") + D(97)
    assert portfolio.available("alpha", holding_asset(YES)) == D(0)
    assert portfolio.outcome_positions() == []
    assert portfolio.settle_outcome("alpha", "ELECTION-YES", won=True) == D(0)  # settling twice does nothing
    assert_healthy(portfolio)


def test_outcome_lose_and_void() -> None:
    portfolio = make_portfolio()
    portfolio.apply_fill(fill(YES, Side.BUY, "10", "0.30"), YES)
    assert portfolio.settle_outcome("alpha", "ELECTION-YES", won=False) == D(0)
    assert portfolio.available("alpha", "USD") == D(9_997)
    portfolio.apply_fill(fill(YES, Side.BUY, "10", "0.25"), YES)
    assert portfolio.void_outcome("alpha", "ELECTION-YES") == D("2.50")
    assert portfolio.available("alpha", "USD") == D(9_997)
    assert portfolio.void_outcome("alpha", "ELECTION-YES") == D(0)
    assert_healthy(portfolio)


def test_outcome_partial_sell_reduces_cost_proportionally() -> None:
    portfolio = make_portfolio()
    portfolio.apply_fill(fill(YES, Side.BUY, "100", "0.40"), YES)
    portfolio.apply_fill(fill(YES, Side.SELL, "25", "0.50"), YES)
    position = portfolio.outcome_position("alpha", "ELECTION-YES")
    assert position is not None
    assert position.shares == D(75)
    assert position.cost == D(30)
    assert portfolio.reserve("sell", "alpha", holding_asset(YES), D(10))  # shares can be reserved to sell
    assert_healthy(portfolio)


def test_perp_open_increase_reduce_and_flip_with_leverage() -> None:
    portfolio = make_portfolio(leverage=D(4))
    portfolio.apply_fill(fill(PERP, Side.BUY, "1", "60000", fee="6"), PERP)
    pos = portfolio.position("alpha", "BTC-PERP")
    assert pos is not None
    assert (pos.size, pos.margin, pos.avg_entry) == (D(1), D(15_000), D(60_000))
    assert portfolio.ledger.venue_balance("alpha", "USDT", Bucket.MARGIN) == D(15_000)
    assert portfolio.available("alpha", "USDT") == D(100_000) - D(15_000) - D(6)
    assert portfolio.available("alpha", "BTC") == D(2)  # no base changes hands for a perpetual

    portfolio.apply_fill(fill(PERP, Side.BUY, "1", "62000"), PERP)
    pos = portfolio.position("alpha", "BTC-PERP")
    assert pos is not None
    assert pos.avg_entry == D(61_000)
    assert pos.margin == D(30_500)

    portfolio.apply_fill(fill(PERP, Side.SELL, "0.5", "63000"), PERP)  # realise (63000 - 61000) × 0.5
    pos = portfolio.position("alpha", "BTC-PERP")
    assert pos is not None
    assert pos.size == D("1.5")
    assert pos.realized_pnl == D(1_000)
    assert pos.margin == D("22875")
    assert portfolio.available("alpha", "USDT") == D(100_000) - D(6) - D(22_875) + D(1_000)

    portfolio.apply_fill(fill(PERP, Side.SELL, "2", "59000"), PERP)  # close 1.5 at a loss, open 0.5 short
    pos = portfolio.position("alpha", "BTC-PERP")
    assert pos is not None
    assert pos.size == D("-0.5")
    assert pos.avg_entry == D(59_000)
    assert pos.realized_pnl == D(1_000) - D(3_000)
    assert pos.margin == D("7375")
    assert portfolio.available("alpha", "USDT") == D(100_000) - D(6) - D(2_000) - D("7375")
    assert_healthy(portfolio)

    portfolio.apply_fill(fill(PERP, Side.BUY, "0.5", "58000"), PERP)  # short closes with a 500 gain
    pos = portfolio.position("alpha", "BTC-PERP")
    assert pos is not None
    assert (pos.size, pos.margin, pos.cost) == (D(0), D(0), D(0))
    assert portfolio.positions() == []
    assert portfolio.available("alpha", "USDT") == D(100_000) - D(6) - D(1_500)
    assert_healthy(portfolio)


def test_inverse_perp_settles_in_base() -> None:
    portfolio = make_portfolio()
    assert settle_asset(INVERSE) == "BTC"
    portfolio.apply_fill(fill(INVERSE, Side.BUY, "100", "50000", fee="0.0002", fee_ccy="BTC"), INVERSE)
    pos = portfolio.position("alpha", "BTCUSD-INV")
    assert pos is not None
    assert pos.margin == D("0.2")  # 100 contracts × $100 / 50000
    assert pos.avg_entry == D(50_000)
    portfolio.apply_fill(fill(INVERSE, Side.SELL, "100", "40000"), INVERSE)
    pos = portfolio.position("alpha", "BTCUSD-INV")
    assert pos is not None
    assert pos.realized_pnl == D(10_000) * (D(1) / D(50_000) - D(1) / D(40_000))
    assert portfolio.available("alpha", "BTC") == D(2) - D("0.0002") + pos.realized_pnl
    assert_healthy(portfolio)


def test_funds_required_accounts_for_reducing_positions() -> None:
    portfolio = make_portfolio(leverage=D(2))
    assert portfolio.funds_required(SPOT, Side.BUY, D(1), D(100)) == ("USDT", D(100))
    assert portfolio.funds_required(SPOT, Side.SELL, D(1), D(100)) == ("BTC", D(1))
    assert portfolio.funds_required(YES, Side.SELL, D(5), D("0.4")) == (holding_asset(YES), D(5))
    assert portfolio.funds_required(PERP, Side.SELL, D(1), D(100)) == ("USDT", D(50))
    portfolio.apply_fill(fill(PERP, Side.BUY, "1", "100"), PERP)
    assert portfolio.funds_required(PERP, Side.SELL, D(1), D(100)) == ("USDT", D(0))
    assert portfolio.funds_required(PERP, Side.SELL, D(3), D(100)) == ("USDT", D(100))
    assert portfolio.funds_required(PERP, Side.BUY, D(1), D(100)) == ("USDT", D(50))


def test_funding_payments_and_idempotency() -> None:
    portfolio = make_portfolio()
    portfolio.apply_fill(fill(PERP, Side.BUY, "2", "50000"), PERP)
    before = portfolio.available("alpha", "USDT")
    paid = portfolio.apply_funding("alpha", "BTC-PERP", D("0.0001"), D(50_000), event_id="fund-1")
    assert paid == D(-10)
    assert portfolio.available("alpha", "USDT") == before - D(10)
    assert portfolio.apply_funding("alpha", "BTC-PERP", D("0.0001"), D(50_000), event_id="fund-1") == D(-10)
    assert portfolio.available("alpha", "USDT") == before - D(10)
    received = portfolio.apply_funding("alpha", "BTC-PERP", D("-0.0002"), D(50_000))
    assert received == D(20)
    pos = portfolio.position("alpha", "BTC-PERP")
    assert pos is not None
    assert pos.funding == D(10)
    assert portfolio.apply_funding("alpha", "NOPE", D("0.01"), D(1)) == D(0)
    assert_healthy(portfolio)


def test_short_receives_positive_funding() -> None:
    portfolio = make_portfolio()
    portfolio.apply_fill(fill(PERP, Side.SELL, "1", "50000"), PERP)
    assert portfolio.apply_funding("alpha", "BTC-PERP", D("0.0001"), D(50_000)) == D(5)


def test_equity_values_everything_in_report_currency() -> None:
    portfolio = PaperPortfolio(
        ExecutionConfig(starting_balances={"alpha": {"USDT": D(1_000), "BTC": D(1)}}),
        ["alpha"],
    )
    fx = FakeFx({"USDT": "0.999", "BTC": "60000"})
    assert portfolio.equity("USD", fx) == D(999) + D(60_000)
    portfolio.apply_fill(fill(YES, Side.BUY, "10", "0.5"), YES)  # outcome valued at cost
    assert portfolio.equity("USD", fx) == D(999) + D(60_000)  # USD -5, shares +5 at cost
    portfolio.apply_fill(fill(PERP, Side.BUY, "0.01", "50000"), PERP)  # margin 500 USDT, mark 60000/0.999
    mark = D(60_000) / D("0.999")
    expected = D(999) + D(60_000) + D("0.01") * (mark - D(50_000)) * D("0.999")
    assert portfolio.equity("USD", fx) == expected


def test_equity_is_none_when_a_rate_is_missing() -> None:
    portfolio = make_portfolio()
    assert portfolio.equity("USD", FakeFx({"USDT": "1", "BTC": "60000"})) is None  # BNB has no rate


def test_equity_falls_back_to_mark_price_for_positions() -> None:
    portfolio = PaperPortfolio(ExecutionConfig(starting_balances={"alpha": {"USDT": D(1_000)}}), ["alpha"])
    portfolio.apply_fill(fill(PERP, Side.BUY, "0.01", "50000"), PERP)
    fx = FakeFx({"USDT": "1"})
    assert portfolio.equity("USD", fx) is None
    portfolio.set_mark("alpha", "BTC-PERP", D(51_000))
    assert portfolio.equity("USD", fx) == D(1_010)


def test_transfers_are_in_transit_then_available() -> None:
    portfolio = make_portfolio()
    assert not portfolio.start_transfer("t0", "beta", "alpha", "USDT", D(600))
    assert portfolio.start_transfer("t1", "alpha", "beta", "USDT", D(1_000), fee=D(1))
    assert portfolio.start_transfer("t1", "alpha", "beta", "USDT", D(1_000), fee=D(1))  # duplicate: no-op
    assert portfolio.available("alpha", "USDT") == D(98_999)
    assert portfolio.available("beta", "USDT") == D(500)
    assert portfolio.balances()["beta"]["USDT"] == D(1_500)  # in transit counts towards the total
    assert len(portfolio.pending_transfers()) == 1
    assert_healthy(portfolio)
    assert portfolio.complete_transfer("t1")
    assert portfolio.complete_transfer("t1")
    assert not portfolio.complete_transfer("unknown")
    assert portfolio.available("beta", "USDT") == D(1_500)
    detail = portfolio.balance_detail()["beta"]["USDT"]
    assert detail["in_transit"] == D(0)
    assert detail["total"] == D(1_500)
    assert_healthy(portfolio)


def test_reconcile_detects_state_mismatch() -> None:
    portfolio = make_portfolio()
    portfolio.reserve("r1", "alpha", "USDT", D(10))
    portfolio._reservations["r1"][("alpha", "USDT")] = D(11)
    assert any("reserved" in problem for problem in portfolio.reconcile())


def test_reset_restores_opening_balances() -> None:
    portfolio = make_portfolio()
    portfolio.apply_fill(fill(PERP, Side.BUY, "1", "100"), PERP)
    portfolio.reserve("r", "alpha", "USDT", D(5))
    portfolio.reset()
    assert portfolio.available("alpha", "USDT") == D(100_000)
    assert portfolio.positions() == []
    assert_healthy(portfolio)


# -- property-based ------------------------------------------------------------

INSTRUMENTS = [SPOT, PERP, INVERSE, YES]
prices = st.decimals(min_value=D("0.01"), max_value=D("0.99"), places=2)
qtys = st.decimals(min_value=D("0.001"), max_value=D("5"), places=3)


@st.composite
def operations(draw: st.DrawFn) -> tuple[str, object]:
    kind = draw(st.sampled_from(["fill", "fill", "fill", "reserve", "release", "funding", "settle"]))
    if kind == "fill":
        instrument = draw(st.sampled_from(INSTRUMENTS))
        side = draw(st.sampled_from(list(Side)))
        if instrument is YES:
            side = Side.BUY if draw(st.booleans()) else side
        price = draw(prices) * (D(1) if instrument is YES else D(100_000))
        fee = draw(st.decimals(min_value=D(0), max_value=D(1), places=4))
        return kind, fill(instrument, side, str(draw(qtys)), str(price), str(fee), fee_ccy=settle_or_quote(instrument))
    if kind == "reserve":
        return kind, (draw(st.sampled_from(["r1", "r2"])), draw(st.sampled_from(["USDT", "BTC"])), draw(qtys))
    if kind == "release":
        return kind, draw(st.sampled_from(["r1", "r2"]))
    if kind == "funding":
        instrument = draw(st.sampled_from([PERP, INVERSE]))
        rate = draw(st.decimals(min_value=D("-0.001"), max_value=D("0.001"), places=6))
        return kind, (instrument, rate)
    return kind, draw(st.booleans())


def settle_or_quote(instrument: Instrument) -> str:
    return settle_asset(instrument) if instrument.kind is InstrumentKind.PERPETUAL else instrument.quote


def rich_portfolio() -> PaperPortfolio:
    config = ExecutionConfig(
        starting_balances={"alpha": {"USDT": D(10) ** 9, "BTC": D(10) ** 6, "USD": D(10) ** 9}},
    )
    return PaperPortfolio(config, ["alpha"], fees=FakeFees(settlement="0.02"), leverage=D(3))


def run(portfolio: PaperPortfolio, ops: list[tuple[str, object]]) -> list[Fill]:
    fills: list[Fill] = []
    for kind, payload in ops:
        if kind == "fill":
            assert isinstance(payload, Fill)
            instrument = next(i for i in INSTRUMENTS if i.symbol == payload.symbol)
            outcome = portfolio.outcome_position("alpha", YES.symbol)
            if instrument is YES and payload.side is Side.SELL and (outcome is None or outcome.shares < payload.qty):
                continue  # a venue never lets you sell shares you do not hold
            portfolio.apply_fill(payload, instrument)
            fills.append(payload)
        elif kind == "reserve":
            rid, asset, amount = payload  # type: ignore[misc]
            portfolio.reserve(rid, "alpha", asset, amount)
        elif kind == "release":
            portfolio.release(str(payload))
        elif kind == "funding":
            instrument, rate = payload  # type: ignore[misc]
            portfolio.apply_funding("alpha", instrument.symbol, rate, D(50_000))
        else:
            portfolio.settle_outcome("alpha", YES.symbol, won=bool(payload))
    return fills


@settings(max_examples=150, deadline=None)
@given(st.lists(operations(), max_size=40))
def test_property_portfolio_books_always_balance(ops: list[tuple[str, object]]) -> None:
    portfolio = rich_portfolio()
    run(portfolio, ops)
    assert_healthy(portfolio)


@settings(max_examples=150, deadline=None)
@given(st.lists(operations(), max_size=40), st.randoms(use_true_random=False))
def test_property_fills_are_idempotent(ops: list[tuple[str, object]], rnd: object) -> None:
    portfolio = rich_portfolio()
    fills = run(portfolio, ops)
    balances = portfolio.balances()
    positions = portfolio.positions()
    journal = len(portfolio.ledger)
    duplicates = list(fills)
    rnd.shuffle(duplicates)  # type: ignore[attr-defined]
    for f in duplicates:
        instrument = next(i for i in INSTRUMENTS if i.symbol == f.symbol)
        portfolio.apply_fill(f, instrument)
    assert portfolio.balances() == balances
    assert portfolio.positions() == positions
    assert len(portfolio.ledger) == journal
    assert_healthy(portfolio)
