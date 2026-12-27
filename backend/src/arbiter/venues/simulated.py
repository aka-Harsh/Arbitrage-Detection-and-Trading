"""Synthetic venues for demos and tests: ``sim_alpha`` and ``sim_beta``.

Both venues list BTCUSDT and ETHUSDT and publish order books built from one
seeded random-walk mid price per symbol, so they track each other closely. Now
and then one of them is *dislocated*: its whole book shifts by tens of basis
points for a few steps, which is large enough to be a real arbitrage after
fees. Everything is deterministic for a given ``options.seed`` and step number,
fully offline, and driven by the connector ``Clock``, so it also works under
replay. Step ``k`` of both venues sees the same shared mid, so run both venues
with the same ``poll_interval_s`` (default 0.5 s).

Options (``venues.sim_alpha.options``): ``seed`` (default 42),
``volatility_bps`` per step (default 3), ``dislocation_prob`` per step (default
0.02), ``dislocation_bps`` minimum size (default 60), ``levels`` per side (default 10).
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from decimal import Decimal
from typing import ClassVar

from arbiter.core.enums import AssetClass, InstrumentKind
from arbiter.core.models import Instrument
from arbiter.core.numeric import D
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext, VenueConnector

ALPHA_ID = "sim_alpha"
BETA_ID = "sim_beta"
_VENUES = (ALPHA_ID, BETA_ID)
_START_PRICE = {"BTCUSDT": Decimal("60000"), "ETHUSDT": Decimal("3000")}
_SPECS = {
    "BTCUSDT": ("BTC", "USDT", Decimal("0.01"), Decimal("0.0001")),
    "ETHUSDT": ("ETH", "USDT", Decimal("0.01"), Decimal("0.001")),
}
_QUANT = Decimal("0.00000001")


@dataclass(frozen=True, slots=True)
class _Step:
    mid: Decimal
    dislocated: str | None
    offset_bps: Decimal


class SharedPath:
    """The common mid price and dislocation schedule of one symbol.

    Steps are generated lazily and sequentially from ``seed``, so any two
    instances with the same arguments agree on every step.
    """

    def __init__(
        self,
        seed: int,
        symbol: str,
        volatility_bps: float = 3.0,
        dislocation_prob: float = 0.02,
        dislocation_bps: float = 60.0,
    ) -> None:
        self._rng = random.Random(f"{seed}:{symbol}:path")
        self._vol = volatility_bps / 10_000
        self._prob = dislocation_prob
        self._min_bps = dislocation_bps
        self._log_price = 0.0
        self._start = _START_PRICE[symbol]
        self._steps: list[_Step] = []
        self._remaining = 0
        self._venue = ""
        self._bps = 0.0

    def at(self, k: int) -> _Step:
        """The shared state at step ``k`` (0-based)."""
        while len(self._steps) <= k:
            self._advance()
        return self._steps[k]

    def _advance(self) -> None:
        rng = self._rng
        self._log_price += rng.gauss(0.0, self._vol)
        # Mean-revert gently so the price stays near its start over long runs.
        self._log_price *= 0.9995
        if self._remaining == 0 and rng.random() < self._prob:
            self._remaining = rng.randint(4, 8)
            self._venue = rng.choice(_VENUES)
            self._bps = rng.choice((-1.0, 1.0)) * (self._min_bps + rng.random() * 60.0)
        mid = (self._start * D(math.exp(self._log_price))).quantize(_QUANT)
        if self._remaining > 0:
            self._remaining -= 1
            self._steps.append(_Step(mid, self._venue, D(round(self._bps, 2))))
        else:
            self._steps.append(_Step(mid, None, Decimal(0)))


_PATHS: dict[tuple[object, ...], SharedPath] = {}


def shared_path(
    seed: int, symbol: str, volatility_bps: float, dislocation_prob: float, dislocation_bps: float
) -> SharedPath:
    """The process-wide :class:`SharedPath` for these parameters, so both venues share one walk."""
    key = (seed, symbol, volatility_bps, dislocation_prob, dislocation_bps)
    path = _PATHS.get(key)
    if path is None:
        path = _PATHS[key] = SharedPath(seed, symbol, volatility_bps, dislocation_prob, dislocation_bps)
    return path


def reset_shared_paths() -> None:
    """Forget cached paths (used by tests that need fresh state)."""
    _PATHS.clear()


class _SimConnector(VenueConnector):
    """Shared behaviour of the two simulated venues."""

    asset_class = AssetClass.CRYPTO
    requires_credentials = False
    half_spread_bps: ClassVar[float] = 1.0
    size_scale: ClassVar[float] = 1.0

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        opts = self.config.options
        self.seed = int(opts.get("seed", 42))
        self.levels = int(opts.get("levels", 10))
        self._params = (
            float(opts.get("volatility_bps", 3.0)),
            float(opts.get("dislocation_prob", 0.02)),
            float(opts.get("dislocation_bps", 60.0)),
        )
        self.step = 0
        self._books: dict[str, L2Book] = {}

    @property
    def interval_s(self) -> float:
        """Seconds between steps."""
        return self.config.poll_interval_s or 0.5

    async def load_instruments(self) -> list[Instrument]:
        """The two simulated spot markets."""
        return [
            Instrument(
                venue=self.venue_id,
                symbol=symbol,
                kind=InstrumentKind.SPOT,
                asset_class=AssetClass.CRYPTO,
                base=base,
                quote=quote,
                tick_size=tick,
                lot_size=lot,
                min_qty=lot,
                min_notional=Decimal("5"),
            )
            for symbol, (base, quote, tick, lot) in _SPECS.items()
        ]

    async def stream(self, instruments: list[Instrument]) -> None:
        """Publish one book per instrument every ``interval_s`` of clock time, forever."""
        while True:
            self.publish_step(instruments)
            await self.ctx.clock.sleep(self.interval_s)

    def publish_step(self, instruments: list[Instrument]) -> None:
        """Publish the books for the current step and advance the step counter."""
        now = self.now_ns()
        for inst in instruments:
            book = self._books.get(inst.symbol)
            if book is None:
                book = self._books[inst.symbol] = L2Book(self.venue_id, inst.symbol)
            self._fill_book(book, inst)
            book.seq = self.step
            book.exchange_ts_ns = now
            self.publish_book(book, now)
        self.step += 1
        self.mark_healthy()

    def book_for(self, inst: Instrument, step: int) -> L2Book:
        """Build the book this venue shows for ``inst`` at ``step`` (no publishing, no state change)."""
        book = L2Book(self.venue_id, inst.symbol)
        saved, self.step = self.step, step
        try:
            self._fill_book(book, inst)
        finally:
            self.step = saved
        return book

    def _fill_book(self, book: L2Book, inst: Instrument) -> None:
        shared = shared_path(self.seed, inst.symbol, *self._params).at(self.step)
        mid = shared.mid
        if shared.dislocated == self.venue_id:
            mid = mid * (1 + shared.offset_bps / 10_000)
        rng = random.Random(f"{self.seed}:{self.venue_id}:{inst.symbol}:{self.step}")
        half = mid * D(self.half_spread_bps) / 10_000
        tick = inst.tick_size
        best_bid = ((mid - half) / tick).to_integral_value(rounding="ROUND_FLOOR") * tick
        best_ask = ((mid + half) / tick).to_integral_value(rounding="ROUND_CEILING") * tick
        if best_ask <= best_bid:
            best_ask = best_bid + tick
        base_size = Decimal("0.5") if inst.base == "BTC" else Decimal("5")
        bids: list[tuple[Decimal, Decimal]] = []
        asks: list[tuple[Decimal, Decimal]] = []
        for n in range(self.levels):
            gap = (mid * D(n * (1 + n // 3)) / 20_000 / tick).to_integral_value(rounding="ROUND_FLOOR") * tick
            size = (base_size * D(self.size_scale) * D(round(0.5 + rng.random(), 4))).quantize(inst.lot_size)
            bids.append((best_bid - gap, size))
            size = (base_size * D(self.size_scale) * D(round(0.5 + rng.random(), 4))).quantize(inst.lot_size)
            asks.append((best_ask + gap, size))
        book.apply_snapshot(bids, asks)

    def rank_key(self, instrument: Instrument) -> float:
        """BTC first, then ETH."""
        return 1.0 if instrument.base == "BTC" else 0.5


class SimAlphaConnector(_SimConnector):
    """Synthetic venue with a tight spread and deep books."""

    venue_id = ALPHA_ID
    display_name = "Simulated Alpha"
    half_spread_bps = 1.0
    size_scale = 1.0


class SimBetaConnector(_SimConnector):
    """Synthetic venue with a slightly wider spread and thinner books."""

    venue_id = BETA_ID
    display_name = "Simulated Beta"
    half_spread_bps = 1.5
    size_scale = 0.7
