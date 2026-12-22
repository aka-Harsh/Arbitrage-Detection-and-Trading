from pathlib import Path

import pytest

from arbiter.config.loader import deep_merge, load_config
from arbiter.core.errors import ConfigError


def test_default_config_loads() -> None:
    config = load_config()
    assert config.report_ccy == "USD"
    assert "binance" in config.enabled_venues()
    assert not config.venue("theoddsapi").enabled
    assert config.strategy("cross_venue").enabled


def test_local_override_and_validation(tmp_path: Path) -> None:
    override = tmp_path / "local.yaml"
    override.write_text("venues:\n  binance:\n    enabled: false\n", encoding="utf-8")
    assert "binance" not in load_config(override).enabled_venues()
    override.write_text("risk:\n  max_open_positions: not-a-number\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid configuration"):
        load_config(override)


def test_deep_merge() -> None:
    merged = deep_merge({"a": {"b": 1, "c": 2}, "l": [1]}, {"a": {"b": 3}, "l": [2]})
    assert merged == {"a": {"b": 3, "c": 2}, "l": [2]}
