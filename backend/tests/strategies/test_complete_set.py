from __future__ import annotations

from arbiter.config.schema import StrategyConfig
from arbiter.core.enums import AssetClass, InstrumentKind, Side, StrategyKind
from arbiter.core.models import EventGroup, EventLink, Instrument
from arbiter.strategies.complete_set import CompleteSetStrategy

from .fakes import NS_MS, T0, D, Env, FakeEvents, FakeFees, book, inst

OUT = InstrumentKind.OUTCOME


def outcome(venue: str, symbol: str, event: str, key: str, quote: str = "USD", **kw: object) -> Instrument:
    return inst(
        venue,
        symbol,
        "OUTCOME",
        quote,
        kind=OUT,
        asset_class=AssetClass.PREDICTION,
        event_key=event,
        outcome_key=key,
        lot_size=D("1"),
        min_qty=D("1"),
        min_notional=D("1"),
        tick_size=D("0.01"),
        **kw,
    )


def ask(venue: str, symbol: str, price: str, size: str = "10000", ts: int = T0):  # type: ignore[no-untyped-def]
    return book(venue, symbol, [("0.01", "10000")], [(price, size)], ts=ts)


CFG = StrategyConfig(min_net_profit=D("0.5"), min_net_bps=D("10"), max_notional=D("500"))


def binary_env(yes: str = "0.45", no: str = "0.50", **kw: object) -> tuple[Env, object]:
    instruments = [outcome("poly", "YES", "evt", "YES"), outcome("poly", "NO", "evt", "NO")]
    kw.setdefault("config", CFG)
    kw.setdefault("default_balance", "100000")
    env = Env(instruments, **kw)  # type: ignore[arg-type]
    upd = env.put(ask("poly", "YES", yes))
    env.put(ask("poly", "NO", no))
    return env, upd


def test_binary_set_below_one_is_profitable() -> None:
    env, upd = binary_env()
    (opp,) = CompleteSetStrategy(env.ctx).on_book(upd)  # type: ignore[arg-type]
    assert opp.strategy is StrategyKind.COMPLETE_SET
    assert [leg.side for leg in opp.legs] == [Side.BUY, Side.BUY]
    yes, no = opp.legs
    assert yes.qty == no.qty  # equal payout on each outcome
    assert yes.qty == D("525")  # 500 / (0.95 * 1.001) rounded down to lots
    assert opp.meta["guaranteed_payout"] == "525"
    cost = D("525") * D("0.95")
    assert opp.costs.gross == D("525") - cost
    assert opp.costs.fees == cost * D("0.001")
    assert opp.net_profit > 20
    assert opp.notional <= D("500")
    assert opp.key == "complete_set:event:evt"


def test_sum_at_or_above_one_after_fees_rejected() -> None:
    env, upd = binary_env(yes="0.50", no="0.50")
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []  # type: ignore[arg-type]
    env, upd = binary_env(yes="0.50", no="0.499")  # 0.999 < 1 but fees push it over
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []  # type: ignore[arg-type]


def test_settlement_fee_on_winning_leg_is_included() -> None:
    env, upd = binary_env(fees=FakeFees("0", settlement="0.02"))
    (opp,) = CompleteSetStrategy(env.ctx).on_book(upd)  # type: ignore[arg-type]
    # worst case: the cheaper-stake leg wins the larger winnings (YES stake 0.45 -> winnings 0.55/unit)
    assert D(opp.meta["worst_case_settlement_fee"]) == opp.legs[0].qty * D("0.55") * D("0.02")
    assert opp.net_profit < opp.legs[0].qty * D("0.05")


def test_large_settlement_fee_removes_the_edge() -> None:
    env, upd = binary_env(fees=FakeFees("0", settlement="0.2"))
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []  # type: ignore[arg-type]


def test_depth_limits_size() -> None:
    instruments = [outcome("poly", "YES", "evt", "YES"), outcome("poly", "NO", "evt", "NO")]
    env = Env(instruments, config=CFG, default_balance="100000")
    upd = env.put(ask("poly", "YES", "0.45", size="100"))
    env.put(ask("poly", "NO", "0.50"))
    (opp,) = CompleteSetStrategy(env.ctx).on_book(upd)
    assert opp.legs[0].qty == opp.legs[1].qty == D("100")


def test_marginal_level_that_breaks_the_edge_is_not_bought() -> None:
    instruments = [outcome("poly", "YES", "evt", "YES"), outcome("poly", "NO", "evt", "NO")]
    env = Env(instruments, config=CFG, default_balance="100000")
    upd = env.put(book("poly", "YES", [("0.01", "1")], [("0.45", "100"), ("0.60", "1000")]))
    env.put(ask("poly", "NO", "0.50"))
    (opp,) = CompleteSetStrategy(env.ctx).on_book(upd)
    assert opp.legs[0].qty == D("100")


