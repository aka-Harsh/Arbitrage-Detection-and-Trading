"""Fee model built from each venue's ``FeeConfig``."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import structlog

from arbiter.config.schema import AppConfig, FeeConfig
from arbiter.core.enums import InstrumentKind, LiquidityRole
from arbiter.core.models import Instrument
from arbiter.core.numeric import ONE, ZERO, ceil_to_step
from arbiter.mapping.assets import canonical_asset

log = structlog.get_logger(__name__)

KALSHI_FORMULA = "kalshi"
CENT = Decimal("0.01")
UNKNOWN_VENUE_FEE = FeeConfig(maker=Decimal("0.005"), taker=Decimal("0.005"))
"""Deliberately pessimistic fee used for a venue with no configuration."""


class ConfiguredFeeModel:
    """Fees from configuration.

    Standard venues charge ``rate`` times the notional. Venues whose
    ``options.fee_formula`` is ``"kalshi"`` charge
    ``ceil_to_cent(coefficient * contracts * price * (1 - price))``, where the
    coefficient is the configured maker or taker value (0.07 for Kalshi
    takers). Outcome venues may also charge ``settlement`` on winnings
    (Betfair commission). A venue missing from the configuration is charged a
    pessimistic default and a warning is logged once, so unknown costs can
    never make an opportunity look better than it is.
    """

    def __init__(
        self,
        fees: Mapping[str, FeeConfig],
        options: Mapping[str, Mapping[str, Any]] | None = None,
        unknown_venue_fee: FeeConfig = UNKNOWN_VENUE_FEE,
    ) -> None:
        self._fees = dict(fees)
        self._options = {venue: dict(opts) for venue, opts in (options or {}).items()}
        self._unknown = unknown_venue_fee
        self._warned: set[str] = set()

    @classmethod
    def from_config(cls, config: AppConfig) -> ConfiguredFeeModel:
        """Build the model from every venue in the application config."""
        return cls(
            {name: cfg.fees for name, cfg in config.venues.items()},
            {name: cfg.options for name, cfg in config.venues.items()},
        )

    def _config(self, venue: str) -> FeeConfig:
        cfg = self._fees.get(venue)
        if cfg is None:
            if venue not in self._warned:
                self._warned.add(venue)
                log.warning("fee_config_missing", venue=venue)
            return self._unknown
        return cfg

    def _is_kalshi(self, venue: str) -> bool:
        return self._options.get(venue, {}).get("fee_formula") == KALSHI_FORMULA

    @staticmethod
    def _coefficient(cfg: FeeConfig, role: LiquidityRole) -> Decimal:
        return cfg.maker if role is LiquidityRole.MAKER else cfg.taker

    # -- FeeModel ----------------------------------------------------------
    def rate(self, instrument: Instrument, role: LiquidityRole = LiquidityRole.TAKER) -> Decimal:
        """Fee as a fraction of notional.

        For Kalshi's price-dependent formula the fee fraction is
        ``coefficient * (1 - price)``, which is largest as the price approaches
        zero, so the coefficient itself is returned as a safe upper bound.
        Use :meth:`trade_fee` for the exact amount.
        """
        return self._coefficient(self._config(instrument.venue), role)

    def trade_fee(
        self,
        instrument: Instrument,
        qty: Decimal,
        price: Decimal,
        role: LiquidityRole = LiquidityRole.TAKER,
    ) -> Decimal:
        """Fee for a trade, in the instrument's quote currency."""
        if qty < ZERO or price < ZERO:
            raise ValueError(f"qty and price must not be negative (qty={qty}, price={price})")
        coefficient = self._coefficient(self._config(instrument.venue), role)
        if self._is_kalshi(instrument.venue):
            if coefficient == ZERO:
                return ZERO
            if price > ONE:
                raise ValueError(f"Kalshi contract price must be within [0, 1], got {price}")
            return ceil_to_step(coefficient * qty * price * (ONE - price), CENT)
        notional = qty * instrument.contract_size if instrument.is_inverse else qty * instrument.contract_size * price
        return notional * coefficient

    def settlement_fee(self, instrument: Instrument, payout: Decimal, cost: Decimal) -> Decimal:
        """Fee on net winnings (``payout - cost``) when an outcome contract settles; never negative."""
        if instrument.kind is not InstrumentKind.OUTCOME:
            return ZERO
        winnings = payout - cost
        if winnings <= ZERO:
            return ZERO
        return winnings * self._config(instrument.venue).settlement

    def withdrawal_fee(self, venue: str, asset: str) -> Decimal | None:
        """Flat withdrawal fee in ``asset``, or None when not configured."""
        cfg = self._fees.get(venue)
        if cfg is None:
            return None
        asset_code = canonical_asset(asset)
        for code, fee in cfg.withdrawal.items():
            if canonical_asset(code) == asset_code:
                return fee
        return None
