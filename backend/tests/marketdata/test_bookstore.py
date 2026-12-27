from __future__ import annotations

import asyncio

from arbiter.bus.bus import EventBus
from arbiter.contracts import BookView
from arbiter.core.clock import NS_PER_MS
from arbiter.core.enums import VenueState
from arbiter.core.events import Topic
from arbiter.core.models import VenueStatusUpdate
from arbiter.marketdata.bookstore import BookStore
from tests.conftest import T0, make_book


def test_implements_protocol() -> None:
    assert isinstance(BookStore(), BookView)


def test_latest_book_and_age() -> None:
    store = BookStore()
    assert store.get("alpha", "BTCUSDT") is None
    assert store.age_ms("alpha", "BTCUSDT", T0) is None
    store.on_book(make_book(ts=T0))
    newer = make_book(ts=T0 + 5 * NS_PER_MS, bids=[("102", "1")], asks=[("103", "1")])
    store.on_book(newer)
    store.on_book(make_book(ts=T0 + NS_PER_MS))  # older one is ignored
    assert store.get("alpha", "BTCUSDT") == newer
    assert store.age_ms("alpha", "BTCUSDT", T0 + 15 * NS_PER_MS) == 10.0


def test_freshness_uses_per_venue_threshold() -> None:
    store = BookStore(freshness_ms={"slow": 60_000})
    store.on_book(make_book(venue="fast", ts=T0))
    store.on_book(make_book(venue="slow", ts=T0))
    now = T0 + 10_000 * NS_PER_MS
    assert not store.is_fresh("fast", "BTCUSDT", now)  # default 3000 ms
    assert store.is_fresh("slow", "BTCUSDT", now)
    assert store.is_fresh("fast", "BTCUSDT", T0 + 3_000 * NS_PER_MS)
    assert not store.is_fresh("fast", "MISSING", T0)


def test_drops_books_on_bad_states() -> None:
    for state in (VenueState.DISCONNECTED, VenueState.FAILED, VenueState.STALE):
        store = BookStore()
        store.on_book(make_book(venue="a"))
        store.on_book(make_book(venue="b"))
        store.on_venue_status(VenueStatusUpdate(venue="a", state=state, ts_ns=T0))
        assert store.get("a", "BTCUSDT") is None
        assert store.get("b", "BTCUSDT") is not None


def test_keeps_books_on_healthy_and_degraded() -> None:
    store = BookStore()
    store.on_book(make_book())
    for state in (VenueState.HEALTHY, VenueState.DEGRADED, VenueState.SYNCING):
        store.on_venue_status(VenueStatusUpdate(venue="alpha", state=state, ts_ns=T0))
    assert store.get("alpha", "BTCUSDT") is not None


async def test_bus_wiring() -> None:
    bus = EventBus()
    store = BookStore(bus)
    store.start()
    bus.publish(Topic.BOOK, make_book())
    await asyncio.sleep(0.01)
    assert store.get("alpha", "BTCUSDT") is not None
    bus.publish(Topic.VENUE_STATUS, VenueStatusUpdate(venue="alpha", state=VenueState.DISCONNECTED, ts_ns=T0))
    await asyncio.sleep(0.01)
    assert store.get("alpha", "BTCUSDT") is None
    await store.stop()


def test_fresh_count() -> None:
    store = BookStore()
    store.on_book(make_book(symbol="A", ts=T0))
    store.on_book(make_book(symbol="B", ts=T0 - 10_000 * NS_PER_MS))
    assert store.fresh_count("alpha", T0) == 1