def test_insufficient_balance_limits_or_blocks() -> None:
    env, upd = binary_env(balances={("poly", "USD"): "100"})
    (opp,) = CompleteSetStrategy(env.ctx).on_book(upd)  # type: ignore[arg-type]
    spent = sum(leg.qty * leg.price * (1 + leg.fee_rate) for leg in opp.legs)
    assert spent <= D("100")  # both legs draw on the same balance
    env, upd = binary_env(balances={("poly", "USD"): "0"})
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []  # type: ignore[arg-type]


def test_stale_outcome_book_rejected() -> None:
    env, upd = binary_env()
    env.clock.advance_to(T0 + 4_000 * NS_MS)
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []  # type: ignore[arg-type]


def test_missing_outcome_quote_rejected() -> None:
    env, upd = binary_env()
    env.books.books.pop(("poly", "NO"))
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []  # type: ignore[arg-type]


# --- non-exhaustive sets ----------------------------------------------------


def test_three_way_with_one_quote_per_outcome_is_not_assumed_exhaustive() -> None:
    instruments = [
        outcome("book1", "H", "match", "HOME"),
        outcome("book1", "A", "match", "AWAY"),
    ]
    env = Env(instruments, config=CFG, default_balance="100000")
    upd = env.put(ask("book1", "H", "0.40"))
    env.put(ask("book1", "A", "0.30"))  # sum 0.70: looks great, but a draw may exist
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []


def test_sports_three_way_with_confirmed_outcomes_across_bookmakers() -> None:
    instruments = [
        outcome("book1", "H1", "match", "HOME"),
        outcome("book1", "D1", "match", "DRAW"),
        outcome("book1", "A1", "match", "AWAY"),
        outcome("book2", "H2", "match", "HOME"),
        outcome("book2", "D2", "match", "DRAW"),
        outcome("book2", "A2", "match", "AWAY"),
    ]
    env = Env(instruments, config=CFG, default_balance="100000", fees=FakeFees("0"))
    upd = env.put(ask("book1", "H1", "0.40"))
    env.put(ask("book1", "D1", "0.35"))
    env.put(ask("book1", "A1", "0.29"))
    env.put(ask("book2", "H2", "0.38"))  # cheapest HOME is at book2
    env.put(ask("book2", "D2", "0.32"))  # cheapest DRAW is at book2
    env.put(ask("book2", "A2", "0.31"))
    (opp,) = CompleteSetStrategy(env.ctx).on_book(upd)
    chosen = {leg.symbol: leg.price for leg in opp.legs}
    assert chosen == {"H2": D("0.38"), "D2": D("0.32"), "A1": D("0.29")}
    assert opp.meta["outcomes"] == "AWAY,DRAW,HOME"
    assert opp.net_profit > 0
    assert len({leg.qty for leg in opp.legs}) == 1


def test_group_with_unquoted_outcome_is_not_exhaustive() -> None:
    group = EventGroup(
        canonical_event="match",
        title="Home v Away",
        outcomes=("HOME", "DRAW", "AWAY"),
        links=(
            EventLink(venue="book1", event_key="m1", outcome_map={"H": "HOME", "A": "AWAY"}),
            EventLink(venue="book2", event_key="m2", outcome_map={"H": "HOME", "A": "AWAY"}),
        ),
        confidence=0.99,
        status="approved",
    )
    instruments = [
        outcome("book1", "H1", "m1", "H"),
        outcome("book1", "A1", "m1", "A"),
        outcome("book2", "H2", "m2", "H"),
        outcome("book2", "A2", "m2", "A"),
    ]
    env = Env(instruments, config=CFG, default_balance="100000", events=FakeEvents([group]))
    upd = env.put(ask("book1", "H1", "0.30"))
    env.put(ask("book1", "A1", "0.30"))
    env.put(ask("book2", "H2", "0.30"))
    env.put(ask("book2", "A2", "0.30"))
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []


# --- approved groups --------------------------------------------------------


def group(**kw: object) -> EventGroup:
    base: dict[str, object] = {
        "canonical_event": "election",
        "title": "Election",
        "outcomes": ("YES", "NO"),
        "links": (
            EventLink(venue="pm_a", event_key="a-evt", outcome_map={"Yes": "YES"}),
            EventLink(venue="pm_b", event_key="b-evt", outcome_map={"No": "NO"}),
        ),
        "confidence": 0.97,
        "status": "approved",
    }
    base.update(kw)
    return EventGroup(**base)  # type: ignore[arg-type]


