"""Currency conversion from live books, with stablecoin peg monitoring."""

from __future__ import annotations

import asyncio
import statistics
from decimal import Decimal
from typing import NamedTuple

from arbiter.bus.bus import EventBus, Subscription, consume
from arbiter.config.schema import AppConfig
from arbiter.contracts import BookView
from arbiter.core.clock import Clock
from arbiter.core.enums import InstrumentKind
from arbiter.core.events import Topic
from arbiter.core.models import Instrument, InstrumentUpdate
from arbiter.core.numeric import BPS, ONE, ZERO
from arbiter.mapping.assets import canonical_asset, is_fiat, peg_of

PIVOTS: tuple[str, ...] = ("USD", "USDT", "USDC", "EUR")
"""Currencies tried, in order, as the middle hop of a two-hop conversion."""

_PAIR_KINDS = frozenset({InstrumentKind.SPOT, InstrumentKind.FX_PAIR})


class FxRate(NamedTuple):
    """A conversion rate and where it came from."""

    rate: Decimal
    assumed_peg: bool
    """True when a stablecoin was assumed to trade exactly at its peg (low confidence)."""


def _is_currency_like(code: str) -> bool:
    return is_fiat(code) or peg_of(code) is not None


class FxService:
    """Converts between currencies using the platform's own live books.

    Rates come from fresh mid prices of spot and ``fx_pair`` instruments whose
    quote is a fiat currency or stablecoin (``USDT/USD``, ``EUR/USD``,
    ``BTC/USD``...). With several venues listing a pair the median mid is
    used. Inverse pairs, and two-hop paths through USD, USDT, USDC or EUR, are
    supported. A stale, one-sided or crossed book is never used.

    When no live path exists and ``assume_pegs`` is true, a stablecoin is
    taken to be worth exactly its peg currency; :meth:`rate_info` reports this
    through ``FxRate.assumed_peg`` so callers can lower their confidence.
    """

    def __init__(
        self,
        books: BookView,
        clock: Clock,
        bus: EventBus | None = None,
        depeg_threshold_bps: Decimal = Decimal("50"),
        assume_pegs: bool = True,
    ) -> None:
        self._books = books
        self._clock = clock
        self._bus = bus
        self._depeg_threshold_bps = depeg_threshold_bps
        self._assume_pegs = assume_pegs
        self._by_venue: dict[str, list[Instrument]] = {}
        self._pairs: dict[tuple[str, str], list[Instrument]] = {}
        self._sub: Subscription | None = None
        self._task: asyncio.Task[None] | None = None

    @classmethod
    def from_config(
        cls,
        config: AppConfig,
        books: BookView,
        clock: Clock,
        bus: EventBus | None = None,
        assume_pegs: bool = True,
    ) -> FxService:
        """Build a service using ``risk.depeg_threshold_bps`` from the config."""
        return cls(books, clock, bus, config.risk.depeg_threshold_bps, assume_pegs)

    # -- wiring ----------------------------------------------------------
    def start(self) -> None:
        """Subscribe to instrument updates and consume them in a background task."""
        if self._bus is None:
            raise RuntimeError("FxService has no bus")
        if self._task is not None:
            return
        self._sub = self._bus.subscribe(Topic.INSTRUMENTS, "fx.instruments")
        self._task = asyncio.create_task(consume(self._sub, self.on_instruments), name="fx.instruments")

    async def stop(self) -> None:
        """Cancel the background task and unsubscribe."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._bus is not None and self._sub is not None:
            self._bus.unsubscribe(self._sub)
        self._task, self._sub = None, None

    def on_instruments(self, update: InstrumentUpdate) -> None:
        """Replace the venue's candidate rate pairs."""
        self._by_venue[update.venue] = [i for i in update.instruments if self._is_rate_pair(i)]
        pairs: dict[tuple[str, str], list[Instrument]] = {}
        for instruments in self._by_venue.values():
            for inst in instruments:
                pairs.setdefault((inst.base, inst.quote), []).append(inst)
        self._pairs = pairs

    @staticmethod
    def _is_rate_pair(inst: Instrument) -> bool:
        return (
            inst.active
            and inst.kind in _PAIR_KINDS
            and not inst.is_inverse
            and inst.base != inst.quote
            and _is_currency_like(inst.quote)
        )

    # -- rates ---------------------------------------------------------------
    def _live_pair_rate(self, base: str, quote: str) -> Decimal | None:
        """Median fresh mid of ``base/quote`` across venues."""
        now_ns = self._clock.now_ns()
        mids: list[Decimal] = []
        for inst in self._pairs.get((base, quote), ()):
            if not self._books.is_fresh(inst.venue, inst.symbol, now_ns):
                continue
            book = self._books.get(inst.venue, inst.symbol)
            if book is None or book.best_bid is None or book.best_ask is None:
                continue
            bid, ask = book.best_bid[0], book.best_ask[0]
            if bid <= ZERO or ask < bid:
                continue
            mids.append((bid + ask) / 2)
        if not mids:
            return None
        return statistics.median(mids)

    def _edge(self, a: str, b: str, allow_pegs: bool) -> FxRate | None:
        direct = self._live_pair_rate(a, b)
        if direct is not None:
            return FxRate(direct, False)
        inverse = self._live_pair_rate(b, a)
        if inverse is not None:
            return FxRate(ONE / inverse, False)
        if allow_pegs and (peg_of(a) == b or peg_of(b) == a or (peg_of(a) is not None and peg_of(a) == peg_of(b))):
            return FxRate(ONE, True)
        return None

    def _path(self, a: str, b: str, allow_pegs: bool) -> FxRate | None:
        edge = self._edge(a, b, allow_pegs)
        if edge is not None:
            return edge
        for pivot in PIVOTS:
            if pivot in (a, b):
                continue
            first = self._edge(a, pivot, allow_pegs)
            if first is None:
                continue
            second = self._edge(pivot, b, allow_pegs)
            if second is None:
                continue
            return FxRate(first.rate * second.rate, first.assumed_peg or second.assumed_peg)
        return None

    def rate_info(self, from_ccy: str, to_ccy: str) -> FxRate | None:
        """Rate plus whether it relies on an assumed stablecoin peg. None when unknown or stale."""
        a, b = canonical_asset(from_ccy), canonical_asset(to_ccy)
        if a == b:
            return FxRate(ONE, False)
        live = self._path(a, b, allow_pegs=False)
        if live is not None:
            return live
        if self._assume_pegs:
            return self._path(a, b, allow_pegs=True)
        return None

    # -- FxConverter -------------------------------------------------------------
    def rate(self, from_ccy: str, to_ccy: str) -> Decimal | None:
        """Units of ``to_ccy`` per one ``from_ccy``, or None when unknown or stale."""
        info = self.rate_info(from_ccy, to_ccy)
        return None if info is None else info.rate

    def convert(self, amount: Decimal, from_ccy: str, to_ccy: str) -> Decimal | None:
        """``amount`` of ``from_ccy`` expressed in ``to_ccy``, or None when no rate is available."""
        rate = self.rate(from_ccy, to_ccy)
        return None if rate is None else amount * rate

    def is_depegged(self, asset: str) -> bool:
        """True when a stablecoin's live rate to its peg is off by more than the threshold.

        Only live rates count. A stablecoin with no live rate is not reported as
        depegged, because nothing is known; consult :meth:`rate_info` for that.
        """
        code = canonical_asset(asset)
        peg = peg_of(code)
        if peg is None:
            return False
        live = self._path(code, peg, allow_pegs=False)
        if live is None:
            return False
        return abs(live.rate - ONE) * BPS > self._depeg_threshold_bps

    def peg_deviation_bps(self, asset: str) -> Decimal | None:
        """Signed deviation of a stablecoin from its peg in basis points, or None if unknown."""
        code = canonical_asset(asset)
        peg = peg_of(code)
        if peg is None:
            return None
        live = self._path(code, peg, allow_pegs=False)
        return None if live is None else (live.rate - ONE) * BPS
