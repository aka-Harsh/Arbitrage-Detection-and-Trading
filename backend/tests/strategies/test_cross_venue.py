from __future__ import annotations

from decimal import Decimal

from arbiter.config.schema import StrategyConfig
from arbiter.core.enums import InstrumentKind, OpportunityStatus, Side, StrategyKind, VenueState
from arbiter.strategies.cross_venue import CrossVenueStrategy

from .fakes import NS_MS, T0, D, Env, book, inst


def make_env(**kw: object) -> Env:
    instruments = [
        inst("alpha", "BTCUSDT", "BTC", "USDT"),
        inst("beta", "BTCUSDT", "BTC", "USDT"),
    ]
    kw.setdefault("default_balance", "1000000")
    return Env(instruments, **kw)  # type: ignore[arg-type]


def feed(env: Env, a_ask: str = "50000", b_bid: str = "50500", a_size: str = "1", b_size: str = "1"):  # type: ignore[no-untyped-def]
    a = env.put(book("alpha", "BTCUSDT", [("49990", "1")], [(a_ask, a_size)]))
    b = env.put(book("beta", "BTCUSDT", [(b_bid, b_size)], [("50510", "1")]))
    return a, b


def test_profitable_buy_alpha_sell_beta() -> None:
    env = make_env()
    a, _ = feed(env)
    opps = CrossVenueStrategy(env.ctx).on_book(a)
    assert len(opps) == 1
    opp = opps[0]
    assert opp.strategy is StrategyKind.CROSS_VENUE
    assert opp.status is OpportunityStatus.DETECTED
    buy, sell = opp.legs
    assert (buy.venue, buy.side) == ("alpha", Side.BUY)
    assert (sell.venue, sell.side) == ("beta", Side.SELL)
    assert buy.qty == sell.qty == D("0.02")  # max_notional 1000 / 50000
    assert opp.notional == D("1000")
    # gross 10, fees 0.001 * (1000 + 1010) = 2.01, latency small
    assert opp.costs.gross == D("10")
    assert opp.costs.fees == D("2.01")
    assert opp.net_profit == opp.costs.net
    assert D("7") < opp.net_profit < D("8")
    assert opp.data_ts_ns == T0
    assert 0 < opp.confidence <= 1


def test_triggering_either_side_finds_it() -> None:
    env = make_env()
    _, b = feed(env)
    opps = CrossVenueStrategy(env.ctx).on_book(b)
    assert [o.legs[0].venue for o in opps] == ["alpha"]


def test_unprofitable_after_fees() -> None:
    env = make_env()
    a, _ = feed(env, a_ask="50000", b_bid="50040")  # 8 bps gross, 20 bps fees
    assert CrossVenueStrategy(env.ctx).on_book(a) == []


def test_marginal_depth_stops_at_profitable_levels() -> None:
    env = make_env(config=StrategyConfig(max_notional=D("1000000"), min_net_profit=D("0.1"), min_net_bps=D("1")))
    a = env.put(book("alpha", "BTCUSDT", [("49990", "1")], [("50000", "0.5"), ("50600", "5")]))
    env.put(book("beta", "BTCUSDT", [("50500", "2")], [("50510", "1")]))
    opps = CrossVenueStrategy(env.ctx).on_book(a)
    assert len(opps) == 1
    assert opps[0].legs[0].qty == D("0.5")  # second ask level is worse than the bid


def test_depth_limited_size() -> None:
    env = make_env()
    a, _ = feed(env, a_size="0.005")
    (opp,) = CrossVenueStrategy(env.ctx).on_book(a)
    assert opp.legs[0].qty == D("0.005")
    assert opp.legs[0].price == D("50000")


def test_walks_multiple_levels_with_average_price() -> None:
    env = make_env(config=StrategyConfig(max_notional=D("100000"), min_net_profit=D("0.1"), min_net_bps=D("1")))
    a = env.put(book("alpha", "BTCUSDT", [("49990", "1")], [("50000", "0.1"), ("50100", "0.1")]))
    env.put(book("beta", "BTCUSDT", [("50600", "1")], [("50700", "1")]))
    (opp,) = CrossVenueStrategy(env.ctx).on_book(a)
    buy = opp.legs[0]
    assert buy.qty == D("0.2")
    assert buy.price == D("50050")
    assert buy.limit_price == D("50100")


