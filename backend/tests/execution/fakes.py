"""Small fakes of the contracts protocols used by the ledger and execution tests."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from arbiter.core.clock import Clock
from arbiter.core.enums import InstrumentKind, LiquidityRole, VenueState
from arbiter.core.models import BookUpdate, Instrument
from arbiter.core.numeric import ZERO


class FakeFx:
    """Rates to USD per asset; converts through USD."""

    def __init__(self, to_usd: dict[str, str] | None = None) -> None:
        self.to_usd: dict[str, Decimal] = {"USD": Decimal(1)}
        for asset, rate in (to_usd or {}).items():
            self.to_usd[asset] = Decimal(rate)
        self.depegged: set[str] = set()

    def rate(self, from_ccy: str, to_ccy: str) -> Decimal | None:
        if from_ccy == to_ccy:
            return Decimal(1)
        a = self.to_usd.get(from_ccy)
        b = self.to_usd.get(to_ccy)
        if a is None or b is None:
            return None
        return a / b

    def convert(self, amount: Decimal, from_ccy: str, to_ccy: str) -> Decimal | None:
        rate = self.rate(from_ccy, to_ccy)
        return None if rate is None else amount * rate

    def is_depegged(self, asset: str) -> bool:
        return asset in self.depegged


class FakeFees:
    """A flat taker rate on notional and a rate on settlement winnings."""

    def __init__(self, taker: str = "0.001", settlement: str = "0") -> None:
        self.taker = Decimal(taker)
        self.settlement = Decimal(settlement)

    def rate(self, instrument: Instrument, role: LiquidityRole = LiquidityRole.TAKER) -> Decimal:
        return self.taker

    def trade_fee(
        self,
        instrument: Instrument,
        qty: Decimal,
        price: Decimal,
        role: LiquidityRole = LiquidityRole.TAKER,
    ) -> Decimal:
        return qty * instrument.contract_size * price * self.taker

    def settlement_fee(self, instrument: Instrument, payout: Decimal, cost: Decimal) -> Decimal:
        return max(ZERO, payout - cost) * self.settlement

    def withdrawal_fee(self, venue: str, asset: str) -> Decimal | None:
        return None


class FakeBooks:
    """Books per venue and symbol that become current when the clock reaches their ``recv_ts_ns``.

    Adding a book with a future timestamp simulates the market moving while
    an order is in flight.
    """

    def __init__(self, clock: Clock, books: Iterable[BookUpdate] = (), freshness_ms: float = 3_000) -> None:
        self._clock = clock
        self.freshness_ms = freshness_ms
        self._schedule: dict[tuple[str, str], list[BookUpdate]] = {}
        self.forced_stale: set[tuple[str, str]] = set()
        for book in books:
            self.add(book)

    def add(self, book: BookUpdate) -> None:
        books = self._schedule.setdefault((book.venue, book.symbol), [])
        books.append(book)
        books.sort(key=lambda b: b.recv_ts_ns)

    def _current(self, venue: str, symbol: str, now_ns: int) -> BookUpdate | None:
        current = None
        for book in self._schedule.get((venue, symbol), []):
            if book.recv_ts_ns <= now_ns:
                current = book
        return current

    def get(self, venue: str, symbol: str) -> BookUpdate | None:
        return self._current(venue, symbol, self._clock.now_ns())

    def age_ms(self, venue: str, symbol: str, now_ns: int) -> float | None:
        book = self._current(venue, symbol, now_ns)
        return None if book is None else (now_ns - book.recv_ts_ns) / 1_000_000

    def is_fresh(self, venue: str, symbol: str, now_ns: int) -> bool:
        if (venue, symbol) in self.forced_stale:
            return False
        age = self.age_ms(venue, symbol, now_ns)
        return age is not None and age <= self.freshness_ms


class FakeInstruments:
    def __init__(self, instruments: Iterable[Instrument] = ()) -> None:
        self._by_key: dict[tuple[str, str], Instrument] = {}
        for instrument in instruments:
            self.add(instrument)

    def add(self, instrument: Instrument) -> None:
        self._by_key[(instrument.venue, instrument.symbol)] = instrument

    def get(self, venue: str, symbol: str) -> Instrument | None:
        return self._by_key.get((venue, symbol))

    def venue_instruments(self, venue: str) -> list[Instrument]:
        return [i for (v, _), i in sorted(self._by_key.items()) if v == venue]

    def by_base(self, base: str, kind: InstrumentKind | None = None) -> list[Instrument]:
        return [i for _, i in sorted(self._by_key.items()) if i.base == base and (kind is None or i.kind is kind)]

    def by_event(self, event_key: str) -> list[Instrument]:
        return [i for _, i in sorted(self._by_key.items()) if i.event_key == event_key]

    def all(self) -> Iterable[Instrument]:
        return list(self._by_key.values())


class FakeHealth:
    def __init__(self, latency: dict[str, float] | None = None) -> None:
        self.states: dict[str, VenueState] = {}
        self.latency = latency or {}

    def state(self, venue: str) -> VenueState:
        return self.states.get(venue, VenueState.HEALTHY)

    def latency_ms(self, venue: str) -> float | None:
        return self.latency.get(venue)

    def quality(self, venue: str) -> float:
        return 1.0
