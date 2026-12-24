"""Tests for the Frankfurter FX reference-rate connector."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from arbiter.bus.bus import EventBus, Subscription
from arbiter.config.schema import VenueConfig
from arbiter.core.clock import SimulatedClock
from arbiter.core.enums import AssetClass, InstrumentKind
from arbiter.core.events import Topic
from arbiter.core.models import BookUpdate
from arbiter.venues.base import ConnectorContext
from arbiter.venues.fx.frankfurter import FrankfurterConnector
from tests.conftest import T0

FIXTURES = Path(__file__).parents[1] / "fixtures" / "frankfurter"


class FakeHttp:
    """Minimal stand-in for ``HttpClient`` that returns one canned payload."""

    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.calls: list[tuple[str, dict[str, object] | None]] = []

    async def get_json(self, path: str, params: dict[str, object] | None = None, **_: object) -> object:
        self.calls.append((path, params))
        return self.payload


def _load(name: str) -> object:
    return json.loads((FIXTURES / name).read_text())


def _connector(bus: EventBus, clock: SimulatedClock, quotes: list[str]) -> FrankfurterConnector:
    config = VenueConfig(quotes=quotes, kinds=["fx_pair"])
    return FrankfurterConnector(ConnectorContext(bus=bus, clock=clock, config=config))


def _drain(sub: Subscription) -> list[BookUpdate]:
    events: list[BookUpdate] = []
    while True:
        event = sub.get_nowait()
        if event is None:
            return events
        assert isinstance(event, BookUpdate)
        events.append(event)


async def test_load_instruments_builds_usd_pairs(bus: EventBus, clock: SimulatedClock) -> None:
    connector = _connector(bus, clock, ["USD", "EUR", "GBP", "JPY"])

    instruments = await connector.load_instruments()

    assert [i.symbol for i in instruments] == ["USDEUR", "USDGBP", "USDJPY"]
    for instrument in instruments:
        assert instrument.venue == "frankfurter"
        assert instrument.kind is InstrumentKind.FX_PAIR
        assert instrument.asset_class is AssetClass.FX
        assert instrument.base == "USD"
        assert instrument.quote == instrument.symbol.removeprefix("USD")


async def test_poll_once_publishes_one_level_books(bus: EventBus, clock: SimulatedClock) -> None:
    connector = _connector(bus, clock, ["USD", "EUR", "GBP", "JPY"])
    connector.subscribed = await connector.load_instruments()
    fake = FakeHttp(_load("latest.json"))
    connector._client = fake  # type: ignore[assignment]
    sub = bus.subscribe(Topic.BOOK, "test")

    await connector._poll_once()

    books = {book.symbol: book for book in _drain(sub)}
    assert set(books) == {"USDEUR", "USDGBP", "USDJPY"}
    eur = books["USDEUR"]
    assert eur.bids == ((Decimal("0.91684"), Decimal("1000000")),)
    assert eur.asks == ((Decimal("0.91684"), Decimal("1000000")),)
    assert eur.recv_ts_ns == T0
    assert eur.exchange_ts_ns == int(datetime(2026, 12, 1, 16, tzinfo=UTC).timestamp()) * 1_000_000_000
    assert fake.calls == [("latest", {"from": "USD"})]


async def test_missing_rate_is_skipped(bus: EventBus, clock: SimulatedClock) -> None:
    connector = _connector(bus, clock, ["USD", "EUR", "NZD"])
    connector.subscribed = await connector.load_instruments()
    connector._client = FakeHttp(_load("latest.json"))  # type: ignore[assignment]
    sub = bus.subscribe(Topic.BOOK, "test")

    await connector._poll_once()

    assert {book.symbol for book in _drain(sub)} == {"USDEUR"}


@pytest.mark.live
async def test_live_frankfurter_returns_a_book(bus: EventBus, clock: SimulatedClock) -> None:
    connector = _connector(bus, clock, ["USD", "EUR", "GBP"])
    connector.subscribed = await connector.load_instruments()
    sub = bus.subscribe(Topic.BOOK, "live")
    try:
        await connector._poll_once()
    finally:
        await connector.close()

    books = _drain(sub)
    assert books
    assert all(book.bids and book.asks for book in books)
