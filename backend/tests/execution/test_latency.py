from __future__ import annotations

from arbiter.config.schema import AppConfig, ExecutionConfig, LatencyModelConfig, VenueConfig
from arbiter.execution.latency import LatencyModel
from tests.execution.fakes import FakeHealth


def test_sample_stays_within_base_plus_jitter() -> None:
    model = LatencyModel({"alpha": LatencyModelConfig(base_ms=100, jitter_ms=20, use_measured=False)}, seed=1)
    samples = [model.sample_ms("alpha") for _ in range(500)]
    assert all(100 <= s <= 120 for s in samples)
    assert len(set(samples)) > 1
    assert model.expected_ms("alpha") == 110


def test_same_seed_gives_same_sequence() -> None:
    cfg = {"alpha": LatencyModelConfig(base_ms=50, jitter_ms=40, use_measured=False)}
    a = LatencyModel(cfg, seed=42)
    b = LatencyModel(cfg, seed=42)
    c = LatencyModel(cfg, seed=43)
    seq_a = [a.sample_ms("alpha") for _ in range(20)]
    assert seq_a == [b.sample_ms("alpha") for _ in range(20)]
    assert seq_a != [c.sample_ms("alpha") for _ in range(20)]


def test_measured_latency_is_added_only_when_enabled() -> None:
    health = FakeHealth(latency={"alpha": 30.0, "beta": 30.0, "gamma": float("nan")})
    model = LatencyModel(
        {
            "alpha": LatencyModelConfig(base_ms=100, jitter_ms=0, use_measured=True),
            "beta": LatencyModelConfig(base_ms=100, jitter_ms=0, use_measured=False),
            "gamma": LatencyModelConfig(base_ms=100, jitter_ms=0, use_measured=True),
        },
        seed=0,
        health=health,
    )
    assert model.sample_ms("alpha") == 130
    assert model.sample_ms("beta") == 100
    assert model.sample_ms("gamma") == 100  # unusable measurement is ignored
    assert model.sample_s("alpha") == 0.13


def test_unknown_venue_uses_default_and_from_app_config() -> None:
    config = AppConfig(
        venues={"alpha": VenueConfig(latency=LatencyModelConfig(base_ms=5, jitter_ms=0, use_measured=False))},
        execution=ExecutionConfig(seed=9),
    )
    model = LatencyModel.from_app_config(config)
    assert model.sample_ms("alpha") == 5
    assert model.config_for("unknown") == LatencyModelConfig()
    assert model.measured_ms("unknown") == 0.0
