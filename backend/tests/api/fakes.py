"""Hand-written fakes satisfying the protocols the API depends on."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any, Literal

from arbiter.api.services import EquityPoint, PnlBreakdown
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
from arbiter.core.models import (
    Alert,
    BookUpdate,
    CostBreakdown,
    EventGroup,
    EventLink,
    ExecutionReport,
    Fill,
    Instrument,
    Leg,
    LegResult,
    Opportunity,
    RiskDecision,
)
from tests.conftest import T0, make_instrument


class FakeBooks:
    def __init__(self) -> None:
        self.books: dict[tuple[str, str], BookUpdate] = {}

    def get(self, venue: str, symbol: str) -> BookUpdate | None:
        return self.books.get((venue, symbol))

    def age_ms(self, venue: str, symbol: str, now_ns: int) -> float | None:
        book = self.get(venue, symbol)
        return None if book is None else (now_ns - book.recv_ts_ns) / 1e6

    def is_fresh(self, venue: str, symbol: str, now_ns: int) -> bool:
        age = self.age_ms(venue, symbol, now_ns)
        return age is not None and age < 3000


class FakeDirectory:
    def __init__(self, instruments: list[Instrument]) -> None:
        self.items = instruments

    def get(self, venue: str, symbol: str) -> Instrument | None:
        return next((i for i in self.items if i.venue == venue and i.symbol == symbol), None)

    def venue_instruments(self, venue: str) -> list[Instrument]:
        return [i for i in self.items if i.venue == venue]

    def by_base(self, base: str, kind: InstrumentKind | None = None) -> list[Instrument]:
        return [i for i in self.items if i.base == base and (kind is None or i.kind == kind)]

    def by_event(self, event_key: str) -> list[Instrument]:
        return [i for i in self.items if i.event_key == event_key]

    def all(self) -> Iterable[Instrument]:
        return list(self.items)


class FakeHealth:
    def __init__(self) -> None:
        self.states: dict[str, VenueState] = {}

    def state(self, venue: str) -> VenueState:
        return self.states.get(venue, VenueState.DISCONNECTED)

    def latency_ms(self, venue: str) -> float | None:
        return 84.2

    def quality(self, venue: str) -> float:
        return 0.98

    def snapshot(self) -> Mapping[str, Mapping[str, Any]]:
        return {
            "alpha": {
                "msg_rate": 41.5,
                "subscribed": 30,
                "books_fresh": 29,
                "last_update_ns": T0 + 5_000_000,
                "reconnects": 1,
                "display_name": "Alpha",
            }
        }


class FakeFx:
    def rate(self, from_ccy: str, to_ccy: str) -> Decimal | None:
        if from_ccy == to_ccy:
            return Decimal(1)
        if {from_ccy, to_ccy} <= {"USD", "USDT"}:
            return Decimal(1)
        return None

    def convert(self, amount: Decimal, from_ccy: str, to_ccy: str) -> Decimal | None:
        rate = self.rate(from_ccy, to_ccy)
        return None if rate is None else amount * rate

    def is_depegged(self, asset: str) -> bool:
        return False


class FakePortfolio:
    def __init__(self) -> None:
        self.totals = {"alpha": {"USDT": Decimal("10012.4"), "BTC": Decimal("0.5")}}
        self.free = {("alpha", "USDT"): Decimal("9012.4"), ("alpha", "BTC"): Decimal("0.5")}

    def available(self, venue: str, asset: str) -> Decimal:
        return self.free.get((venue, asset), Decimal(0))

    def balances(self) -> Mapping[str, Mapping[str, Decimal]]:
        return self.totals

    def equity(self, ccy: str, fx: Any) -> Decimal | None:
        return Decimal("100523.11")

    def reserve(self, reservation_id: str, venue: str, asset: str, amount: Decimal) -> bool:
        return True

    def release(self, reservation_id: str) -> None:
        return None

    def apply_fill(self, fill: Fill, instrument: Instrument) -> None:
        return None

    def reconcile(self) -> list[str]:
        return []


class FakeRisk:
    def __init__(self) -> None:
        self.engaged = False
        self.reason: str | None = None
        self.decision = RiskDecision(approved=True, checks={"kill_switch": True}, reasons=())

    def check(self, opportunity: Opportunity, now_ns: int) -> RiskDecision:
        return self.decision

    def on_execution(self, report: ExecutionReport) -> None:
        return None

    @property
    def kill_switch_engaged(self) -> bool:
        return self.engaged

    def engage_kill_switch(self, reason: str) -> None:
        self.engaged = True
        self.reason = reason

    def release_kill_switch(self) -> None:
        self.engaged = False
        self.reason = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "kill_switch_reason": self.reason,
            "limits": {"max_notional_per_trade": Decimal("1000"), "daily_loss_limit": Decimal("250")},
            "usage": {"daily_pnl": Decimal("23.11"), "open_positions": 2},
            "breakers": [
                {
                    "scope": "venue",
                    "name": "gateio",
                    "open": True,
                    "until_ns": T0 + 600_000_000_000,
                    "reason": "3 failures",
                }
            ],
        }


def _group(status: str = "pending") -> EventGroup:
    return EventGroup(
        canonical_event="evt:fed-cut",
        title="Fed cuts rates?",
        outcomes=("YES", "NO"),
        links=(EventLink(venue="poly", event_key="poly:0xabc", outcome_map={"YES": "YES", "NO": "NO"}),),
        confidence=0.86,
        status=status,
        warnings=("close times differ",),
    )


class FakeMapping:
    def __init__(self) -> None:
        self.groups = [_group()]

    def approved_groups(self) -> list[EventGroup]:
        return [g for g in self.groups if g.status == "approved"]

    def group_for(self, event_key: str) -> EventGroup | None:
        return None

    def list(self, status: str | None = None) -> list[EventGroup]:
        return [g for g in self.groups if status is None or g.status == status]

    def decide(self, canonical_event: str, decision: Literal["approve", "reject"]) -> EventGroup | None:
        for idx, g in enumerate(self.groups):
            if g.canonical_event == canonical_event:
                self.groups[idx] = _group("approved" if decision == "approve" else "rejected")
                return self.groups[idx]
        return None


class FakeRepo:
    async def recent_opportunities(
        self, limit: int, status: str | None = None, strategy: str | None = None
    ) -> list[Opportunity]:
        return [make_opp("opp_db", detected=T0 - 1_000_000_000)]

    async def get_opportunity(self, opportunity_id: str) -> Opportunity | None:
        return make_opp("opp_db") if opportunity_id == "opp_db" else None

    async def recent_executions(self, limit: int) -> list[ExecutionReport]:
        return [make_report("opp_db")]

    async def get_execution(self, opportunity_id: str) -> ExecutionReport | None:
        return None

    async def get_risk_decision(self, opportunity_id: str) -> RiskDecision | None:
        return RiskDecision(approved=False, checks={"max_notional": False}, reasons=("too big",))

    async def equity_points(self, limit: int) -> list[EquityPoint]:
        return [EquityPoint(ts_ns=T0, equity=Decimal("100000"), realized=Decimal(0))]

    async def pnl_breakdown(self) -> PnlBreakdown | None:
        return PnlBreakdown(
            by_strategy={"cross_venue": Decimal("412.10")},
            by_venue={"alpha": Decimal("120")},
            costs={"fees": Decimal("812.10")},
        )

    async def recent_alerts(self, limit: int) -> list[Alert]:
        return []


def make_opp(
    opp_id: str = "opp_1",
    status: OpportunityStatus = OpportunityStatus.DETECTED,
    detected: int = T0,
) -> Opportunity:
    return Opportunity(
        id=opp_id,
        key="cross_venue:BTC:alpha>beta",
        strategy=StrategyKind.CROSS_VENUE,
        status=status,
        legs=(
            Leg(
                venue="alpha",
                symbol="BTCUSDT",
                side=Side.BUY,
                qty=Decimal("0.0150"),
                price=Decimal("64250.10"),
                limit_price=Decimal("64251.00"),
                quote="USDT",
                fee_rate=Decimal("0.001"),
            ),
        ),
        ccy="USD",
        notional=Decimal("963.75"),
        costs=CostBreakdown(gross=Decimal("4.10"), fees=Decimal("2.41"), latency_penalty=Decimal("0.30")),
        net_profit=Decimal("1.34"),
        net_profit_bps=Decimal("13.9"),
        confidence=0.82,
        detected_ns=detected,
        data_ts_ns=detected - 100_000_000,
        updated_ns=detected + 50_000_000,
        meta={"pair": "BTC/USD"},
    )


def make_report(opp_id: str = "opp_1", realized: str = "1.02") -> ExecutionReport:
    return ExecutionReport(
        opportunity_id=opp_id,
        strategy=StrategyKind.CROSS_VENUE,
        status=ExecutionStatus.COMPLETED,
        legs=(
            LegResult(
                leg_index=0,
                status=LegStatus.FILLED,
                requested_qty=Decimal("0.015"),
                filled_qty=Decimal("0.015"),
                avg_price=Decimal("64250.40"),
            ),
        ),
        fills=(
            Fill(
                id="fill_1",
                opportunity_id=opp_id,
                leg_index=0,
                venue="alpha",
                symbol="BTCUSDT",
                side=Side.BUY,
                qty=Decimal("0.015"),
                price=Decimal("64250.40"),
                fee=Decimal("0.96"),
                fee_ccy="USDT",
                liquidity=LiquidityRole.TAKER,
                ts_ns=T0 + 1_500_000_000,
            ),
        ),
        ccy="USD",
        expected_net=Decimal("1.34"),
        realized_net=Decimal(realized),
        started_ns=T0 + 1_300_000_000,
        finished_ns=T0 + 1_520_000_000,
    )


def default_instruments() -> list[Instrument]:
    return [
        make_instrument("alpha", "BTCUSDT", "BTC", "USDT"),
        make_instrument("beta", "XBT/USD", "BTC", "USD", asset_class=AssetClass.CRYPTO),
        make_instrument("beta", "ETHUSD", "ETH", "USD"),
        make_instrument(
            "poly",
            "0xabc-yes",
            "OUTCOME",
            "USD",
            kind=InstrumentKind.OUTCOME,
            asset_class=AssetClass.PREDICTION,
            event_key="evt:fed-cut",
            display_name="Fed cuts rates in December?",
            expiry_ns=T0 + 3_600_000_000_000,
        ),
    ]
