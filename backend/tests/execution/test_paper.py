from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest

from arbiter.bus.bus import EventBus, Subscription
from arbiter.config.schema import ExecutionConfig, LatencyModelConfig
from arbiter.contracts import ExecutionEngine, FxConverter
from arbiter.core.clock import SimulatedClock
from arbiter.core.enums import (
    AssetClass,
    ExecutionStatus,
    InstrumentKind,
    LegStatus,
    LiquidityRole,
    OpportunityStatus,
    Side,
    StrategyKind,
    VenueState,
)
from arbiter.core.events import Topic, encode_event
from arbiter.core.models import BookUpdate, CostBreakdown, ExecutionReport, Fill, Instrument, Leg, Opportunity
from arbiter.core.numeric import ONE
from arbiter.execution.latency import LatencyModel
from arbiter.execution.paper import FundsEstimator, PaperExecutionEngine
from arbiter.ledger.ledger import Bucket
from arbiter.ledger.portfolio import PaperPortfolio
from tests.conftest import T0, make_book, make_instrument
from tests.execution.fakes import FakeBooks, FakeFees, FakeFx, FakeHealth, FakeInstruments

D = Decimal
MS = 1_000_000
VENUES = ("alpha", "beta", "gamma")


@dataclass
class Harness:
    clock: SimulatedClock
    books: FakeBooks
    instruments: FakeInstruments
    fees: FakeFees
    fx: FakeFx
    health: FakeHealth
    portfolio: PaperPortfolio
    engine: PaperExecutionEngine
    bus: EventBus
    fill_sub: Subscription
    report_sub: Subscription

    async def run(self, opportunity: Opportunity, scale: Decimal = ONE) -> ExecutionReport:
        return await drive(self.clock, self.engine.execute(opportunity, scale))

    def assert_books_healthy(self) -> None:
        assert self.portfolio.trial_balance() == {}
        assert self.portfolio.reconcile() == []
        for venue in VENUES:
            for asset in ("USDT", "BTC", "USD"):
                assert self.portfolio.reserved(venue, asset) == 0


async def drive[T](clock: SimulatedClock, coro: Coroutine[Any, Any, T]) -> T:
    """Run ``coro`` while advancing the simulated clock to each sleeper's deadline."""
    task = asyncio.ensure_future(coro)
    for _ in range(10_000):
        for _ in range(5):
            await asyncio.sleep(0)
        if task.done():
            break
        deadline = clock.next_deadline_ns
        if deadline is not None:
            clock.advance_to(deadline)
    return await task


def default_books() -> list[Any]:
    return [
        make_book("alpha", "BTCUSDT", bids=[("59990", "1")], asks=[("60000", "0.5"), ("60010", "1")]),
        make_book("beta", "BTCUSDT", bids=[("60100", "0.5"), ("60090", "1")], asks=[("60110", "1")]),
        make_book("gamma", "BTCUSDT", bids=[("60005", "1")], asks=[("60020", "1")]),
    ]


