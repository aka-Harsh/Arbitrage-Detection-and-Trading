from __future__ import annotations

from decimal import Decimal

import pytest

from arbiter.config.schema import AppConfig, FeeConfig, VenueConfig
from arbiter.contracts import FeeModel
from arbiter.core.enums import AssetClass, InstrumentKind, LiquidityRole
from arbiter.core.models import Instrument
from arbiter.fees.model import ConfiguredFeeModel
from tests.conftest import make_instrument

D = Decimal


def _model() -> ConfiguredFeeModel:
    return ConfiguredFeeModel(
        {
            "alpha": FeeConfig(maker=D("0.001"), taker=D("0.002"), withdrawal={"XBT": D("0.0005"), "USDT": D("1")}),
            "kalshi": FeeConfig(maker=D("0"), taker=D("0.07")),
            "betfair": FeeConfig(maker=D("0"), taker=D("0"), settlement=D("0.05")),
        },
        {"kalshi": {"fee_formula": "kalshi"}},
    )


def _outcome(venue: str) -> Instrument:
    return make_instrument(
        venue=venue,
        symbol="X",
        base="OUTCOME",
        quote="USD",
        kind=InstrumentKind.OUTCOME,
        asset_class=AssetClass.PREDICTION,
    )


def test_protocol() -> None:
    assert isinstance(_model(), FeeModel)


def test_rate_by_role() -> None:
    inst = make_instrument()
    assert _model().rate(inst) == D("0.002")
    assert _model().rate(inst, LiquidityRole.MAKER) == D("0.001")


def test_standard_trade_fee() -> None:
    inst = make_instrument()
    assert _model().trade_fee(inst, D("2"), D("100")) == D("0.4")
    assert _model().trade_fee(inst, D("2"), D("100"), LiquidityRole.MAKER) == D("0.2")


def test_contract_size_and_inverse() -> None:
    lin = make_instrument(contract_size=D("0.01"))
    assert _model().trade_fee(lin, D("100"), D("50000")) == D("100") * D("0.01") * D("50000") * D("0.002")
    inv = make_instrument(contract_size=D("100"), is_inverse=True)
    assert _model().trade_fee(inv, D("10"), D("50000")) == D("1000") * D("0.002")


def test_unknown_venue_is_pessimistic() -> None:
    inst = make_instrument(venue="nowhere")
    assert _model().rate(inst) == D("0.005")
    assert _model().trade_fee(inst, D("1"), D("100")) == D("0.5")


def test_negative_inputs_rejected() -> None:
    with pytest.raises(ValueError):
        _model().trade_fee(make_instrument(), D("-1"), D("100"))


def test_kalshi_formula_rounds_up_to_cent() -> None:
    inst = _outcome("kalshi")
    m = _model()
    assert m.trade_fee(inst, D("100"), D("0.5")) == D("1.75")  # exactly 0.07*100*0.25
    assert m.trade_fee(inst, D("1"), D("0.5")) == D("0.02")  # 0.0175 rounds up
    assert m.trade_fee(inst, D("10"), D("0.33")) == D("0.16")  # 0.15477 rounds up
    assert m.trade_fee(inst, D("10"), D("1")) == D("0")
    assert m.trade_fee(inst, D("0"), D("0.5")) == D("0")
    assert m.trade_fee(inst, D("10"), D("0.5"), LiquidityRole.MAKER) == D("0")
    assert m.rate(inst) == D("0.07")
    with pytest.raises(ValueError):
        m.trade_fee(inst, D("1"), D("1.5"))


def test_settlement_fee_on_winnings() -> None:
    m = _model()
    bf = _outcome("betfair")
    assert m.settlement_fee(bf, payout=D("100"), cost=D("60")) == D("2")
    assert m.settlement_fee(bf, payout=D("50"), cost=D("60")) == D("0")
    assert m.settlement_fee(bf, payout=D("0"), cost=D("60")) == D("0")
    assert m.settlement_fee(_outcome("kalshi"), D("100"), D("60")) == D("0")
    assert m.settlement_fee(make_instrument(venue="betfair"), D("100"), D("60")) == D("0")


def test_withdrawal_fee() -> None:
    m = _model()
    assert m.withdrawal_fee("alpha", "BTC") == D("0.0005")  # XBT alias canonicalised
    assert m.withdrawal_fee("alpha", "usdt") == D("1")
    assert m.withdrawal_fee("alpha", "ETH") is None
    assert m.withdrawal_fee("nowhere", "BTC") is None


def test_from_config() -> None:
    cfg = AppConfig(
        venues={
            "kalshi": VenueConfig(fees=FeeConfig(taker=D("0.07")), options={"fee_formula": "kalshi"}),
            "alpha": VenueConfig(fees=FeeConfig(taker=D("0.003"))),
        }
    )
    m = ConfiguredFeeModel.from_config(cfg)
    assert m.trade_fee(_outcome("kalshi"), D("100"), D("0.5")) == D("1.75")
    assert m.rate(make_instrument()) == D("0.003")
