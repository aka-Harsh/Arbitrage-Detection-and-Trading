"""Typed configuration.

Configuration comes from ``config/default.yaml``, an optional
``config/local.yaml`` override, and environment variables for secrets. It is
validated once at start-up so a bad value stops the app with a clear error
instead of failing later in the middle of a trade.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LatencyModelConfig(_Model):
    """Simulated order latency for a venue: ``base_ms`` plus up to ``jitter_ms``."""

    base_ms: float = Field(default=150.0, ge=0)
    jitter_ms: float = Field(default=50.0, ge=0)
    use_measured: bool = True
    """Add the venue's measured feed latency on top of the base model."""


class FeeConfig(_Model):
    """Trading fees as fractions, so 0.001 means 0.1%."""

    maker: Decimal = Decimal("0.001")
    taker: Decimal = Decimal("0.001")
    settlement: Decimal = Decimal("0")
    """Fee on winnings for outcome contracts, such as betting exchange commission."""
    withdrawal: dict[str, Decimal] = Field(default_factory=dict)
    """Flat withdrawal fee per asset, in that asset."""


class VenueConfig(_Model):
    enabled: bool = True
    symbols: list[str] = Field(default_factory=list)
    """Explicit venue symbols to subscribe to. Empty means automatic selection."""
    quotes: list[str] = Field(default_factory=lambda: ["USDT", "USD", "USDC"])
    """For automatic selection: only instruments quoted in these assets."""
    kinds: list[str] = Field(default_factory=lambda: ["spot"])
    max_symbols: int = Field(default=30, ge=1)
    depth: int = Field(default=20, ge=1, le=500)
    freshness_ms: int = Field(default=3_000, ge=100)
    poll_interval_s: float | None = Field(default=None, gt=0)
    latency: LatencyModelConfig = Field(default_factory=LatencyModelConfig)
    fees: FeeConfig = Field(default_factory=FeeConfig)
    api_key_env: str | None = None
    api_secret_env: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)


class StrategyConfig(_Model):
    enabled: bool = True
    min_net_profit: Decimal = Decimal("0.50")
    """Minimum net profit per opportunity, in the report currency."""
    min_net_bps: Decimal = Decimal("5")
    max_notional: Decimal = Decimal("1000")
    cooldown_s: float = 5.0
    max_anomaly_bps: Decimal = Decimal("500")
    """Net edges above this are treated as probable data errors."""
    params: dict[str, Any] = Field(default_factory=dict)


class RiskConfig(_Model):
    max_notional_per_trade: Decimal = Decimal("1000")
    max_exposure_per_venue: Decimal = Decimal("5000")
    max_exposure_per_asset: Decimal = Decimal("10000")
    max_open_positions: int = 20
    max_concurrent_executions: int = 4
    daily_loss_limit: Decimal = Decimal("250")
    max_drawdown: Decimal = Decimal("1000")
    circuit_breaker_failures: int = 3
    circuit_breaker_window_s: float = 300.0
    circuit_breaker_cooldown_s: float = 600.0
    max_data_age_ms: int = 2_000
    depeg_threshold_bps: Decimal = Decimal("50")
    min_confidence: float = 0.5


class ExecutionConfig(_Model):
    mode: Literal["paper"] = "paper"
    leg_risk_policy: Literal["unwind", "hedge", "hold"] = "unwind"
    slippage_tolerance_bps: Decimal = Decimal("10")
    random_reject_probability: float = Field(default=0.01, ge=0, le=1)
    seed: int | None = 42
    starting_balances: dict[str, dict[str, Decimal]] = Field(default_factory=dict)
    """Virtual balances per venue then per asset."""
    default_balances: dict[str, Decimal] = Field(default_factory=dict)
    """Balances given to every enabled venue that has no explicit entry."""


class StorageConfig(_Model):
    data_dir: Path = Path("data")
    database_url: str = "sqlite+aiosqlite:///data/arbiter.db"
    record_raw: bool = False
    record_events: bool = True
    retention_days: int = 14
    rotate_mb: int = 128


class ApiConfig(_Model):
    host: str = "127.0.0.1"
    port: int = 8000
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])


class AlertConfig(_Model):
    min_severity: Literal["info", "warning", "critical"] = "warning"
    throttle_s: float = 60.0
    telegram_token_env: str | None = None
    telegram_chat_id_env: str | None = None
    discord_webhook_env: str | None = None


class AppConfig(_Model):
    report_ccy: str = "USD"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = False
    venues: dict[str, VenueConfig] = Field(default_factory=dict)
    strategies: dict[str, StrategyConfig] = Field(default_factory=dict)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    alerts: AlertConfig = Field(default_factory=AlertConfig)

    @field_validator("report_ccy")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.upper()

    def enabled_venues(self) -> dict[str, VenueConfig]:
        return {name: cfg for name, cfg in self.venues.items() if cfg.enabled}

    def venue(self, name: str) -> VenueConfig:
        return self.venues.get(name, VenueConfig(enabled=False))

    def strategy(self, name: str) -> StrategyConfig:
        return self.strategies.get(name, StrategyConfig(enabled=False))
