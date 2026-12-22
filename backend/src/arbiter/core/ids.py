"""Identifier generation.

IDs are sortable by creation time and can be made deterministic for replay by
seeding the generator.
"""

from __future__ import annotations

import random
import threading

_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


class IdGenerator:
    """Creates ids like ``opp_01j9x3k2m5_7f3a``.

    The middle part is the creation time in base 36 so ids sort by time. The
    suffix is random, or deterministic when a seed is given.
    """

    def __init__(self, seed: int | None = None) -> None:
        self._rng = random.Random(seed)
        self._lock = threading.Lock()

    def new(self, prefix: str, ts_ns: int) -> str:
        with self._lock:
            suffix = "".join(self._rng.choice(_ALPHABET) for _ in range(6))
        return f"{prefix}_{_base36(ts_ns // 1_000_000)}_{suffix}"


def _base36(value: int) -> str:
    if value <= 0:
        return "0"
    out: list[str] = []
    while value:
        value, rem = divmod(value, 36)
        out.append(_ALPHABET[rem])
    return "".join(reversed(out))
