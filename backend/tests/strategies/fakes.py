"""Small fakes of the ``arbiter.contracts`` protocols for strategy tests."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from arbiter.config.schema import StrategyConfig
from arbiter.core.clock import SimulatedClock
from arbiter.core.enums import AssetClass, InstrumentKind, LiquidityRole, VenueState
from arbiter.core.ids import IdGenerator
from arbiter.core.models import BookUpdate, EventGroup, Instrument
from arbiter.strategies.base import StrategyContext

T0 = 1_750_000_000_000_000_000
NS_MS = 1_000_000


def D(x: str | int) -> Decimal:
    return Decimal(x)


class FakeBooks:
    def __init__(self, clock: SimulatedClock, fresh_ms: int = 3000) -> None:
        self.clock = clock
        self.fresh_ms = fresh_ms
        self.books: dict[tuple[str, str], BookUpdate] = {}

    def put(self, book: BookUpdate) -> BookUpdate:
        self.books[(book.venue, book.symbol)] = book
        return book

    def get(self, venue: str, symbol: str) -> BookUpdate | None:
        return self.books.get((venue, symbol))

    def age_ms(self, venue: str, symbol: str, now_ns: int) -> float | None:
        b = self.get(venue, symbol)
        return None if b is None else (now_ns - b.recv_ts_ns) / NS_MS

    def is_fresh(self, venue: str, symbol: str, now_ns: int) -> bool:
        age = self.age_ms(venue, symbol, now_ns)
        return age is not None and age <= self.fresh_ms


class FakeInstruments:
    def __init__(self, instruments: Iterable[Instrument] = ()) -> None:
        self.items: list[Instrument] = list(instruments)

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


class FakeFees:
    def __init__(self, default: str = "0.001", per_venue: dict[str, str] | None = None, settlement: str = "0") -> None:
        self.default = D(default)
        self.per_venue = {k: D(v) for k, v in (per_venue or {}).items()}
        self.settle = D(settlement)

    def rate(self, instrument: Instrument, role: LiquidityRole = LiquidityRole.TAKER) -> Decimal:
        return self.per_venue.get(instrument.venue, self.default)

    def trade_fee(
        self, instrument: Instrument, qty: Decimal, price: Decimal, role: LiquidityRole = LiquidityRole.TAKER
    ) -> Decimal:
        return qty * price * self.rate(instrument, role)

    def settlement_fee(self, instrument: Instrument, payout: Decimal, cost: Decimal) -> Decimal:
        return max(payout - cost, Decimal(0)) * self.settle

    def withdrawal_fee(self, venue: str, asset: str) -> Decimal | None:
        return None


class FakeFx:
    def __init__(self, rates: dict[tuple[str, str], str] | None = None, depegged: set[str] | None = None) -> None:
        self.rates = {k: D(v) for k, v in (rates or {}).items()}
        self.depegged = depegged or set()

    def rate(self, from_ccy: str, to_ccy: str) -> Decimal | None:
        if from_ccy == to_ccy:
            return Decimal(1)
        return self.rates.get((from_ccy, to_ccy))

    def convert(self, amount: Decimal, from_ccy: str, to_ccy: str) -> Decimal | None:
        r = self.rate(from_ccy, to_ccy)
        return None if r is None else amount * r

    def is_depegged(self, asset: str) -> bool:
        return asset in self.depegged


class FakeBalances:
    def __init__(self, balances: dict[tuple[str, str], str] | None = None, default: str = "0") -> None:
        self.balances = {k: D(v) for k, v in (balances or {}).items()}
        self.default = D(default)

    def available(self, venue: str, asset: str) -> Decimal:
        return self.balances.get((venue, asset), self.default)


class FakeHealth:
    def __init__(self) -> None:
        self.states: dict[str, VenueState] = {}
        self.latencies: dict[str, float] = {}

    def state(self, venue: str) -> VenueState:
        return self.states.get(venue, VenueState.HEALTHY)

    def latency_ms(self, venue: str) -> float | None:
        return self.latencies.get(venue)

    def quality(self, venue: str) -> float:
        return 1.0


class FakeEvents:
    def __init__(self, groups: list[EventGroup]) -> None:
        self.groups = groups

    def approved_groups(self) -> list[EventGroup]:
        return [g for g in self.groups if g.status == "approved"]

    def group_for(self, event_key: str) -> EventGroup | None:
        for g in self.approved_groups():
            if any(link.event_key == event_key for link in g.links):
                return g
        return None


def inst(
    venue: str,
    symbol: str,
    base: str,
    quote: str,
    kind: InstrumentKind = InstrumentKind.SPOT,
    **kw: object,
) -> Instrument:
    defaults: dict[str, object] = {
        "asset_class": AssetClass.CRYPTO,
        "tick_size": D("0.01"),
        "lot_size": D("0.0001"),
        "min_qty": D("0.0001"),
        "min_notional": D("5"),
    }
    defaults.update(kw)
    return Instrument(venue=venue, symbol=symbol, base=base, quote=quote, kind=kind, **defaults)  # type: ignore[arg-type]


def book(
    venue: str,
    symbol: str,
    bids: list[tuple[str, str]],
    asks: list[tuple[str, str]],
    ts: int = T0,
) -> BookUpdate:
    return BookUpdate(
        venue=venue,
        symbol=symbol,
        bids=tuple((D(p), D(s)) for p, s in bids),
        asks=tuple((D(p), D(s)) for p, s in asks),
        recv_ts_ns=ts,
    )


class Env:
    """Bundle of fakes plus a ready-made :class:`StrategyContext`."""

    def __init__(
        self,
        instruments: Iterable[Instrument] = (),
        *,
        config: StrategyConfig | None = None,
        report_ccy: str = "USD",
        balances: dict[tuple[str, str], str] | None = None,
        default_balance: str = "0",
        fx: dict[tuple[str, str], str] | None = None,
        fees: FakeFees | None = None,
        events: FakeEvents | None = None,
        latency_ms: dict[str, float] | None = None,
    ) -> None:
        self.clock = SimulatedClock(start_ns=T0)
        self.books = FakeBooks(self.clock)
        self.instruments = FakeInstruments(instruments)
        self.fees = fees or FakeFees()
        self.fx = FakeFx(fx if fx is not None else {("USDT", "USD"): "1"})
        self.balances = FakeBalances(balances, default_balance)
        self.health = FakeHealth()
        self.ctx = StrategyContext(
            books=self.books,
            instruments=self.instruments,
            fees=self.fees,
            fx=self.fx,
            balances=self.balances,
            health=self.health,
            clock=self.clock,
            ids=IdGenerator(seed=1),
            config=config or StrategyConfig(min_net_profit=D("0.1"), min_net_bps=D("1")),
            report_ccy=report_ccy,
            latency_ms=latency_ms,
            events=events,
        )

    def put(self, b: BookUpdate) -> BookUpdate:
        return self.books.put(b)
