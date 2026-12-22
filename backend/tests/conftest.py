"""Shared test fixtures."""

from __future__ import annotations

from decimal import Decimal

import pytest

from arbiter.bus.bus import EventBus
from arbiter.core.clock import SimulatedClock
from arbiter.core.enums import AssetClass, InstrumentKind
from arbiter.core.models import BookUpdate, Instrument

T0 = 1_750_000_000_000_000_000  # a fixed Unix time in ns


@pytest.fixture
def clock() -> SimulatedClock:
    return SimulatedClock(start_ns=T0)


@pytest.fixture
def bus() -> EventBus:
    return EventBus()


def make_instrument(
    venue: str = "alpha",
    symbol: str = "BTCUSDT",
    base: str = "BTC",
    quote: str = "USDT",
    kind: InstrumentKind = InstrumentKind.SPOT,
    **kw: object,
) -> Instrument:
    defaults: dict[str, object] = {
        "asset_class": AssetClass.CRYPTO,
        "tick_size": Decimal("0.01"),
        "lot_size": Decimal("0.0001"),
        "min_qty": Decimal("0.0001"),
        "min_notional": Decimal("5"),
    }
    defaults.update(kw)
    return Instrument(venue=venue, symbol=symbol, base=base, quote=quote, kind=kind, **defaults)  # type: ignore[arg-type]


def make_book(
    venue: str = "alpha",
    symbol: str = "BTCUSDT",
    bids: list[tuple[str, str]] | None = None,
    asks: list[tuple[str, str]] | None = None,
    ts: int = T0,
) -> BookUpdate:
    return BookUpdate(
        venue=venue,
        symbol=symbol,
        bids=tuple((Decimal(p), Decimal(s)) for p, s in (bids or [("100", "1")])),
        asks=tuple((Decimal(p), Decimal(s)) for p, s in (asks or [("101", "1")])),
        recv_ts_ns=ts,
    )