def test_insufficient_quote_balance_reduces_size() -> None:
    env = make_env(balances={("alpha", "USDT"): "250"}, default_balance="1000000")
    a, _ = feed(env)
    (opp,) = CrossVenueStrategy(env.ctx).on_book(a)
    # 250 / 1.001 / 50000 = 0.004995..., floored to lot 0.0001
    assert opp.legs[0].qty == D("0.0049")
    spend = opp.legs[0].qty * opp.legs[0].price * (1 + opp.legs[0].fee_rate)
    assert spend <= D("250")


def test_no_quote_balance_means_no_opportunity() -> None:
    env = make_env(balances={("alpha", "USDT"): "0"})
    a, _ = feed(env)
    assert CrossVenueStrategy(env.ctx).on_book(a) == []


def test_no_base_balance_on_sell_venue_means_no_opportunity() -> None:
    env = make_env(balances={("beta", "BTC"): "0"})
    a, _ = feed(env)
    assert CrossVenueStrategy(env.ctx).on_book(a) == []


def test_base_balance_caps_sell_size() -> None:
    env = make_env(balances={("beta", "BTC"): "0.01"})
    a, _ = feed(env)
    (opp,) = CrossVenueStrategy(env.ctx).on_book(a)
    assert opp.legs[1].qty == D("0.01")


def test_stale_book_rejected() -> None:
    env = make_env()
    a, _ = feed(env)
    env.clock.advance_to(T0 + 4_000 * NS_MS)
    assert CrossVenueStrategy(env.ctx).on_book(a) == []


def test_stale_counterparty_rejected() -> None:
    env = make_env()
    feed(env)
    env.clock.advance_to(T0 + 2_000 * NS_MS)
    a2 = env.put(book("alpha", "BTCUSDT", [("49990", "1")], [("50000", "1")], ts=T0 + 2_000 * NS_MS))
    env.clock.advance_to(T0 + 3_500 * NS_MS)  # beta now 3.5 s old, alpha 1.5 s
    assert CrossVenueStrategy(env.ctx).on_book(a2) == []


def test_unhealthy_venue_rejected() -> None:
    env = make_env()
    a, _ = feed(env)
    env.health.states["beta"] = VenueState.DEGRADED
    assert CrossVenueStrategy(env.ctx).on_book(a) == []


def test_crossed_book_rejected() -> None:
    env = make_env()
    a, _ = feed(env)
    env.put(book("beta", "BTCUSDT", [("50600", "1")], [("50500", "1")]))
    assert CrossVenueStrategy(env.ctx).on_book(a) == []


def test_below_min_notional_rejected() -> None:
    env = make_env(balances={("alpha", "USDT"): "4"})
    a, _ = feed(env)
    assert CrossVenueStrategy(env.ctx).on_book(a) == []  # 0.00007 BTC would be below 5 USDT


def test_lot_size_rounding_can_kill_the_trade() -> None:
    instruments = [
        inst("alpha", "BTCUSDT", "BTC", "USDT", lot_size=D("0.01"), min_qty=D("0.01"), min_notional=D("1")),
        inst("beta", "BTCUSDT", "BTC", "USDT", lot_size=D("0.01"), min_qty=D("0.01"), min_notional=D("1")),
    ]
    env = Env(instruments, default_balance="1000000")
    a = env.put(book("alpha", "BTCUSDT", [("49990", "1")], [("50000", "0.009")]))
    env.put(book("beta", "BTCUSDT", [("50500", "1")], [("50510", "1")]))
    assert CrossVenueStrategy(env.ctx).on_book(a) == []  # 0.009 floors to zero


def test_threshold_bps_enforced() -> None:
    cfg = StrategyConfig(min_net_profit=D("0.1"), min_net_bps=D("500"))
    env = make_env(config=cfg)
    a, _ = feed(env)
    assert CrossVenueStrategy(env.ctx).on_book(a) == []


def test_threshold_profit_enforced() -> None:
    cfg = StrategyConfig(min_net_profit=D("50"), min_net_bps=D("1"))
    env = make_env(config=cfg)
    a, _ = feed(env)
    assert CrossVenueStrategy(env.ctx).on_book(a) == []


def test_disabled_strategy_returns_nothing() -> None:
    env = make_env(config=StrategyConfig(enabled=False))
    a, _ = feed(env)
    assert CrossVenueStrategy(env.ctx).on_book(a) == []


