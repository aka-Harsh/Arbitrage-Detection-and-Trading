from __future__ import annotations

from arbiter.config.schema import StrategyConfig
from arbiter.core.enums import InstrumentKind, Side, StrategyKind
from arbiter.core.models import FundingUpdate
from arbiter.strategies.funding import FundingStrategy

from .fakes import NS_MS, T0, D, Env, FakeFees, book, inst

PERP = InstrumentKind.PERPETUAL


def cfg(**params: object) -> StrategyConfig:
    return StrategyConfig(
        min_net_profit=D("0.1"),
        min_net_bps=D("2"),
        max_notional=D("2000"),
        params={"min_annualised_pct": "10", "hold_hours": 24, **params},
    )


def fund(venue: str, symbol: str, rate: str, interval: int = 28_800, ts: int = T0, **kw: object) -> FundingUpdate:
    return FundingUpdate(venue=venue, symbol=symbol, rate=D(rate), interval_s=interval, recv_ts_ns=ts, **kw)  # type: ignore[arg-type]


def spot_perp_env(**kw: object) -> Env:
    instruments = [
        inst("alpha", "BTCUSDT", "BTC", "USDT"),
        inst("beta", "BTC-PERP", "BTC", "USDT", kind=PERP, lot_size=D("0.001"), min_qty=D("0.001")),
    ]
    kw.setdefault("config", cfg())
    kw.setdefault("fees", FakeFees("0.0002"))
    kw.setdefault("default_balance", "100000")
    env = Env(instruments, **kw)  # type: ignore[arg-type]
    env.put(book("alpha", "BTCUSDT", [("49990", "5")], [("50000", "5")]))
    env.put(book("beta", "BTC-PERP", [("50010", "5")], [("50020", "5")]))
    return env


def test_spot_perp_positive_funding_is_profitable() -> None:
    env = spot_perp_env()
    (opp,) = FundingStrategy(env.ctx).on_funding(fund("beta", "BTC-PERP", "0.001"))
    assert opp.strategy is StrategyKind.FUNDING
    spot, perp = opp.legs
    assert (spot.symbol, spot.side) == ("BTCUSDT", Side.BUY)
    assert (perp.symbol, perp.side) == ("BTC-PERP", Side.SELL)
    assert spot.qty == perp.qty == D("0.033")
    assert opp.meta["mode"] == "spot_perp"
    assert opp.meta["hold_hours"] == "24"
    expected = D(opp.meta["expected_funding"])
    assert expected == D("0.033") * D("50015") * D("0.001") * 3  # three 8h payments over 24h
    assert opp.costs.gross == expected
    assert opp.costs.fees > 0
    assert opp.net_profit > 0
    assert D(opp.meta["annualised_pct"]) >= 10
    assert opp.expires_ns is not None
    assert opp.expires_ns > opp.detected_ns


def test_negative_funding_has_no_spot_perp_trade() -> None:
    env = spot_perp_env()
    assert FundingStrategy(env.ctx).on_funding(fund("beta", "BTC-PERP", "-0.001")) == []


def test_below_min_annualised_rejected() -> None:
    env = spot_perp_env()
    assert FundingStrategy(env.ctx).on_funding(fund("beta", "BTC-PERP", "0.00002")) == []


def test_round_trip_fees_can_erase_funding() -> None:
    env = spot_perp_env(fees=FakeFees("0.002"))
    assert FundingStrategy(env.ctx).on_funding(fund("beta", "BTC-PERP", "0.0004")) == []


def test_stale_funding_data_rejected() -> None:
    env = spot_perp_env()
    strat = FundingStrategy(env.ctx)
    update = fund("beta", "BTC-PERP", "0.001")
    env.clock.advance_to(T0 + 1_000_000 * NS_MS)
    env.put(book("alpha", "BTCUSDT", [("49990", "5")], [("50000", "5")], ts=env.clock.now_ns()))
    env.put(book("beta", "BTC-PERP", [("50010", "5")], [("50020", "5")], ts=env.clock.now_ns()))
    assert strat.on_funding(update) == []


def test_stale_book_rejected() -> None:
    env = spot_perp_env()
    env.clock.advance_to(T0 + 5_000 * NS_MS)
    assert FundingStrategy(env.ctx).on_funding(fund("beta", "BTC-PERP", "0.001", ts=env.clock.now_ns())) == []


def test_intervals_are_normalised() -> None:
    a = FundingStrategy(spot_perp_env().ctx).on_funding(fund("beta", "BTC-PERP", "0.001", 28_800))
    b = FundingStrategy(spot_perp_env().ctx).on_funding(fund("beta", "BTC-PERP", "0.000125", 3_600))
    assert a
    assert b
    assert a[0].costs.gross == b[0].costs.gross
    assert a[0].net_profit == b[0].net_profit