def build(
    *,
    policy: str = "unwind",
    reject: float = 0.0,
    seed: int | None = 7,
    jitter: float = 20.0,
    balances: Mapping[str, Mapping[str, Decimal]] | None = None,
    instruments: list[Instrument] | None = None,
    books: list[Any] | None = None,
    settlement: str = "0",
    leverage: Decimal = ONE,
) -> Harness:
    clock = SimulatedClock(T0)
    config = ExecutionConfig(
        leg_risk_policy=policy,  # type: ignore[arg-type]
        slippage_tolerance_bps=D(10),
        random_reject_probability=reject,
        seed=seed,
        starting_balances={
            venue: dict(assets)
            for venue, assets in (
                balances or {v: {"USDT": D(100_000), "BTC": D(1), "USD": D(10_000)} for v in VENUES}
            ).items()
        },
    )
    fees = FakeFees(taker="0.0001", settlement=settlement)
    fx = FakeFx({"USDT": "1", "BTC": "60000"})
    health = FakeHealth()
    portfolio = PaperPortfolio(config, VENUES, fees=fees, leverage=leverage, clock=clock)
    directory = FakeInstruments(instruments or [make_instrument(venue=v) for v in VENUES])
    book_view = FakeBooks(clock, books if books is not None else default_books())
    latency = LatencyModel(
        {
            "alpha": LatencyModelConfig(base_ms=100, jitter_ms=jitter, use_measured=False),
            "beta": LatencyModelConfig(base_ms=120, jitter_ms=jitter, use_measured=False),
            "gamma": LatencyModelConfig(base_ms=80, jitter_ms=jitter, use_measured=False),
        },
        seed=seed,
    )
    bus = EventBus()
    fill_sub = bus.subscribe(Topic.FILL, "test-fills")
    report_sub = bus.subscribe(Topic.EXECUTION, "test-reports")
    engine = PaperExecutionEngine(
        config,
        clock=clock,
        books=book_view,
        instruments=directory,
        fees=fees,
        fx=fx,
        portfolio=portfolio,
        report_ccy="usd",
        latency=latency,
        health=health,
        bus=bus,
    )
    return Harness(clock, book_view, directory, fees, fx, health, portfolio, engine, bus, fill_sub, report_sub)


def opportunity(
    legs: list[Leg] | None = None,
    *,
    strategy: StrategyKind = StrategyKind.CROSS_VENUE,
    net: str = "43",
    opp_id: str = "opp_1",
) -> Opportunity:
    legs = legs or [
        Leg(
            venue="alpha",
            symbol="BTCUSDT",
            side=Side.BUY,
            qty=D("0.5"),
            price=D(60_000),
            limit_price=D(60_000),
            quote="USDT",
        ),
        Leg(
            venue="beta",
            symbol="BTCUSDT",
            side=Side.SELL,
            qty=D("0.5"),
            price=D(60_100),
            limit_price=D(60_100),
            quote="USDT",
        ),
    ]
    return Opportunity(
        id=opp_id,
        key=f"key-{opp_id}",
        strategy=strategy,
        status=OpportunityStatus.APPROVED,
        legs=tuple(legs),
        ccy="USD",
        notional=D(30_000),
        costs=CostBreakdown(gross=D(50), fees=D(7)),
        net_profit=D(net),
        net_profit_bps=D("14.3"),
        confidence=0.9,
        detected_ns=T0,
        data_ts_ns=T0,
    )


def drain(sub: Subscription) -> list[Any]:
    events = []
    while (event := sub.get_nowait()) is not None:
        events.append(event)
    return events


def fee(qty: str, price: str) -> Decimal:
    return D(qty) * D(price) * D("0.0001")


# -- basics ----------------------------------------------------------------------


def test_engine_implements_protocol() -> None:
    assert isinstance(build().engine, ExecutionEngine)
    assert isinstance(build().portfolio, FundsEstimator)


async def test_full_fill_completes_and_books_everything() -> None:
    h = build()
    report = await h.run(opportunity())
    assert report.status is ExecutionStatus.COMPLETED
    assert [leg.status for leg in report.legs] == [LegStatus.FILLED, LegStatus.FILLED]
    assert [leg.avg_price for leg in report.legs] == [D(60_000), D(60_100)]
    assert [(f.venue, f.side, f.qty, f.price) for f in report.fills] == [
        ("alpha", Side.BUY, D("0.5"), D(60_000)),
        ("beta", Side.SELL, D("0.5"), D(60_100)),
    ]
    assert all(f.liquidity is LiquidityRole.TAKER and not f.is_unwind for f in report.fills)
    assert [f.fee for f in report.fills] == [fee("0.5", "60000"), fee("0.5", "60100")]
    assert report.ccy == "USD"
    assert report.expected_net == D(43)
    assert report.realized_net == D(50) - fee("0.5", "60000") - fee("0.5", "60100")
    assert report.finished_ns > report.started_ns
    assert report.finished_ns - report.started_ns >= 120 * MS  # the slower leg's latency
    assert h.portfolio.available("alpha", "BTC") == D("1.5")
    assert h.portfolio.available("beta", "BTC") == D("0.5")
    assert h.portfolio.available("alpha", "USDT") == D(100_000) - D(30_000) - fee("0.5", "60000")
    h.assert_books_healthy()
    assert drain(h.fill_sub) == list(report.fills)
    assert drain(h.report_sub) == [report]


