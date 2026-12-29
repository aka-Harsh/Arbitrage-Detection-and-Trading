from __future__ import annotations

import asyncio
from decimal import Decimal

from arbiter.bus.bus import EventBus
from arbiter.contracts import VenueHealth
from arbiter.core.clock import NS_PER_MS, NS_PER_SECOND, SimulatedClock
from arbiter.core.enums import Severity, VenueState
from arbiter.core.events import Topic
from arbiter.core.models import Alert, BookUpdate, InstrumentUpdate, TradeTick, VenueStatusUpdate
from arbiter.marketdata.health import HealthMonitor
from tests.conftest import T0, make_book, make_instrument


def _book(recv: int, exch: int | None = None, seq: int | None = None, symbol: str = "BTCUSDT") -> BookUpdate:
    base = make_book(symbol=symbol, ts=recv)
    return BookUpdate(
        venue="alpha", symbol=symbol, bids=base.bids, asks=base.asks, recv_ts_ns=recv, exchange_ts_ns=exch, seq=seq
    )


def _status(state: VenueState, ts: int = T0) -> VenueStatusUpdate:
    return VenueStatusUpdate(venue="alpha", state=state, ts_ns=ts)


def _monitor() -> tuple[HealthMonitor, EventBus, SimulatedClock]:
    bus, clock = EventBus(), SimulatedClock(T0)
    return HealthMonitor(bus, clock, venues=["alpha"], freshness_ms={"alpha": 1_000}), bus, clock


def test_protocol_and_defaults() -> None:
    mon, _, _ = _monitor()
    assert isinstance(mon, VenueHealth)
    assert mon.state("alpha") is VenueState.STARTING
    assert mon.state("unknown") is VenueState.STARTING
    assert mon.latency_ms("alpha") is None
    assert mon.quality("alpha") == 0.0


def test_state_tracking_and_reconnects() -> None:
    mon, _, _ = _monitor()
    mon.on_venue_status(_status(VenueState.HEALTHY))
    assert mon.state("alpha") is VenueState.HEALTHY
    assert mon.quality("alpha") == 1.0
    mon.on_venue_status(_status(VenueState.DISCONNECTED))
    assert mon.quality("alpha") == 0.0
    mon.on_venue_status(_status(VenueState.CONNECTING))
    mon.on_venue_status(_status(VenueState.HEALTHY))
    assert mon.snapshot()["alpha"]["reconnects"] == 1
    assert mon.quality("alpha") == 0.75  # one disconnect penalty remains


def test_median_latency() -> None:
    mon, _, _ = _monitor()
    for i, lat_ms in enumerate([10, 20, 1000, 30, 40]):
        recv = T0 + i
        mon.on_book(_book(recv, exch=recv - lat_ms * NS_PER_MS))
    assert mon.latency_ms("alpha") == 30.0


def test_message_rate_window() -> None:
    mon, _, clock = _monitor()
    for i in range(50):
        mon.on_book(_book(T0 + i * 100 * NS_PER_MS - 5 * NS_PER_SECOND))
    mon.on_trade(TradeTick(venue="alpha", symbol="X", price=Decimal("1"), size=Decimal("1"), side=None, recv_ts_ns=T0))
    assert mon.msg_rate("alpha") == 5.1
    clock.advance_to(T0 + 20 * NS_PER_SECOND)
    assert mon.msg_rate("alpha") == 0.0


def test_quality_penalties_gaps_and_resyncs() -> None:
    mon, _, clock = _monitor()
    mon.on_venue_status(_status(VenueState.HEALTHY))
    mon.on_book(_book(T0, seq=1))
    mon.on_book(_book(T0, seq=2))
    assert mon.quality("alpha") == 1.0
    mon.on_book(_book(T0, seq=5))  # forward jump: normal with conflation, no penalty
    assert mon.quality("alpha") == 1.0
    mon.on_book(_book(T0, seq=3))  # backwards: the connector resynced
    assert mon.quality("alpha") == 0.98
    mon.on_venue_status(_status(VenueState.SYNCING))
    mon.on_venue_status(_status(VenueState.HEALTHY))
    assert mon.state("alpha") is VenueState.HEALTHY
    assert round(mon.quality("alpha"), 2) == 0.93
    clock.advance_to(T0 + 400 * NS_PER_SECOND)  # penalties age out
    assert mon.quality("alpha") == 1.0


def test_degraded_caps_quality() -> None:
    mon, _, _ = _monitor()
    mon.on_venue_status(_status(VenueState.DEGRADED))
    assert mon.quality("alpha") == 0.5


