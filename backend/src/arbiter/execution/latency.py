"""Simulated order latency.

Each order waits ``base_ms`` plus a uniformly random jitter of up to
``jitter_ms`` and, when ``use_measured`` is set, the venue's measured feed
latency from :class:`arbiter.contracts.VenueHealth`. The random source is
seeded, so a replay with the same seed sees exactly the same latencies.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping

from arbiter.config.schema import AppConfig, LatencyModelConfig
from arbiter.contracts import VenueHealth

MAX_MEASURED_MS = 2_000.0
"""Cap on measured feed latency added to a simulated order."""


class LatencyModel:
    """Per-venue latency sampler.

    ``venues`` maps venue names to their latency settings; venues not listed
    use ``default``. ``seed`` makes the jitter reproducible (``None`` draws
    from system entropy). ``health`` supplies measured feed latency.
    """

    def __init__(
        self,
        venues: Mapping[str, LatencyModelConfig] | None = None,
        *,
        seed: int | None = None,
        health: VenueHealth | None = None,
        default: LatencyModelConfig | None = None,
    ) -> None:
        self._venues = dict(venues or {})
        self._default = default or LatencyModelConfig()
        self._health = health
        self._rng = random.Random(seed)

    @classmethod
    def from_app_config(cls, config: AppConfig, *, health: VenueHealth | None = None) -> LatencyModel:
        """Latency settings of every configured venue, seeded with ``execution.seed``."""
        venues = {name: venue.latency for name, venue in config.venues.items()}
        return cls(venues, seed=config.execution.seed, health=health)

    def config_for(self, venue: str) -> LatencyModelConfig:
        """Latency settings used for ``venue``."""
        return self._venues.get(venue, self._default)

    def measured_ms(self, venue: str) -> float:
        """Measured feed latency added for ``venue``, or 0 when disabled or unknown."""
        cfg = self.config_for(venue)
        if not cfg.use_measured or self._health is None:
            return 0.0
        measured = self._health.latency_ms(venue)
        if measured is not None and math.isfinite(measured):
            measured = min(measured, MAX_MEASURED_MS)
        if measured is None or not math.isfinite(measured) or measured < 0:
            return 0.0
        return measured

    def sample_ms(self, venue: str) -> float:
        """Draw one order latency for ``venue``, in milliseconds.

        Exactly one random number is drawn per call, so the sequence of
        latencies depends only on the seed and the order of calls.
        """
        cfg = self.config_for(venue)
        jitter = self._rng.uniform(0.0, cfg.jitter_ms)
        return cfg.base_ms + jitter + self.measured_ms(venue)

    def sample_s(self, venue: str) -> float:
        """Draw one order latency for ``venue``, in seconds."""
        return self.sample_ms(venue) / 1_000.0

    def expected_ms(self, venue: str) -> float:
        """Mean latency for ``venue``: base, half the jitter and the measured latency."""
        cfg = self.config_for(venue)
        return cfg.base_ms + cfg.jitter_ms / 2 + self.measured_ms(venue)