def test_predicted_rate_is_used_conservatively() -> None:
    env = spot_perp_env()
    assert FundingStrategy(env.ctx).on_funding(fund("beta", "BTC-PERP", "0.001", predicted_rate=D("0.00001"))) == []


def test_hold_hours_scales_funding() -> None:
    short = FundingStrategy(spot_perp_env(config=cfg(hold_hours=12)).ctx).on_funding(fund("beta", "BTC-PERP", "0.001"))
    long = FundingStrategy(spot_perp_env(config=cfg(hold_hours=48)).ctx).on_funding(fund("beta", "BTC-PERP", "0.001"))
    assert short
    assert long
    assert long[0].costs.gross == short[0].costs.gross * 4


def test_margin_balance_limits_size() -> None:
    env = spot_perp_env(balances={("beta", "USDT"): "40"}, default_balance="100000")
    (opp,) = FundingStrategy(env.ctx).on_funding(fund("beta", "BTC-PERP", "0.001"))
    # margin 20% of notional: 40 USDT supports 200 notional, 0.003 BTC
    assert opp.legs[1].qty == D("0.003")


def test_no_balance_rejected() -> None:
    env = spot_perp_env(balances={("alpha", "USDT"): "0"}, default_balance="100000")
    assert FundingStrategy(env.ctx).on_funding(fund("beta", "BTC-PERP", "0.001")) == []


def test_perp_perp_long_low_funding_short_high_funding() -> None:
    instruments = [
        inst("alpha", "BTC-PERP", "BTC", "USDT", kind=PERP, lot_size=D("0.001"), min_qty=D("0.001")),
        inst("beta", "BTC-PERP", "BTC", "USDT", kind=PERP, lot_size=D("0.001"), min_qty=D("0.001")),
    ]
    env = Env(instruments, config=cfg(), fees=FakeFees("0.0002"), default_balance="100000")
    env.put(book("alpha", "BTC-PERP", [("49995", "5")], [("50000", "5")]))
    env.put(book("beta", "BTC-PERP", [("50000", "5")], [("50005", "5")]))
    strat = FundingStrategy(env.ctx)
    assert strat.on_funding(fund("alpha", "BTC-PERP", "0.0001")) == []  # nothing known about beta yet
    (opp,) = strat.on_funding(fund("beta", "BTC-PERP", "0.0012"))
    long_leg, short_leg = opp.legs
    assert (long_leg.venue, long_leg.side) == ("alpha", Side.BUY)
    assert (short_leg.venue, short_leg.side) == ("beta", Side.SELL)
    assert opp.meta["mode"] == "perp_perp"
    assert opp.costs.funding > 0  # funding paid on the long perpetual
    assert D(opp.meta["expected_funding"]) == opp.costs.gross - opp.costs.funding


def test_perp_perp_equal_funding_no_trade() -> None:
    instruments = [
        inst("alpha", "BTC-PERP", "BTC", "USDT", kind=PERP, lot_size=D("0.001"), min_qty=D("0.001")),
        inst("beta", "BTC-PERP", "BTC", "USDT", kind=PERP, lot_size=D("0.001"), min_qty=D("0.001")),
    ]
    env = Env(instruments, config=cfg(), fees=FakeFees("0.0002"), default_balance="100000")
    env.put(book("alpha", "BTC-PERP", [("49995", "5")], [("50000", "5")]))
    env.put(book("beta", "BTC-PERP", [("50000", "5")], [("50005", "5")]))
    strat = FundingStrategy(env.ctx)
    strat.on_funding(fund("alpha", "BTC-PERP", "0.001"))
    assert strat.on_funding(fund("beta", "BTC-PERP", "0.001")) == []


def test_book_update_reevaluates_known_funding() -> None:
    env = spot_perp_env()
    strat = FundingStrategy(env.ctx)
    assert strat.on_funding(fund("beta", "BTC-PERP", "0.001"))
    spot_book = env.put(book("alpha", "BTCUSDT", [("49990", "5")], [("50000", "5")]))
    assert len(strat.on_book(spot_book)) == 1
    assert FundingStrategy(env.ctx).on_book(spot_book) == []  # no funding state yet


def test_missing_fx_rate_skips() -> None:
    env = spot_perp_env(fx={})
    assert FundingStrategy(env.ctx).on_funding(fund("beta", "BTC-PERP", "0.001")) == []
