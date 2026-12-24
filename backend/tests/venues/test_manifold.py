"""Tests for the Manifold Markets prediction connector."""

from __future__ import annotations

import json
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
from arbiter.venues.prediction.manifold import ManifoldConnector
from tests.conftest import T0

FIXTURES = Path(__file__).parents[1] / "fixtures" / "manifold"


class FakeHttp:
    """Minimal stand-in for ``HttpClient`` backed by a path-to-payload map."""

    def __init__(self, payloads: dict[str, object]) -> None:
        self.payloads = payloads
        self.calls: list[tuple[str, dict[str, object] | None]] = []

    async def get_json(self, path: str, params: dict[str, object] | None = None, **_: object) -> object:
        self.calls.append((path, params))
        return self.payloads[path]


def _load(name: str) -> object:
    return json.loads((FIXTURES / name).read_text())


def _connector(bus: EventBus, clock: SimulatedClock, max_symbols: int = 3) -> ManifoldConnector:
    config = VenueConfig(quotes=["MANA"], kinds=["outcome"], max_symbols=max_symbols)
    return ManifoldConnector(ConnectorContext(bus=bus, clock=clock, config=config))


def _drain(sub: Subscription) -> list[BookUpdate]:
    events: list[BookUpdate] = []
    while True:
        event = sub.get_nowait()
        if event is None:
            return events
        assert isinstance(event, BookUpdate)
        events.append(event)


async def test_load_instruments_parses_binary_markets(bus: EventBus, clock: SimulatedClock) -> None:
    connector = _connector(bus, clock)
    fake = FakeHttp({"v0/search-markets": _load("search_markets.json")})
    connector._client = fake  # type: ignore[assignment]

    instruments = await connector.load_instruments()

    assert [i.symbol for i in instruments] == ["abc123:YES", "abc123:NO", "def456:YES", "def456:NO"]
    assert fake.calls[0][0] == "v0/search-markets"
    assert fake.calls[0][1] == {
        "term": "",
        "sort": "liquidity",
        "filter": "open",
        "contractType": "BINARY",
        "limit": 3,
    }
    yes = instruments[0]
    assert yes.venue == "manifold"
    assert yes.kind is InstrumentKind.OUTCOME
    assert yes.asset_class is AssetClass.PREDICTION
    assert yes.base == "OUTCOME"
    assert yes.quote == "MANA"
    assert yes.event_key == "manifold:abc123"
    assert yes.outcome_key == "YES"
    assert yes.display_name == "Will it rain in London tomorrow?"
    assert yes.tags == ("closes:2026-01-01T00:00:00Z",)
    assert yes.expiry_ns == 1767225600000 * 1_000_000
    assert instruments[1].outcome_key == "NO"
    assert instruments[2].event_key == "manifold:def456"


async def test_poll_once_publishes_yes_and_no_books(bus: EventBus, clock: SimulatedClock) -> None:
    connector = _connector(bus, clock)
    connector._client = FakeHttp({"v0/search-markets": _load("search_markets.json")})  # type: ignore[assignment]
    connector.subscribed = await connector.load_instruments()
    connector._client = FakeHttp(
        {
            "v0/market/abc123": _load("market_abc123.json"),
            "v0/market/def456": _load("market_def456.json"),
        }
    )  # type: ignore[assignment]
    sub = bus.subscribe(Topic.BOOK, "test")

    await connector._poll_once()

    books = {book.symbol: book for book in _drain(sub)}
    assert set(books) == {"abc123:YES", "abc123:NO", "def456:YES", "def456:NO"}
    assert books["abc123:YES"].asks == ((Decimal("0.62"), Decimal("100")),)
    assert books["abc123:YES"].bids == ((Decimal("0.61"), Decimal("100")),)
    assert books["abc123:NO"].asks == ((Decimal("0.38"), Decimal("100")),)
    assert books["abc123:NO"].bids == ((Decimal("0.37"), Decimal("100")),)
    assert books["def456:YES"].asks == ((Decimal("0.35"), Decimal("100")),)
    assert books["def456:NO"].asks == ((Decimal("0.65"), Decimal("100")),)
    assert all(book.recv_ts_ns == T0 for book in books.values())


async def test_invalid_probability_is_not_published(bus: EventBus, clock: SimulatedClock) -> None:
    connector = _connector(bus, clock)
    connector._client = FakeHttp({"v0/search-markets": _load("search_markets.json")})  # type: ignore[assignment]
    connector.subscribed = await connector.load_instruments()
    connector._client = FakeHttp(
        {
            "v0/market/abc123": {"id": "abc123", "probability": 1.4},
            "v0/market/def456": {"id": "def456", "probability": 0.35},
        }
    )  # type: ignore[assignment]
    sub = bus.subscribe(Topic.BOOK, "test")

    await connector._poll_once()

    assert {book.symbol for book in _drain(sub)} == {"def456:YES", "def456:NO"}


@pytest.mark.live
async def test_live_manifold_returns_a_book(bus: EventBus, clock: SimulatedClock) -> None:
    connector = _connector(bus, clock, max_symbols=3)
    connector.subscribed = await connector.load_instruments()
    sub = bus.subscribe(Topic.BOOK, "live")
    try:
        await connector._poll_once()
    finally:
        await connector.close()

    books = _drain(sub)
    assert books
    assert any(Decimal(0) <= book.asks[0][0] <= Decimal(1) for book in books)