def test_quote_currency_conversion_to_report() -> None:
    # beta quotes BTC in EUR; EUR->USD 1.1. Report in USD, alpha in USDT (1:1).
    instruments = [inst("alpha", "BTCUSDT", "BTC", "USDT"), inst("beta", "BTCEUR", "BTC", "EUR")]
    env = Env(instruments, fx={("USDT", "USD"): "1", ("EUR", "USD"): "1.1"}, default_balance="1000000")
    a = env.put(book("alpha", "BTCUSDT", [("49990", "1")], [("50000", "1")]))
    env.put(book("beta", "BTCEUR", [("46000", "1")], [("46100", "1")]))  # 50600 USD
    (opp,) = CrossVenueStrategy(env.ctx).on_book(a)
    qty = opp.legs[0].qty
    assert qty == D("0.02")
    assert opp.legs[1].quote == "EUR"
    assert opp.costs.gross == qty * (D("46000") * D("1.1") - D("50000"))
    assert opp.costs.conversion > 0  # quotes differ, so an FX cost applies
    assert opp.ccy == "USD"


def test_missing_fx_rate_skips() -> None:
    instruments = [inst("alpha", "BTCUSDT", "BTC", "USDT"), inst("beta", "BTCEUR", "BTC", "EUR")]
    env = Env(instruments, fx={("USDT", "USD"): "1"}, default_balance="1000000")
    a = env.put(book("alpha", "BTCUSDT", [("49990", "1")], [("50000", "1")]))
    env.put(book("beta", "BTCEUR", [("46000", "1")], [("46100", "1")]))
    assert CrossVenueStrategy(env.ctx).on_book(a) == []


def test_depegged_stablecoin_skips() -> None:
    env = make_env()
    a, _ = feed(env)
    env.fx.depegged.add("USDT")
    assert CrossVenueStrategy(env.ctx).on_book(a) == []


def test_different_instrument_kinds_not_combined() -> None:
    instruments = [
        inst("alpha", "BTCUSDT", "BTC", "USDT"),
        inst("beta", "BTC-PERP", "BTC", "USDT", kind=InstrumentKind.PERPETUAL),
    ]
    env = Env(instruments, default_balance="1000000")
    a = env.put(book("alpha", "BTCUSDT", [("49990", "1")], [("50000", "1")]))
    env.put(book("beta", "BTC-PERP", [("50500", "1")], [("50510", "1")]))
    assert CrossVenueStrategy(env.ctx).on_book(a) == []


def test_perpetual_cross_venue_uses_margin_balance() -> None:
    instruments = [
        inst("alpha", "BTC-PERP", "BTC", "USDT", kind=InstrumentKind.PERPETUAL),
        inst("beta", "BTC-PERP", "BTC", "USDT", kind=InstrumentKind.PERPETUAL),
    ]
    env = Env(instruments, balances={("beta", "BTC"): "0"}, default_balance="1000000")
    a = env.put(book("alpha", "BTC-PERP", [("49990", "1")], [("50000", "1")]))
    env.put(book("beta", "BTC-PERP", [("50500", "1")], [("50510", "1")]))
    (opp,) = CrossVenueStrategy(env.ctx).on_book(a)  # no BTC needed to short a perp
    assert opp.legs[1].side is Side.SELL


def test_latency_penalty_grows_with_latency() -> None:
    env_fast = make_env(latency_ms={"alpha": 10.0, "beta": 10.0})
    env_slow = make_env(latency_ms={"alpha": 1000.0, "beta": 1000.0})
    fast = CrossVenueStrategy(env_fast.ctx).on_book(feed(env_fast)[0])[0]
    slow = CrossVenueStrategy(env_slow.ctx).on_book(feed(env_slow)[0])[0]
    assert slow.costs.latency_penalty > fast.costs.latency_penalty > 0
    assert slow.net_profit < fast.net_profit


def test_ids_left_for_tracker() -> None:
    env = make_env()
    a, _ = feed(env)
    (opp,) = CrossVenueStrategy(env.ctx).on_book(a)
    assert opp.id == ""
    assert opp.key == "cross_venue:BTC:spot:alpha:BTCUSDT>beta:BTCUSDT"
    assert isinstance(opp.net_profit, Decimal)
