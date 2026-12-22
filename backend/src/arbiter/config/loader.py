"""Load and merge configuration files."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from pydantic import ValidationError

from arbiter.config.schema import AppConfig
from arbiter.core.errors import ConfigError

DEFAULT_CONFIG_DIR = Path(__file__).resolve().parents[3] / "config"


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base``. Lists are replaced, not merged."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        with path.open(encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    return data


def load_config(
    path: Path | None = None,
    *,
    config_dir: Path = DEFAULT_CONFIG_DIR,
    overrides: dict[str, Any] | None = None,
    env_file: Path | None = None,
) -> AppConfig:
    """Load ``default.yaml``, then ``local.yaml`` or ``path``, then ``overrides``.

    Environment variables from ``.env`` are loaded so venues can read secrets
    through :func:`secret`. Secrets never live in YAML.
    """
    load_dotenv(env_file or config_dir.parent / ".env", override=False)
    data = _read_yaml(config_dir / "default.yaml") if (config_dir / "default.yaml").exists() else {}
    local = path or config_dir / "local.yaml"
    if local.exists():
        data = deep_merge(data, _read_yaml(local))
    if overrides:
        data = deep_merge(data, overrides)
    try:
        return AppConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"invalid configuration:\n{exc}") from exc


def secret(env_name: str | None) -> str | None:
    """Read a secret from the environment. Returns ``None`` when unset or blank."""
    if not env_name:
        return None
    value = os.environ.get(env_name, "").strip()
    return value or None
