"""Where every connector lives.

Connectors are imported lazily by dotted path, so a broken or missing
optional connector cannot stop the rest of the platform from starting. Every
planned venue is listed here up front so parallel work never edits this file.
"""

from __future__ import annotations

import importlib

from arbiter.core.errors import ConfigError
from arbiter.venues.base import VenueConnector

VENUE_MODULES: dict[str, str] = {
    # Crypto exchanges
    "binance": "arbiter.venues.crypto.binance:BinanceSpotConnector",
    "binance_usdm": "arbiter.venues.crypto.binance:BinanceUsdmConnector",
    "bybit": "arbiter.venues.crypto.bybit:BybitSpotConnector",
    "bybit_linear": "arbiter.venues.crypto.bybit:BybitLinearConnector",
    "okx": "arbiter.venues.crypto.okx:OkxSpotConnector",
    "okx_swap": "arbiter.venues.crypto.okx:OkxSwapConnector",
    "kraken": "arbiter.venues.crypto.kraken:KrakenConnector",
    "coinbase": "arbiter.venues.crypto.coinbase:CoinbaseConnector",
    "bitstamp": "arbiter.venues.crypto.bitstamp:BitstampConnector",
    "gemini": "arbiter.venues.crypto.gemini:GeminiConnector",
    "kucoin": "arbiter.venues.crypto.kucoin:KucoinConnector",
    "bitfinex": "arbiter.venues.crypto.bitfinex:BitfinexConnector",
    "gateio": "arbiter.venues.crypto.gateio:GateioConnector",
    "mexc": "arbiter.venues.crypto.mexc:MexcConnector",
    "cryptocom": "arbiter.venues.crypto.cryptocom:CryptocomConnector",
    "bitget": "arbiter.venues.crypto.bitget:BitgetConnector",
    "deribit": "arbiter.venues.crypto.deribit:DeribitConnector",
    "hyperliquid": "arbiter.venues.crypto.hyperliquid:HyperliquidConnector",
    # Prediction markets
    "polymarket": "arbiter.venues.prediction.polymarket:PolymarketConnector",
    "kalshi": "arbiter.venues.prediction.kalshi:KalshiConnector",
    "manifold": "arbiter.venues.prediction.manifold:ManifoldConnector",
    # Sports betting
    "theoddsapi": "arbiter.venues.sports.theoddsapi:TheOddsApiConnector",
    "betfair": "arbiter.venues.sports.betfair:BetfairConnector",
    # Stocks
    "alpaca": "arbiter.venues.stocks.alpaca:AlpacaConnector",
    "finnhub": "arbiter.venues.stocks.finnhub:FinnhubConnector",
    # FX and reference data
    "oanda": "arbiter.venues.fx.oanda:OandaConnector",
    "frankfurter": "arbiter.venues.fx.frankfurter:FrankfurterConnector",
    # Synthetic venues for demos and tests
    "sim_alpha": "arbiter.venues.simulated:SimAlphaConnector",
    "sim_beta": "arbiter.venues.simulated:SimBetaConnector",
}


def load_connector_class(venue: str) -> type[VenueConnector]:
    try:
        target = VENUE_MODULES[venue]
    except KeyError as exc:
        raise ConfigError(f"unknown venue '{venue}'. Known venues: {', '.join(sorted(VENUE_MODULES))}") from exc
    module_name, _, class_name = target.partition(":")
    module = importlib.import_module(module_name)
    cls = getattr(module, class_name)
    if not (isinstance(cls, type) and issubclass(cls, VenueConnector)):
        raise ConfigError(f"{target} is not a VenueConnector")
    return cls


def available_venues() -> dict[str, bool]:
    """Every registered venue and whether its module imports cleanly."""
    result: dict[str, bool] = {}
    for venue in VENUE_MODULES:
        try:
            load_connector_class(venue)
            result[venue] = True
        except Exception:
            result[venue] = False
    return result
