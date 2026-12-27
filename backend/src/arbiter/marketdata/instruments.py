"""Instrument directory built from ``InstrumentUpdate`` events."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

from arbiter.bus.bus import EventBus, Subscription, consume
from arbiter.core.enums import InstrumentKind
from arbiter.core.events import Topic
from arbiter.core.models import Instrument, InstrumentUpdate
from arbiter.mapping.assets import canonical_asset


class InstrumentStore:
    """Every known instrument, indexed by venue, base asset and event.

    A new ``InstrumentUpdate`` replaces that venue's whole previous list, so
    delisted instruments disappear. Inactive instruments are kept and
    returned; callers that trade must check ``Instrument.active``.
    """

    def __init__(self, bus: EventBus | None = None) -> None:
        self._bus = bus
        self._by_venue: dict[str, dict[str, Instrument]] = {}
        self._by_base: dict[str, list[Instrument]] = {}
        self._by_event: dict[str, list[Instrument]] = {}
        self._sub: Subscription | None = None
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Subscribe to instrument updates and consume them in a background task."""
        if self._bus is None:
            raise RuntimeError("InstrumentStore has no bus")
        if self._task is not None:
            return
        self._sub = self._bus.subscribe(Topic.INSTRUMENTS, "instrument_store")
        self._task = asyncio.create_task(consume(self._sub, self.on_update), name="instrument_store")

    async def stop(self) -> None:
        """Cancel the background task and unsubscribe."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._bus is not None and self._sub is not None:
            self._bus.unsubscribe(self._sub)
        self._task, self._sub = None, None

    def on_update(self, update: InstrumentUpdate) -> None:
        """Replace the venue's instrument list and rebuild the indexes."""
        self._by_venue[update.venue] = {i.symbol: i for i in update.instruments if i.venue == update.venue}
        self._reindex()

    def _reindex(self) -> None:
        by_base: dict[str, list[Instrument]] = {}
        by_event: dict[str, list[Instrument]] = {}
        for instruments in self._by_venue.values():
            for inst in instruments.values():
                by_base.setdefault(inst.base, []).append(inst)
                if inst.event_key is not None and inst.kind is InstrumentKind.OUTCOME:
                    by_event.setdefault(inst.event_key, []).append(inst)
        self._by_base, self._by_event = by_base, by_event

    # -- InstrumentDirectory -------------------------------------------------
    def get(self, venue: str, symbol: str) -> Instrument | None:
        """The instrument with this venue symbol, if known."""
        return self._by_venue.get(venue, {}).get(symbol)

    def venue_instruments(self, venue: str) -> list[Instrument]:
        """Every instrument of a venue."""
        return list(self._by_venue.get(venue, {}).values())

    def by_base(self, base: str, kind: InstrumentKind | None = None) -> list[Instrument]:
        """Every instrument across venues with this canonical base asset."""
        found = self._by_base.get(canonical_asset(base), [])
        return [i for i in found if kind is None or i.kind is kind]

    def by_event(self, event_key: str) -> list[Instrument]:
        """Every outcome instrument across venues with this event key."""
        return list(self._by_event.get(event_key, []))

    def all(self) -> Iterator[Instrument]:
        """Iterate over every instrument of every venue."""
        for instruments in self._by_venue.values():
            yield from instruments.values()

    def venues(self) -> list[str]:
        """Venues that have published an instrument list."""
        return list(self._by_venue)

    def count(self, venue: str) -> int:
        """Number of instruments listed by a venue."""
        return len(self._by_venue.get(venue, {}))