async def test_scale_and_lot_rounding() -> None:
    h = build()
    report = await h.run(opportunity(), scale=D("0.33333"))
    assert report.status is ExecutionStatus.COMPLETED
    assert [leg.requested_qty for leg in report.legs] == [D("0.1666"), D("0.1666")]
    assert report.expected_net == D(43) * D("0.33333")
    h.assert_books_healthy()


@pytest.mark.parametrize("scale", [D(0), D("-1"), D("1.5"), D("NaN")])
async def test_invalid_scale_fails_without_trading(scale: Decimal) -> None:
    h = build()
    report = await h.run(opportunity(), scale=scale)
    assert report.status is ExecutionStatus.FAILED
    assert report.fills == ()
    assert all(leg.status is LegStatus.CANCELLED for leg in report.legs)


async def test_unknown_instrument_aborts_before_trading() -> None:
    h = build()
    legs = list(opportunity().legs)
    legs[1] = Leg(venue="nowhere", symbol="X", side=Side.SELL, qty=D(1), price=D(1), limit_price=D(1), quote="USDT")
    report = await h.run(opportunity(legs))
    assert report.status is ExecutionStatus.FAILED
    assert report.legs[1].status is LegStatus.REJECTED
    assert "unknown instrument" in (report.legs[1].reason or "")
    assert report.legs[0].status is LegStatus.CANCELLED
    h.assert_books_healthy()  # the first leg's reservation was released


async def test_size_below_minimum_aborts() -> None:
    h = build()
    legs = list(opportunity().legs)
    legs[0] = Leg(
        venue="alpha",
        symbol="BTCUSDT",
        side=Side.BUY,
        qty=D("0.00005"),
        price=D(1),
        limit_price=D(60_000),
        quote="USDT",
    )
    report = await h.run(opportunity(legs))
    assert report.status is ExecutionStatus.FAILED
    assert "below the minimum" in (report.legs[0].reason or "")


async def test_min_notional_rejects_leg() -> None:
    book = make_book("alpha", "BTCUSDT", bids=[("10", "1")], asks=[("10", "1")])
    h = build(books=[book], instruments=[make_instrument(venue="alpha", min_notional=D(100))])
    leg = Leg(venue="alpha", symbol="BTCUSDT", side=Side.BUY, qty=D(1), price=D(10), limit_price=D(10), quote="USDT")
    report = await h.run(opportunity([leg]))
    assert report.status is ExecutionStatus.FAILED
    assert "notional" in (report.legs[0].reason or "")
    h.assert_books_healthy()


# -- funds -----------------------------------------------------------------------


async def test_insufficient_balance_rejects_before_trading() -> None:
    balances = {v: {"USDT": D(1_000), "BTC": D(1)} for v in VENUES}
    h = build(balances=balances)
    report = await h.run(opportunity())
    assert report.status is ExecutionStatus.FAILED
    assert report.legs[0].status is LegStatus.REJECTED
    assert "insufficient USDT on alpha" in (report.legs[0].reason or "")
    assert report.legs[1].status is LegStatus.CANCELLED
    assert report.fills == ()
    assert h.portfolio.available("beta", "BTC") == D(1)
    h.assert_books_healthy()


async def test_two_opportunities_cannot_spend_the_same_balance() -> None:
    balances = {v: {"USDT": D(35_000), "BTC": D(1)} for v in VENUES}
    h = build(balances=balances)

    async def both() -> list[ExecutionReport]:
        return list(
            await asyncio.gather(
                h.engine.execute(opportunity(opp_id="opp_a"), D(1)),
                h.engine.execute(opportunity(opp_id="opp_b"), D(1)),
            )
        )

    reports = await drive(h.clock, both())
    assert [r.status for r in reports] == [ExecutionStatus.COMPLETED, ExecutionStatus.FAILED]
    assert "insufficient USDT" in (reports[1].legs[0].reason or "")
    h.assert_books_healthy()


