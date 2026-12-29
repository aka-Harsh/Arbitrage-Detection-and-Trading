"""JSON conversion for the dashboard API.

Models are converted with ``to_builtins`` (decimals become strings, enums
become their values). Every ``*_ns`` key holding an integer is renamed to
``*_ms`` and divided down to milliseconds, as ``docs/api.md`` requires.
"""

from __future__ import annotations

from typing import Any

import msgspec

from arbiter.core.events import to_builtins

NS_PER_MS = 1_000_000


def ns_to_ms(ns: int | None) -> int | None:
    """Integer milliseconds for a nanosecond timestamp, passing None through."""
    return None if ns is None else ns // NS_PER_MS


def _convert(value: Any) -> Any:
    if isinstance(value, msgspec.Struct):
        # Walk fields ourselves so the encoder's ``type`` tag is not emitted.
        return _convert({f.name: getattr(value, f.name) for f in msgspec.structs.fields(value)})
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = raw_key if isinstance(raw_key, str) else str(to_builtins(raw_key))
            if key.endswith("_ns") and (item is None or (isinstance(item, int) and not isinstance(item, bool))):
                out[key[:-3] + "_ms"] = ns_to_ms(item)
            else:
                out[key] = _convert(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_convert(item) for item in value]
    return to_builtins(value)


def serialize(obj: Any) -> Any:
    """Convert models or plain structures to JSON-ready data with ``_ms`` timestamps."""
    return _convert(obj)
