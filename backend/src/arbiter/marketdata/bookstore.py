"""Latest-book store: the ``BookView`` every strategy reads from."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from arbiter.bus.bus import EventBus, Subscription, consume
from arbiter.config.schema import AppConfig
from arbiter.core.clock import NS_PER_MS
from arbiter.core.enums import VenueState
from arbiter.core.events import Topic
from arbiter.core.models import BookUpdate, VenueStatusUpdate

DEFAULT_FRESHNESS_MS = 3_000
DROP_STATES: frozenset[VenueState] = frozenset({VenueState.DISCONNECTED, VenueState.FAILED, VenueState.STALE})
"""Venue states in which the venue's cached books can no longer be trusted."""


class BookStore:
    """Keeps the newest validated book per instrument.

    Freshness is judged against each venue's ``freshness_ms``. When a venue
    reports ``disconnected``, ``failed`` or ``stale`` all of its books are
    dropped, so nothing can be traded on data from before the outage.
    """

    def __init__(
        self,
        bus: EventBus | None = None,
        freshness_ms: Mapping[str, int] | None = None,
        default_freshness_ms: int = DEFAULT_FRESHNESS_MS,
    ) -> None:
        self._bus = bus
        self._freshness_ms: dict[str, int] = dict(freshness_ms or {})
        self._default_freshness_ms = default_freshness_ms
        self._books: dict[str, dict[str, BookUpdate]] = {}
        self._subs: list[Subscription] = []
        self._tasks: list[asyncio.Task[None]] = []

    @classmethod
    def from_config(cls, config: AppConfig, bus: EventBus | None = None) -> BookStore:
        """Build a store using every configured venue's ``freshness_ms``."""
        return cls(bus, {name: cfg.freshness_ms for name, cfg in config.venues.items()})

    # -- wiring ----------------------------------------------------------
    def start(self) -> None:
        """Subscribe to book and venue-status topics and consume them in background tasks."""
        if self._bus is None:
            raise RuntimeError("BookStore has no bus")
        if self._tasks:
            return
        book_sub = self._bus.subscribe(Topic.BOOK, "bookstore.book", conflate=lambda b: b.key)
        status_sub = self._bus.subscribe(Topic.VENUE_STATUS, "bookstore.status")
        self._subs = [book_sub, status_sub]
        self._tasks = [
            asyncio.create_task(consume(book_sub, self.on_book), name="bookstore.book"),
            asyncio.create_task(consume(status_sub, self.on_venue_status), name="bookstore.status"),
        ]

    async def stop(self) -> None:
        """Cancel the background tasks and unsubscribe."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._bus is not None:
            for sub in self._subs:
                self._bus.unsubscribe(sub)
        self._tasks, self._subs = [], []

    # -- event handlers ----------------------------------------------------
    def on_book(self, book: BookUpdate) -> None:
        """Store ``book`` unless a newer one is already held."""
        venue_books = self._books.setdefault(book.venue, {})
        current = venue_books.get(book.symbol)
        if current is not None and current.recv_ts_ns > book.recv_ts_ns:
            return
        venue_books[book.symbol] = book

    def on_venue_status(self, update: VenueStatusUpdate) -> None:
        """Drop the venue's books when it can no longer be trusted."""
        if update.state in DROP_STATES:
            self._books.pop(update.venue, None)

    # -- BookView ----------------------------------------------------------
    def get(self, venue: str, symbol: str) -> BookUpdate | None:
        """Latest book for the instrument, regardless of age."""
        return self._books.get(venue, {}).get(symbol)

    def freshness_ms(self, venue: str) -> int:
        """Freshness threshold in milliseconds for ``venue``."""
        return self._freshness_ms.get(venue, self._default_freshness_ms)

    def age_ms(self, venue: str, symbol: str, now_ns: int) -> float | None:
        """Milliseconds since the book was received, or None if unknown."""
        book = self.get(venue, symbol)
        if book is None:
            return None
        return max(0, now_ns - book.recv_ts_ns) / NS_PER_MS

    def is_fresh(self, venue: str, symbol: str, now_ns: int) -> bool:
        """True when the book exists and is no older than the venue's freshness threshold."""
        age = self.age_ms(venue, symbol, now_ns)
        return age is not None and age <= self.freshness_ms(venue)

    # -- extras --------------------------------------------------------------
    def venue_books(self, venue: str) -> list[BookUpdate]:
        """Every held book of a venue."""
        return list(self._books.get(venue, {}).values())

    def fresh_count(self, venue: str, now_ns: int) -> int:
        """Number of the venue's books that are fresh at ``now_ns``."""
        return sum(1 for symbol in self._books.get(venue, {}) if self.is_fresh(venue, symbol, now_ns))
