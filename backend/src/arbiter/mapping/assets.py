"""Canonical asset codes.

Venues name the same asset differently (Kraken's ``XBT`` and ``XXBT``,
Bitfinex's ``UST`` for Tether). Connectors call :func:`canonical_asset` on every
base and quote so instruments match across venues. Stablecoins stay distinct
from fiat: ``USDT`` is never treated as ``USD``.
"""

from __future__ import annotations

ALIASES: dict[str, str] = {
    "XBT": "BTC",
    "XXBT": "BTC",
    "XETH": "ETH",
    "XXRP": "XRP",
    "XXLM": "XLM",
    "XLTC": "LTC",
    "XXDG": "DOGE",
    "XDG": "DOGE",
    "XZEC": "ZEC",
    "XXMR": "XMR",
    "XETC": "ETC",
    "ZUSD": "USD",
    "ZEUR": "EUR",
    "ZGBP": "GBP",
    "ZJPY": "JPY",
    "ZCAD": "CAD",
    "UST": "USDT",
    "USDT0": "USDT",
    "BCC": "BCH",
    "IOT": "IOTA",
    "DSH": "DASH",
    "QTM": "QTUM",
    "MNA": "MANA",
}

FIAT: frozenset[str] = frozenset({"USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "INR", "SGD", "HKD", "TRY", "BRL"})

STABLECOINS: dict[str, str] = {
    "USDT": "USD",
    "USDC": "USD",
    "FDUSD": "USD",
    "TUSD": "USD",
    "DAI": "USD",
    "USDE": "USD",
    "PYUSD": "USD",
    "USDS": "USD",
    "RLUSD": "USD",
    "EURC": "EUR",
    "EURT": "EUR",
}
"""Stablecoin to the fiat currency it is pegged to. Pegs are monitored, never assumed."""


def canonical_asset(code: str) -> str:
    """Upper-case and resolve known aliases."""
    upper = code.strip().upper()
    return ALIASES.get(upper, upper)


def is_fiat(code: str) -> bool:
    return canonical_asset(code) in FIAT


def peg_of(code: str) -> str | None:
    """The fiat a stablecoin targets, or None if it is not a known stablecoin."""
    return STABLECOINS.get(canonical_asset(code))