def group_env(grp: EventGroup, yes: str = "0.45", no: str = "0.48", **kw: object) -> tuple[Env, object]:
    instruments = [
        outcome("pm_a", "A-YES", "a-evt", "Yes"),
        outcome("pm_b", "B-NO", "b-evt", "No"),
    ]
    kw.setdefault("config", CFG)
    kw.setdefault("default_balance", "100000")
    env = Env(instruments, events=FakeEvents([grp]), **kw)  # type: ignore[arg-type]
    upd = env.put(ask("pm_a", "A-YES", yes))
    env.put(ask("pm_b", "B-NO", no))
    return env, upd


def test_cross_platform_group_yes_on_a_no_on_b() -> None:
    env, upd = group_env(group())
    (opp,) = CompleteSetStrategy(env.ctx).on_book(upd)  # type: ignore[arg-type]
    assert {leg.venue for leg in opp.legs} == {"pm_a", "pm_b"}
    assert opp.meta["leg_outcomes"] == "YES,NO"
    assert opp.key == "complete_set:group:election"
    assert 0.9 < opp.confidence <= 1.0


def test_group_not_approved_is_ignored() -> None:
    env, upd = group_env(group(status="pending"))
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []  # type: ignore[arg-type]


def test_group_low_confidence_ignored() -> None:
    env, upd = group_env(group(confidence=0.5))
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []  # type: ignore[arg-type]


def test_group_with_warnings_ignored() -> None:
    env, upd = group_env(group(warnings=("different resolution rules",)))
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []  # type: ignore[arg-type]


def test_group_link_mapping_outside_outcome_set_ignored() -> None:
    bad = group(
        links=(
            EventLink(venue="pm_a", event_key="a-evt", outcome_map={"Yes": "YES"}),
            EventLink(venue="pm_b", event_key="b-evt", outcome_map={"No": "MAYBE"}),
        )
    )
    env, upd = group_env(bad)
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []  # type: ignore[arg-type]


def test_group_quote_conversion_and_mixed_currencies() -> None:
    instruments = [
        outcome("pm_a", "A-YES", "a-evt", "Yes", quote="USD"),
        outcome("pm_b", "B-NO", "b-evt", "No", quote="EUR"),
    ]
    env = Env(
        instruments,
        events=FakeEvents([group()]),
        config=CFG,
        default_balance="100000",
        fx={("EUR", "USD"): "1.1"},
        fees=FakeFees("0"),
    )
    upd = env.put(ask("pm_a", "A-YES", "0.45"))
    env.put(ask("pm_b", "B-NO", "0.40"))  # 0.44 USD equivalent
    (opp,) = CompleteSetStrategy(env.ctx).on_book(upd)
    yes, no = opp.legs
    # equal payout in USD: EUR leg buys fewer units
    assert abs(yes.qty - no.qty * D("1.1")) < D("1.1")
    assert no.quote == "EUR"
    assert opp.ccy == "USD"


def test_missing_fx_rate_skips_group() -> None:
    instruments = [
        outcome("pm_a", "A-YES", "a-evt", "Yes", quote="USD"),
        outcome("pm_b", "B-NO", "b-evt", "No", quote="EUR"),
    ]
    env = Env(instruments, events=FakeEvents([group()]), config=CFG, default_balance="100000", fx={})
    upd = env.put(ask("pm_a", "A-YES", "0.45"))
    env.put(ask("pm_b", "B-NO", "0.40"))
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []


def test_annualised_return_gate_with_expiry() -> None:
    year_ns = 365 * 24 * 3600 * 1_000_000_000
    instruments = [
        outcome("poly", "YES", "evt", "YES", expiry_ns=T0 + year_ns),
        outcome("poly", "NO", "evt", "NO", expiry_ns=T0 + year_ns),
    ]
    cfg = StrategyConfig(
        min_net_profit=D("0.5"), min_net_bps=D("10"), max_notional=D("500"), params={"min_annualised_pct": "50"}
    )
    env = Env(instruments, config=cfg, default_balance="100000")
    upd = env.put(ask("poly", "YES", "0.45"))
    env.put(ask("poly", "NO", "0.50"))
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []  # about 5% per year, below 50%
    cfg2 = StrategyConfig(
        min_net_profit=D("0.5"), min_net_bps=D("10"), max_notional=D("500"), params={"min_annualised_pct": "3"}
    )
    env2 = Env(instruments, config=cfg2, default_balance="100000")
    upd2 = env2.put(ask("poly", "YES", "0.45"))
    env2.put(ask("poly", "NO", "0.50"))
    (opp,) = CompleteSetStrategy(env2.ctx).on_book(upd2)
    assert D(opp.meta["annualised_pct"]) > 3


def test_non_outcome_instruments_are_ignored() -> None:
    env = Env([inst("alpha", "BTCUSDT", "BTC", "USDT")], default_balance="1")
    upd = env.put(book("alpha", "BTCUSDT", [("1", "1")], [("2", "1")]))
    assert CompleteSetStrategy(env.ctx).on_book(upd) == []
