from __future__ import annotations

import asyncio

from arbiter.bus.bus import EventBus
from arbiter.contracts import InstrumentDirectory
from arbiter.core.enums import AssetClass, InstrumentKind
from arbiter.core.events import Topic
from arbiter.core.models import Instrument, InstrumentUpdate
from arbiter.marketdata.instruments import InstrumentStore
from tests.conftest import T0, make_instrument


def _update(venue: str, *instruments: Instrument) -> InstrumentUpdate:
    return InstrumentUpdate(venue=venue, instruments=tuple(instruments), ts_ns=T0)


def _outcome(venue: str, symbol: str, event: str | None) -> Instrument:
    return make_instrument(
        venue=venue,
        symbol=symbol,
        base="OUTCOME",
        quote="USD",
        kind=InstrumentKind.OUTCOME,
        asset_class=AssetClass.PREDICTION,
        event_key=event,
        outcome_key="YES",
    )


def test_implements_protocol() -> None:
    assert isinstance(InstrumentStore(), InstrumentDirectory)


def test_lookup_and_replacement() -> None:
    store = InstrumentStore()
    store.on_update(_update("alpha", make_instrument(symbol="BTCUSDT"), make_instrument(symbol="ETHUSDT", base="ETH")))
    store.on_update(_update("beta", make_instrument(venue="beta", symbol="XBTUSD", quote="USD")))
    assert store.get("alpha", "BTCUSDT") is not None
    assert len(store.venue_instruments("alpha")) == 2
    assert len(store.by_base("BTC")) == 2
    assert len(store.by_base("xbt")) == 2  # canonicalised
    store.on_update(_update("alpha", make_instrument(symbol="ETHUSDT", base="ETH")))
    assert store.get("alpha", "BTCUSDT") is None
    assert [i.key for i in store.by_base("BTC")] == ["beta:XBTUSD"]
    assert len(list(store.all())) == 2
    assert store.count("alpha") == 1


def test_by_base_kind_filter() -> None:
    store = InstrumentStore()
    store.on_update(
        _update(
            "alpha",
            make_instrument(symbol="BTCUSDT"),
            make_instrument(symbol="BTC-PERP", kind=InstrumentKind.PERPETUAL),
        )
    )
    assert [i.symbol for i in store.by_base("BTC", InstrumentKind.PERPETUAL)] == ["BTC-PERP"]


def test_by_event_groups_outcomes_across_venues() -> None:
    store = InstrumentStore()
    store.on_update(_update("pm", _outcome("pm", "a-yes", "EV1"), _outcome("pm", "b-yes", "EV2")))
    store.on_update(_update("kx", _outcome("kx", "k-yes", "EV1"), _outcome("kx", "none", None)))
    assert sorted(i.key for i in store.by_event("EV1")) == ["kx:k-yes", "pm:a-yes"]
    assert store.by_event("missing") == []
    store.on_update(_update("pm"))
    assert [i.key for i in store.by_event("EV1")] == ["kx:k-yes"]


async def test_bus_wiring() -> None:
    bus = EventBus()
    store = InstrumentStore(bus)
    store.start()
    bus.publish(Topic.INSTRUMENTS, _update("alpha", make_instrument()))
    await asyncio.sleep(0.01)
    assert store.get("alpha", "BTCUSDT") is not None
    await store.stop()
