from __future__ import annotations

from arbiter.config.schema import StrategyConfig
from arbiter.core.enums import OpportunityStatus, Side
from arbiter.core.models import BookUpdate, InstrumentUpdate
from arbiter.strategies.triangular import TriangularStrategy

from .fakes import NS_MS, T0, D, Env, book, inst

CFG = StrategyConfig(min_net_profit=D("0.1"), min_net_bps=D("1"))


def make_env(eth_bid: str = "2520", **kw: object) -> tuple[Env, dict[str, BookUpdate]]:
    instruments = [
        inst("alpha", "BTCUSDT", "BTC", "USDT"),
        inst("alpha", "ETHBTC", "ETH", "BTC", lot_size=D("0.001"), min_qty=D("0.001"), min_notional=D("0.0001")),
        inst("alpha", "ETHUSDT", "ETH", "USDT", lot_size=D("0.001"), min_qty=D("0.001")),
    ]
    kw.setdefault("balances", {("alpha", "USDT"): "10000"})
    kw.setdefault("config", CFG)
    kw.setdefault("fx", {("USDT", "USD"): "1", ("BTC", "USD"): "50000", ("ETH", "USD"): "2500"})
    env = Env(instruments, **kw)  # type: ignore[arg-type]
    books = {
        "BTCUSDT": env.put(book("alpha", "BTCUSDT", [("49990", "5")], [("50000", "5")])),
        "ETHBTC": env.put(book("alpha", "ETHBTC", [("0.0499", "50")], [("0.05", "50")])),
        "ETHUSDT": env.put(book("alpha", "ETHUSDT", [(eth_bid, "50")], [("2530", "50")])),
    }
    return env, books


def test_profitable_cycle_found_with_correct_sides() -> None:
    env, books = make_env()
    opps = TriangularStrategy(env.ctx).on_book(books["BTCUSDT"])
    assert len(opps) == 1
    opp = opps[0]
    assert opp.status is OpportunityStatus.DETECTED
    assert [(leg.symbol, leg.side) for leg in opp.legs] == [
        ("BTCUSDT", Side.BUY),
        ("ETHBTC", Side.BUY),
        ("ETHUSDT", Side.SELL),
    ]
    assert opp.meta["path"] == "USDT>BTC>ETH>USDT"
    assert opp.notional <= D("1000")
    assert opp.net_profit > 0
    assert opp.costs.fees > 0
    # lot sizes respected on every leg
    for leg, step in zip(opp.legs, (D("0.0001"), D("0.001"), D("0.001")), strict=True):
        assert leg.qty % step == 0
    # chained quantities: the ETH bought is what is sold
    assert opp.legs[1].qty == opp.legs[2].qty
    assert opp.legs[0].qty >= opp.legs[1].qty * opp.legs[1].price - D("0.0001")


def test_any_leg_update_triggers_and_key_is_stable() -> None:
    env, books = make_env()
    strat = TriangularStrategy(env.ctx)
    keys = {strat.on_book(b)[0].key for b in books.values()}
    assert len(keys) == 1


def test_unrelated_instrument_does_not_trigger() -> None:
    env, _ = make_env()
    env.instruments.items.append(inst("alpha", "XRPEUR", "XRP", "EUR"))
    xrp = env.put(book("alpha", "XRPEUR", [("1", "100")], [("1.1", "100")]))
    assert TriangularStrategy(env.ctx).on_book(xrp) == []


def test_no_cycle_when_unprofitable() -> None:
    env, books = make_env(eth_bid="2500")
    assert TriangularStrategy(env.ctx).on_book(books["ETHUSDT"]) == []


def test_fees_on_every_leg_kill_thin_edge() -> None:
    from .fakes import FakeFees

    env, books = make_env(fees=FakeFees("0.004"))  # 1.2% over three legs vs 0.8% edge
    assert TriangularStrategy(env.ctx).on_book(books["BTCUSDT"]) == []


def test_min_notional_on_one_leg_breaks_cycle() -> None:
    env, books = make_env()
    # Replace ETHBTC with a version requiring 1 BTC minimum notional.
    env.instruments.items[1] = inst(
        "alpha", "ETHBTC", "ETH", "BTC", lot_size=D("0.001"), min_qty=D("0.001"), min_notional=D("1")
    )
    assert TriangularStrategy(env.ctx).on_book(books["BTCUSDT"]) == []


def test_lot_size_on_one_leg_breaks_cycle() -> None:
    env, books = make_env()
    # ETH lot of 100 means 0.39 ETH rounds to zero.
    env.instruments.items[2] = inst("alpha", "ETHUSDT", "ETH", "USDT", lot_size=D("100"), min_qty=D("100"))
    env.instruments.items[1] = inst("alpha", "ETHBTC", "ETH", "BTC", lot_size=D("100"), min_qty=D("100"))
    assert TriangularStrategy(env.ctx).on_book(books["BTCUSDT"]) == []