def test_check_marks_stale_publishes_status_and_alert() -> None:
    mon, bus, clock = _monitor()
    status_sub = bus.subscribe(Topic.VENUE_STATUS, "t")
    alert_sub = bus.subscribe(Topic.ALERT, "t")
    mon.on_venue_status(_status(VenueState.HEALTHY))
    mon.on_book(_book(T0, symbol="A"))
    mon.on_book(_book(T0 + 900 * NS_PER_MS, symbol="B"))
    assert mon.check(T0 + 1_500 * NS_PER_MS) == []  # B still fresh
    assert mon.check(T0 + 2_500 * NS_PER_MS) == ["alpha"]
    assert mon.state("alpha") is VenueState.STALE
    status = status_sub.get_nowait()
    assert status.state is VenueState.STALE
    assert status.venue == "alpha"
    alert = alert_sub.get_nowait()
    assert isinstance(alert, Alert)
    assert alert.code == "venue_stale"
    assert alert.severity is Severity.WARNING
    mon.on_venue_status(status)  # echo of our own publish: no double counting
    assert mon.quality("alpha") == 0.0
    assert mon.check(T0 + 9_000 * NS_PER_MS) == []  # already stale
    assert alert_sub.get_nowait() is None
    clock.advance_to(T0 + 9_000 * NS_PER_MS)
    # a new book revives the venue and says so on the bus
    mon.on_book(_book(T0 + 9_000 * NS_PER_MS, symbol="A"))
    assert mon.state("alpha") is VenueState.HEALTHY
    assert status_sub.get_nowait().state is VenueState.HEALTHY
    assert mon.quality("alpha") == 0.85


def test_check_ignores_venues_without_books_or_not_active() -> None:
    mon, _, _ = _monitor()
    mon.on_venue_status(_status(VenueState.HEALTHY))
    assert mon.check(T0 + 100 * NS_PER_SECOND) == []  # no books known
    mon.on_book(_book(T0))
    mon.on_venue_status(_status(VenueState.DISCONNECTED))
    assert mon.check(T0 + 100 * NS_PER_SECOND) == []


def test_snapshot_shape() -> None:
    mon, _, _ = _monitor()
    mon.on_instruments(
        InstrumentUpdate(venue="alpha", instruments=(make_instrument(), make_instrument(symbol="ETHUSDT")), ts_ns=T0)
    )
    mon.on_venue_status(_status(VenueState.HEALTHY))
    mon.on_book(_book(T0, exch=T0 - 84 * NS_PER_MS, symbol="BTCUSDT"))
    mon.on_book(_book(T0 - 5_000 * NS_PER_MS, symbol="ETHUSDT"))
    snap = mon.snapshot()["alpha"]
    assert set(snap) == {
        "venue",
        "display_name",
        "asset_class",
        "state",
        "reason",
        "latency_ms",
        "quality",
        "msg_rate",
        "instruments",
        "subscribed",
        "books_fresh",
        "last_update_ms",
        "reconnects",
    }
    assert snap["state"] == "healthy"
    assert snap["display_name"] == "Alpha"
    assert snap["asset_class"] == "crypto"
    assert snap["latency_ms"] == 84.0
    assert snap["instruments"] == 2
    assert snap["subscribed"] == 2
    assert snap["books_fresh"] == 1
    assert snap["last_update_ms"] == T0 // NS_PER_MS


def test_disabled_venues() -> None:
    mon = HealthMonitor(EventBus(), SimulatedClock(T0), venues=["a"], disabled=["b"])
    assert mon.state("b") is VenueState.DISABLED
    assert mon.snapshot()["b"]["state"] == "disabled"


async def test_bus_wiring_and_periodic_check() -> None:
    mon, bus, clock = _monitor()
    mon.start(check_interval_s=1.0)
    bus.publish(Topic.VENUE_STATUS, _status(VenueState.HEALTHY))
    bus.publish(Topic.BOOK, _book(T0))
    await asyncio.sleep(0.01)
    assert mon.state("alpha") is VenueState.HEALTHY
    clock.advance_to(T0 + 1 * NS_PER_SECOND)  # wakes the loop; book is 1000 ms old, still fresh
    await asyncio.sleep(0.01)
    assert mon.state("alpha") is VenueState.HEALTHY
    clock.advance_to(T0 + 3 * NS_PER_SECOND)
    await asyncio.sleep(0.01)
    clock.advance_to(T0 + 4 * NS_PER_SECOND)
    await asyncio.sleep(0.01)
    assert mon.state("alpha") is VenueState.STALE
    await mon.stop()