async def test_cancelled_execution_releases_reservations() -> None:
    h = build()
    task = asyncio.ensure_future(h.engine.execute(opportunity(), D(1)))
    for _ in range(5):
        await asyncio.sleep(0)
    assert h.portfolio.reserved("alpha", "USDT") > 0
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    h.assert_books_healthy()


# -- market conditions -----------------------------------------------------------


async def test_partial_fill_on_both_legs_is_partial() -> None:
    books = [
        make_book("alpha", "BTCUSDT", asks=[("60000", "0.3"), ("60100", "1")]),
        make_book("beta", "BTCUSDT", bids=[("60100", "0.3"), ("60000", "1")]),
    ]
    h = build(books=books)
    report = await h.run(opportunity())
    assert report.status is ExecutionStatus.PARTIAL
    assert [leg.status for leg in report.legs] == [LegStatus.PARTIAL, LegStatus.PARTIAL]
    assert [leg.filled_qty for leg in report.legs] == [D("0.3"), D("0.3")]
    assert report.realized_net == D(30) - fee("0.3", "60000") - fee("0.3", "60100")
    h.assert_books_healthy()


async def test_partial_fill_on_one_leg_unwinds_the_excess() -> None:
    books = [
        make_book("alpha", "BTCUSDT", asks=[("60000", "0.3"), ("60100", "1")]),
        make_book("beta", "BTCUSDT", bids=[("60100", "1")], asks=[("60110", "1")]),
    ]
    h = build(books=books)
    report = await h.run(opportunity())
    assert report.status is ExecutionStatus.LEG_RISK_UNWOUND
    assert [leg.filled_qty for leg in report.legs] == [D("0.3"), D("0.5")]
    unwind = [f for f in report.fills if f.is_unwind]
    assert [(f.venue, f.side, f.qty, f.price, f.leg_index) for f in unwind] == [
        ("beta", Side.BUY, D("0.2"), D(60_110), 1)
    ]
    assert h.portfolio.balances()["alpha"]["BTC"] + h.portfolio.balances()["beta"]["BTC"] == D(2)
    expected = (
        (-D("0.3") * 60_000 + D("0.5") * 60_100 - D("0.2") * 60_110)
        - fee("0.3", "60000")
        - fee("0.5", "60100")
        - fee("0.2", "60110")
    )
    assert report.realized_net == expected
    h.assert_books_healthy()


async def test_price_moves_beyond_limit_during_latency() -> None:
    h = build()
    h.books.add(make_book("alpha", "BTCUSDT", asks=[("60200", "1")], ts=T0 + 50 * MS))
    report = await h.run(opportunity())
    assert report.legs[0].status is LegStatus.REJECTED
    assert "price moved beyond the limit" in (report.legs[0].reason or "")
    assert report.legs[1].status is LegStatus.FILLED
    assert report.status is ExecutionStatus.LEG_RISK_UNWOUND
    assert report.realized_net == D("0.5") * (60_100 - 60_110) - fee("0.5", "60100") - fee("0.5", "60110")
    assert report.realized_net < report.expected_net
    h.assert_books_healthy()


async def test_price_moves_within_tolerance_fills_at_the_later_book() -> None:
    h = build()
    h.books.add(make_book("alpha", "BTCUSDT", asks=[("60050", "1")], ts=T0 + 50 * MS))
    report = await h.run(opportunity())
    assert report.status is ExecutionStatus.COMPLETED
    assert report.legs[0].avg_price == D(60_050)
    assert report.realized_net == D(25) - fee("0.5", "60050") - fee("0.5", "60100")


