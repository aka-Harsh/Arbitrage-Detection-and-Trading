from __future__ import annotations

from arbiter.config.schema import StrategyConfig
from arbiter.core.enums import VenueState
from arbiter.strategies import pricing
from arbiter.strategies.pricing import PenaltyItem, VolatilityEstimator

from .fakes import NS_MS, T0, D, Env, book, inst


def env() -> Env:
    return Env([inst("alpha", "BTCUSDT", "BTC", "USDT")])


def test_floor_common_respects_all_steps() -> None:
    assert pricing.floor_common(D("1.2345"), D("0.001"), D("0.01")) == D("1.23")
    assert pricing.floor_common(D("1.2345"), D("0"), D("0")) == D("1.2345")


def test_size_ok_checks_lot_min_qty_and_notional() -> None:
    i = inst("a", "X", "BTC", "USDT", lot_size=D("0.01"), min_qty=D("0.02"), min_notional=D("10"))
    assert pricing.size_ok(i, D("0.1"), D("100"))
    assert not pricing.size_ok(i, D("0.015"), D("1000"))  # not a lot multiple
    assert not pricing.size_ok(i, D("0.01"), D("1000"))  # below min qty
    assert not pricing.size_ok(i, D("0.05"), D("100"))  # notional 5 < 10


def test_usable_book_rules() -> None:
    e = env()
    good = e.put(book("alpha", "BTCUSDT", [("99", "1")], [("100", "1")]))
    assert pricing.usable_book(e.ctx, "alpha", "BTCUSDT", T0) == good
    assert pricing.usable_book(e.ctx, "alpha", "MISSING", T0) is None
    e.health.states["alpha"] = VenueState.STALE
    assert pricing.usable_book(e.ctx, "alpha", "BTCUSDT", T0) is None
    e.health.states["alpha"] = VenueState.HEALTHY
    assert pricing.usable_book(e.ctx, "alpha", "BTCUSDT", T0 + 5_000 * NS_MS) is None
    e.put(book("alpha", "BTCUSDT", [("100", "1")], [("100", "1")]))  # locked book
    assert pricing.usable_book(e.ctx, "alpha", "BTCUSDT", T0) is None
    e.put(book("alpha", "BTCUSDT", [("99", "0")], [("100", "1")]))  # zero size
    assert pricing.usable_book(e.ctx, "alpha", "BTCUSDT", T0) is None


def test_report_rate() -> None:
    e = Env([], fx={("EUR", "USD"): "1.1"})
    assert pricing.report_rate(e.ctx, "USD") == D("1")
    assert pricing.report_rate(e.ctx, "EUR") == D("1.1")
    assert pricing.report_rate(e.ctx, "GBP") is None
    e.fx.depegged.add("EUR")
    assert pricing.report_rate(e.ctx, "EUR") is None


def test_latency_penalty_uses_spread_without_history_and_history_when_available() -> None:
    e = Env([], latency_ms={"alpha": 400.0})
    b = book("alpha", "BTCUSDT", [("99", "1")], [("101", "1")])  # spread 2%
    vol = VolatilityEstimator()
    item = PenaltyItem("alpha", "BTCUSDT", D("1000"), b)
    fallback = pricing.latency_penalty(e.ctx, vol, [item])
    assert abs(fallback - D("1000") * D("0.02") * D("0.4").sqrt()) < D("0.0001")
    # Calm history (0.0001% per second) gives a much smaller penalty than the spread proxy.
    price = D("100")
    for n in range(10):
        vol.observe("alpha:BTCUSDT", T0 + n * 1_000_000_000, price + D("0.0001") * (n % 2))
    assert pricing.latency_penalty(e.ctx, vol, [item]) < fallback / 10


def test_sequential_latency_accumulates() -> None:
    e = Env([], latency_ms={"alpha": 100.0})
    b = book("alpha", "BTCUSDT", [("99", "1")], [("101", "1")])
    items = [PenaltyItem("alpha", "BTCUSDT", D("1000"), b)] * 3
    vol = VolatilityEstimator()
    assert pricing.latency_penalty(e.ctx, vol, items, sequential=True) > pricing.latency_penalty(e.ctx, vol, items)


def test_measured_latency_adds_to_configured() -> None:
    e = Env([], latency_ms={"alpha": 100.0})
    e.health.latencies["alpha"] = 300.0
    assert pricing.venue_latency_s(e.ctx, "alpha") == D("0.4")


def test_confidence_decreases_with_age_coverage_and_mapping() -> None:
    e = env()
    fresh = book("alpha", "BTCUSDT", [("99", "1")], [("100", "1")], ts=T0)
    full = pricing.confidence_score(e.ctx, [fresh])
    assert full == 1.0
    e.clock.advance_to(T0 + 1_500 * NS_MS)
    aged = pricing.confidence_score(e.ctx, [fresh])
    assert aged < full
    assert pricing.confidence_score(e.ctx, [fresh], coverage=D("0.2")) < aged
    assert pricing.confidence_score(e.ctx, [fresh], mapping=0.5) < aged
    assert 0.0 <= pricing.confidence_score(e.ctx, [fresh], coverage=D("-3"), mapping=-1) <= 1.0


def test_param_helpers() -> None:
    cfg = StrategyConfig(params={"a": "0.5", "n": 4})
    assert pricing.param_decimal(cfg, "a", "1") == D("0.5")
    assert pricing.param_decimal(cfg, "missing", "7") == D("7")
    assert pricing.param_int(cfg, "n", 3) == 4
    assert pricing.param_int(cfg, "missing", 3) == 3


def test_passes_thresholds() -> None:
    cfg = StrategyConfig(min_net_profit=D("1"), min_net_bps=D("5"))
    assert pricing.passes_thresholds(cfg, D("1"), D("5"))
    assert not pricing.passes_thresholds(cfg, D("0.9"), D("50"))
    assert not pricing.passes_thresholds(cfg, D("5"), D("4"))
