"""Bus topics and the event codec used by the recorder and replay engine."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

import msgspec

from arbiter.core.models import (
    Alert,
    BookUpdate,
    Event,
    ExecutionReport,
    Fill,
    FundingUpdate,
    InstrumentUpdate,
    Opportunity,
    TradeTick,
    VenueStatusUpdate,
)


class Topic(StrEnum):
    INSTRUMENTS = "instruments"
    BOOK = "book"
    TRADE = "trade"
    FUNDING = "funding"
    VENUE_STATUS = "venue_status"
    OPPORTUNITY = "opportunity"
    FILL = "fill"
    EXECUTION = "execution"
    ALERT = "alert"


TOPIC_OF: dict[type[Any], Topic] = {
    InstrumentUpdate: Topic.INSTRUMENTS,
    BookUpdate: Topic.BOOK,
    TradeTick: Topic.TRADE,
    FundingUpdate: Topic.FUNDING,
    VenueStatusUpdate: Topic.VENUE_STATUS,
    Opportunity: Topic.OPPORTUNITY,
    Fill: Topic.FILL,
    ExecutionReport: Topic.EXECUTION,
    Alert: Topic.ALERT,
}

MARKET_DATA_TOPICS: frozenset[Topic] = frozenset(
    {Topic.INSTRUMENTS, Topic.BOOK, Topic.TRADE, Topic.FUNDING, Topic.VENUE_STATUS}
)
"""Topics that come from venues. Replay re-publishes only these."""


def topic_for(event: Event) -> Topic:
    return TOPIC_OF[type(event)]


def event_ts_ns(event: Event) -> int:
    """The timestamp that orders an event in a recording."""
    match event:
        case BookUpdate() | TradeTick() | FundingUpdate():
            return event.recv_ts_ns
        case InstrumentUpdate() | VenueStatusUpdate() | Alert():
            return event.ts_ns
        case Opportunity():
            return event.updated_ns or event.detected_ns
        case Fill():
            return event.ts_ns
        case ExecutionReport():
            return event.finished_ns
    raise TypeError(f"unknown event type: {type(event).__name__}")


_encoder = msgspec.json.Encoder(decimal_format="string")
_decoder: msgspec.json.Decoder[Event] = msgspec.json.Decoder(Event)


def encode_event(event: Event) -> bytes:
    """Encode an event as one line of JSON, including its ``type`` tag."""
    return _encoder.encode(event)


def decode_event(data: bytes | str) -> Event:
    return _decoder.decode(data)


def to_builtins(obj: Any) -> Any:
    """Convert models to plain JSON-ready Python objects for the API."""
    return msgspec.to_builtins(obj)