async def test_stale_book_rejects_the_leg() -> None:
    h = build()
    h.books.forced_stale.add(("alpha", "BTCUSDT"))
    report = await h.run(opportunity())
    assert report.legs[0].status is LegStatus.REJECTED
    assert "stale book" in (report.legs[0].reason or "")
    assert report.status is ExecutionStatus.LEG_RISK_UNWOUND
    h.assert_books_healthy()


async def test_book_that_ages_past_freshness_during_latency_is_stale() -> None:
    h = build()
    h.books.freshness_ms = 110  # alpha is checked at about 100-120 ms, beta at 120-140 ms
    report = await h.run(opportunity())
    assert report.legs[1].status is LegStatus.REJECTED
    assert "stale book" in (report.legs[1].reason or "")


async def test_missing_book_rejects_the_leg() -> None:
    h = build(books=[b for b in default_books() if b.venue != "alpha"])
    report = await h.run(opportunity())
    assert report.legs[0].status is LegStatus.REJECTED
    assert "no book" in (report.legs[0].reason or "")


async def test_unhealthy_venue_rejects_the_leg() -> None:
    h = build()
    h.health.states["alpha"] = VenueState.DISCONNECTED
    report = await h.run(opportunity())
    assert report.legs[0].status is LegStatus.REJECTED
    assert "disconnected" in (report.legs[0].reason or "")


async def test_random_reject_with_certainty_fails_everything() -> None:
    h = build(reject=1.0)
    before = h.portfolio.balances()
    report = await h.run(opportunity())
    assert report.status is ExecutionStatus.FAILED
    assert all("simulated random rejection" in (leg.reason or "") for leg in report.legs)
    assert report.fills == ()
    assert report.realized_net == 0
    assert h.portfolio.balances() == before
    h.assert_books_healthy()


async def test_random_reject_is_seeded() -> None:
    outcomes = []
    for _ in range(2):
        h = build(reject=0.5, seed=3)
        reports = [await h.run(opportunity(opp_id=f"o{i}")) for i in range(8)]
        outcomes.append([[leg.status for leg in r.legs] for r in reports])
    assert outcomes[0] == outcomes[1]
    flat = [status for legs in outcomes[0] for status in legs]
    assert LegStatus.REJECTED in flat
    assert LegStatus.FILLED in flat


async def test_fee_model_error_rejects_leg_safely() -> None:
    h = build()

    def broken(*args: object, **kwargs: object) -> Decimal:
        raise RuntimeError("boom")

    report_ok = await h.run(opportunity(opp_id="before"))
    assert report_ok.status is ExecutionStatus.COMPLETED
    original = h.fees.trade_fee

    def broken_on_beta(instrument: Instrument, qty: Decimal, price: Decimal, role: LiquidityRole) -> Decimal:
        if instrument.venue == "beta":
            raise RuntimeError("boom")
        return original(instrument, qty, price, role)

    h.fees.trade_fee = broken_on_beta  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await h.run(opportunity(opp_id="second-leg"))  # leg 0 was already reserved: it must be released
    h.assert_books_healthy()
    h.fees.trade_fee = broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await h.run(opportunity(opp_id="after"))  # the reservation estimate needs the fee: fails before trading
    h.assert_books_healthy()


# -- leg-risk policies -----------------------------------------------------------


async def test_hedge_policy_buys_the_missing_leg_elsewhere() -> None:
    h = build(policy="hedge")
    h.books.forced_stale.add(("alpha", "BTCUSDT"))
    report = await h.run(opportunity())
    assert report.status is ExecutionStatus.LEG_RISK_HEDGED
    hedge = [f for f in report.fills if f.venue == "gamma"]
    assert [(f.side, f.qty, f.price, f.leg_index, f.is_unwind) for f in hedge] == [
        (Side.BUY, D("0.5"), D(60_020), 0, False)
    ]
    assert report.realized_net == D(40) - fee("0.5", "60100") - fee("0.5", "60020")
    assert any("hedged 0.5 of leg 0 on gamma:BTCUSDT" in note for note in report.notes)
    assert h.portfolio.available("gamma", "BTC") == D("1.5")
    h.assert_books_healthy()