def test_illiquid_leg_limits_size() -> None:
    env, books = make_env()
    env.put(book("alpha", "ETHUSDT", [("2520", "0.1")], [("2530", "50")]))
    opps = TriangularStrategy(env.ctx).on_book(books["BTCUSDT"])
    assert len(opps) == 1
    assert opps[0].legs[2].qty <= D("0.1")
    assert opps[0].notional < D("300")


def test_illiquid_leg_rejects_when_below_minimum() -> None:
    env, books = make_env()
    env.put(book("alpha", "ETHUSDT", [("2520", "0.0005")], [("2530", "50")]))
    assert TriangularStrategy(env.ctx).on_book(books["BTCUSDT"]) == []


def test_stale_leg_rejected() -> None:
    env, _books = make_env()
    env.clock.advance_to(T0 + 2_000 * NS_MS)
    fresh = env.put(book("alpha", "BTCUSDT", [("49990", "5")], [("50000", "5")], ts=T0 + 2_000 * NS_MS))
    env.clock.advance_to(T0 + 3_500 * NS_MS)
    assert TriangularStrategy(env.ctx).on_book(fresh) == []


def test_no_balance_no_opportunity() -> None:
    env, books = make_env(balances={})
    assert TriangularStrategy(env.ctx).on_book(books["BTCUSDT"]) == []


def test_balance_caps_size() -> None:
    env, books = make_env(balances={("alpha", "USDT"): "100"})
    (opp,) = TriangularStrategy(env.ctx).on_book(books["BTCUSDT"])
    first = opp.legs[0]
    assert first.qty * first.price * (1 + first.fee_rate) <= D("100")


def test_cycle_can_start_from_a_non_quote_asset() -> None:
    env, books = make_env(balances={("alpha", "BTC"): "0.5"})
    (opp,) = TriangularStrategy(env.ctx).on_book(books["BTCUSDT"])
    assert opp.meta["start_asset"] == "BTC"
    assert opp.legs[0].symbol == "ETHBTC"
    assert opp.legs[-1].symbol == "BTCUSDT"
    assert opp.legs[-1].side is Side.BUY


def test_missing_fx_for_start_asset_skips() -> None:
    env, books = make_env(balances={("alpha", "BTC"): "0.5"}, fx={("USDT", "USD"): "1"})
    assert TriangularStrategy(env.ctx).on_book(books["BTCUSDT"]) == []


def test_max_cycle_len_four() -> None:
    instruments = [
        inst("alpha", "BTCUSDT", "BTC", "USDT"),
        inst("alpha", "ETHBTC", "ETH", "BTC", lot_size=D("0.001"), min_qty=D("0.001"), min_notional=D("0.0001")),
        inst("alpha", "SOLETH", "SOL", "ETH", lot_size=D("0.01"), min_qty=D("0.01"), min_notional=D("0.001")),
        inst("alpha", "SOLUSDT", "SOL", "USDT", lot_size=D("0.01"), min_qty=D("0.01")),
    ]

    def build(length: int) -> tuple[Env, BookUpdate]:
        cfg = StrategyConfig(min_net_profit=D("0.1"), min_net_bps=D("1"), params={"max_cycle_len": length})
        env = Env(instruments, config=cfg, balances={("alpha", "USDT"): "10000"})
        env.put(book("alpha", "ETHBTC", [("0.0499", "50")], [("0.05", "50")]))
        env.put(book("alpha", "SOLETH", [("0.039", "500")], [("0.04", "500")]))
        env.put(book("alpha", "SOLUSDT", [("101", "500")], [("102", "500")]))
        return env, env.put(book("alpha", "BTCUSDT", [("49990", "5")], [("50000", "5")]))

    env3, upd3 = build(3)
    assert TriangularStrategy(env3.ctx).on_book(upd3) == []
    env4, upd4 = build(4)
    (opp,) = TriangularStrategy(env4.ctx).on_book(upd4)
    assert opp.meta["path"] == "USDT>BTC>ETH>SOL>USDT"
    assert len(opp.legs) == 4


def test_instrument_update_rebuilds_cycles() -> None:
    env, books = make_env()
    strat = TriangularStrategy(env.ctx)
    assert strat.on_book(books["BTCUSDT"])
    env.instruments.items = [i for i in env.instruments.items if i.symbol != "ETHBTC"]
    strat.on_instruments(InstrumentUpdate(venue="alpha", instruments=tuple(env.instruments.items), ts_ns=T0))
    assert strat.on_book(books["BTCUSDT"]) == []


def test_cycles_do_not_span_venues() -> None:
    instruments = [
        inst("alpha", "BTCUSDT", "BTC", "USDT"),
        inst("beta", "ETHBTC", "ETH", "BTC"),
        inst("alpha", "ETHUSDT", "ETH", "USDT"),
    ]
    env = Env(instruments, config=CFG, balances={("alpha", "USDT"): "10000"})
    env.put(book("beta", "ETHBTC", [("0.0499", "50")], [("0.05", "50")]))
    env.put(book("alpha", "ETHUSDT", [("2520", "50")], [("2530", "50")]))
    upd = env.put(book("alpha", "BTCUSDT", [("49990", "5")], [("50000", "5")]))
    assert TriangularStrategy(env.ctx).on_book(upd) == []