async def test_hedge_policy_falls_back_to_unwind_without_a_venue() -> None:
    h = build(policy="hedge", instruments=[make_instrument(venue="alpha"), make_instrument(venue="beta")])
    h.books.forced_stale.add(("alpha", "BTCUSDT"))
    report = await h.run(opportunity())
    assert report.status is ExecutionStatus.LEG_RISK_UNWOUND
    assert any("no venue available to hedge" in note for note in report.notes)
    assert [f.is_unwind for f in report.fills] == [False, True]
    h.assert_books_healthy()


async def test_hold_policy_keeps_the_exposure() -> None:
    h = build(policy="hold")
    h.books.forced_stale.add(("alpha", "BTCUSDT"))
    report = await h.run(opportunity())
    assert report.status is ExecutionStatus.LEG_RISK_HELD
    assert any("open exposure on leg 1: sell 0.5 beta:BTCUSDT" in note for note in report.notes)
    assert h.portfolio.available("beta", "BTC") == D("0.5")
    # Selling 0.5 BTC for 60100 when BTC is worth 60000: realised net marks the short at the FX rate.
    assert report.realized_net == D("0.5") * (60_100 - 60_000) - fee("0.5", "60100")
    h.assert_books_healthy()


async def test_unwind_that_cannot_fill_is_held() -> None:
    books = [
        make_book("alpha", "BTCUSDT", asks=[("60000", "1")]),
        BookUpdate(venue="beta", symbol="BTCUSDT", bids=((D(60_100), D(1)),), asks=(), recv_ts_ns=T0),
    ]
    h = build(books=books)
    h.books.forced_stale.add(("alpha", "BTCUSDT"))
    report = await h.run(opportunity())
    assert report.status is ExecutionStatus.LEG_RISK_HELD
    assert any("unwind of leg 1 not sent" in note for note in report.notes)
    h.assert_books_healthy()


# -- other instruments -----------------------------------------------------------


def outcome(venue: str, symbol: str, outcome_key: str) -> Instrument:
    return Instrument(
        venue=venue,
        symbol=symbol,
        kind=InstrumentKind.OUTCOME,
        asset_class=AssetClass.PREDICTION,
        base="OUTCOME",
        quote="USD",
        lot_size=D(1),
        min_qty=D(1),
        event_key="e1",
        outcome_key=outcome_key,
    )


async def test_complete_set_values_the_locked_payout() -> None:
    instruments = [outcome("alpha", "E1-YES", "YES"), outcome("beta", "E1-NO", "NO")]
    books = [
        make_book("alpha", "E1-YES", bids=[("0.44", "200")], asks=[("0.45", "200")]),
        make_book("beta", "E1-NO", bids=[("0.49", "200")], asks=[("0.50", "200")]),
    ]
    h = build(instruments=instruments, books=books, settlement="0.02")
    legs = [
        Leg(
            venue="alpha",
            symbol="E1-YES",
            side=Side.BUY,
            qty=D(100),
            price=D("0.45"),
            limit_price=D("0.45"),
            quote="USD",
        ),
        Leg(
            venue="beta", symbol="E1-NO", side=Side.BUY, qty=D(100), price=D("0.50"), limit_price=D("0.50"), quote="USD"
        ),
    ]
    report = await h.run(opportunity(legs, strategy=StrategyKind.COMPLETE_SET, net="3.9"))
    assert report.status is ExecutionStatus.COMPLETED
    worst_settlement_fee = (D(100) - D(45)) * D("0.02")
    assert (
        report.realized_net == D(100) - D(45) - D(50) - fee("100", "0.45") - fee("100", "0.50") - worst_settlement_fee
    )
    yes = h.portfolio.outcome_position("alpha", "E1-YES")
    assert yes is not None
    assert yes.shares == D(100)
    h.assert_books_healthy()
    assert h.portfolio.settle_outcome("alpha", "E1-YES", won=True) == D(100) - worst_settlement_fee
    assert h.portfolio.settle_outcome("beta", "E1-NO", won=False) == D(0)
    h.assert_books_healthy()


async def test_spot_perp_basis_trade_marks_the_position() -> None:
    perp = make_instrument(
        venue="alpha", symbol="BTC-PERP", base="BTC", quote="USDT", kind=InstrumentKind.PERPETUAL, settle="USDT"
    )
    instruments = [make_instrument(venue="alpha"), perp]
    books = [
        make_book("alpha", "BTCUSDT", asks=[("60000", "1")], bids=[("59990", "1")]),
        make_book("alpha", "BTC-PERP", bids=[("60300", "1")], asks=[("60310", "1")]),
    ]
    h = build(instruments=instruments, books=books, leverage=D(2))
    legs = [
        Leg(
            venue="alpha",
            symbol="BTCUSDT",
            side=Side.BUY,
            qty=D("0.5"),
            price=D(60_000),
            limit_price=D(60_000),
            quote="USDT",
        ),
        Leg(
            venue="alpha",
            symbol="BTC-PERP",
            side=Side.SELL,
            qty=D("0.5"),
            price=D(60_300),
            limit_price=D(60_300),
            quote="USDT",
        ),
    ]
    report = await h.run(opportunity(legs, strategy=StrategyKind.FUNDING))
    assert report.status is ExecutionStatus.COMPLETED
    assert report.realized_net == D(150) - fee("0.5", "60000") - fee("0.5", "60300")
    position = h.portfolio.position("alpha", "BTC-PERP")
    assert position is not None
    assert position.size == D("-0.5")
    assert h.portfolio.ledger.venue_balance("alpha", "USDT", Bucket.MARGIN) == D("15075")
    h.assert_books_healthy()


class NoEstimatorPortfolio:
    """A portfolio without ``funds_required``, to exercise the engine's own estimate."""

    def __init__(self, inner: PaperPortfolio) -> None:
        self._inner = inner

    def available(self, venue: str, asset: str) -> Decimal:
        return self._inner.available(venue, asset)

    def reserve(self, reservation_id: str, venue: str, asset: str, amount: Decimal) -> bool:
        return self._inner.reserve(reservation_id, venue, asset, amount)

    def release(self, reservation_id: str) -> None:
        self._inner.release(reservation_id)

    def apply_fill(self, fill: Fill, instrument: Instrument) -> None:
        self._inner.apply_fill(fill, instrument)

    def balances(self) -> Mapping[str, Mapping[str, Decimal]]:
        return self._inner.balances()

    def equity(self, ccy: str, fx: FxConverter) -> Decimal | None:
        return self._inner.equity(ccy, fx)

    def reconcile(self) -> list[str]:
        return self._inner.reconcile()


async def test_engine_works_with_any_portfolio() -> None:
    h = build()
    wrapped = NoEstimatorPortfolio(h.portfolio)
    assert not isinstance(wrapped, FundsEstimator)
    engine = PaperExecutionEngine(
        ExecutionConfig(random_reject_probability=0, seed=1),
        clock=h.clock,
        books=h.books,
        instruments=h.instruments,
        fees=h.fees,
        fx=h.fx,
        portfolio=wrapped,
        report_ccy="USD",
    )
    report = await drive(h.clock, engine.execute(opportunity(), D(1)))
    assert report.status is ExecutionStatus.COMPLETED
    h.assert_books_healthy()


# -- determinism -----------------------------------------------------------------


async def run_session(seed: int) -> list[bytes]:
    h = build(reject=0.3, seed=seed, jitter=40)
    h.books.add(make_book("alpha", "BTCUSDT", asks=[("60030", "0.4"), ("60040", "1")], ts=T0 + 400 * MS))
    encoded = []
    for i in range(6):
        report = await h.run(opportunity(opp_id=f"o{i}"))
        encoded.append(encode_event(report))
    assert h.portfolio.reconcile() == []
    return encoded


async def test_fixed_seed_with_simulated_clock_is_deterministic() -> None:
    first = await run_session(seed=11)
    second = await run_session(seed=11)
    assert first == second
    third = await run_session(seed=12)
    assert third != first
