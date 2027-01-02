"""Kraken spot connector (WebSocket v2 ``book`` channel with CRC32 checksum).

Instruments come from REST ``AssetPairs``. The v2 API names pairs by
``wsname`` with canonical asset codes (``BTC/USD``, ``DOGE/USD``), which is
what we use as the symbol. Every book message carries a CRC32 checksum over
the top ten levels of each side, which we verify after every update; a
mismatch clears the book and resubscribes that symbol.

Docs: https://docs.kraken.com/api/docs/websocket-v2/book
"""

from __future__ import annotations

import asyncio
import json
import zlib
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.models import Instrument
from arbiter.core.numeric import ONE
from arbiter.mapping.assets import canonical_asset
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext, VenueConnector
from arbiter.venues.ws import ResilientWebSocket, WsSettings

REST_URL = "https://api.kraken.com"
WS_URL = "wss://ws.kraken.com/v2"
SUPPORTED_DEPTHS = (10, 25, 100, 500, 1000)
SYMBOLS_PER_SOCKET = 50
CHECKSUM_LEVELS = 10
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def iso_to_ns(text: str) -> int | None:
    """Parse an ISO-8601 UTC timestamp into Unix nanoseconds (microsecond precision)."""
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    delta = dt - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def _digits(value: Decimal, precision: int) -> str:
    """Kraken checksum formatting: fixed precision, no decimal point, no leading zeros."""
    text = format(value.quantize(ONE.scaleb(-precision)), "f").replace(".", "")
    return text.lstrip("0") or "0"


def book_checksum(book: L2Book, price_precision: int, qty_precision: int) -> int:
    """CRC32 over the best 10 asks (ascending) then the best 10 bids (descending)."""
    parts: list[str] = []
    for price, qty in book.top_asks(CHECKSUM_LEVELS):
        parts.append(_digits(price, price_precision) + _digits(qty, qty_precision))
    for price, qty in book.top_bids(CHECKSUM_LEVELS):
        parts.append(_digits(price, price_precision) + _digits(qty, qty_precision))
    return zlib.crc32("".join(parts).encode()) & 0xFFFFFFFF


def _decimal_places(step: Decimal) -> int:
    exponent = step.normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def _v2_symbol(wsname: str) -> tuple[str, str] | None:
    """Split a REST ``wsname`` such as ``XBT/USD`` into canonical (base, quote)."""
    if "/" not in wsname or "." in wsname:
        return None
    raw_base, raw_quote = wsname.split("/", 1)
    return canonical_asset(raw_base), canonical_asset(raw_quote)


class KrakenConnector(VenueConnector):
    """Kraken spot order books with checksum validation."""

    venue_id = "kraken"
    asset_class = AssetClass.CRYPTO
    display_name = "Kraken"
    docs_url = "https://docs.kraken.com/api/"

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self._volumes: dict[str, float] = {}
        self._precision: dict[str, tuple[int, int]] = {}
        self.checksum_failures = 0

    async def load_instruments(self) -> list[Instrument]:
        """Fetch ``AssetPairs`` (rules) and ``Ticker`` (24h volume for ranking)."""
        client = self.http(REST_URL, rate=1, capacity=3)
        payload = await client.get_json("/0/public/AssetPairs")
        instruments, precision = parse_asset_pairs(payload, self.venue_id)
        self._precision = precision
        try:
            self._volumes = parse_ticker_volumes(await client.get_json("/0/public/Ticker"), payload)
        except Exception as exc:  # ranking is optional; never block startup on it
            self.log.warning("ticker_unavailable", error=str(exc))
        return instruments

    def rank_key(self, instrument: Instrument) -> float:
        """24h quote volume (in the quote currency) when known."""
        return self._volumes.get(instrument.symbol, 0.0)

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run one socket per 50 symbols, forever."""
        depth = next((d for d in SUPPORTED_DEPTHS if d >= self.config.depth), SUPPORTED_DEPTHS[-1])
        chunks = [instruments[i : i + SYMBOLS_PER_SOCKET] for i in range(0, len(instruments), SYMBOLS_PER_SOCKET)]
        feeds = [KrakenFeed(self, chunk, depth) for chunk in chunks]
        await asyncio.gather(*(feed.run() for feed in feeds))


class KrakenFeed:
    """One WebSocket carrying a slice of Kraken's symbols."""

    def __init__(self, connector: KrakenConnector, instruments: list[Instrument], depth: int) -> None:
        self.c = connector
        self.depth = depth
        self.books: dict[str, L2Book] = {}
        self.synced: set[str] = set()
        self.precision: dict[str, tuple[int, int]] = {}
        for inst in instruments:
            self.books[inst.symbol] = L2Book(connector.venue_id, inst.symbol)
            self.precision[inst.symbol] = connector._precision.get(inst.symbol) or (
                _decimal_places(inst.tick_size),
                _decimal_places(inst.lot_size),
            )
        first = next(iter(self.books), "none")
        self.ws = ResilientWebSocket(
            f"kraken-{first}",
            WS_URL,
            on_open=self.on_open,
            on_message=self.on_message,
            settings=WsSettings(stall_timeout_s=30.0),
            now_ns=connector.now_ns,
        )

    async def run(self) -> None:
        """Connect and keep the feed alive until cancelled."""
        await self.ws.run()

    async def _subscribe(self, symbols: list[str]) -> None:
        await self.ws.send(
            {"method": "subscribe", "params": {"channel": "book", "symbol": symbols, "depth": self.depth}}
        )

    async def on_open(self, _ws: ResilientWebSocket) -> None:
        """Reset every book and subscribe from scratch."""
        for book in self.books.values():
            book.clear()
        self.synced.clear()
        self.c.set_state(VenueState.SYNCING, "websocket connected")
        await self._subscribe(list(self.books))

    async def resync(self, symbol: str, reason: str) -> None:
        """Stop publishing ``symbol``, drop its book and resubscribe for a fresh snapshot."""
        self.books[symbol].clear()
        self.synced.discard(symbol)
        self.c.set_state(VenueState.DEGRADED, f"{symbol}: {reason}")
        await self.ws.send({"method": "unsubscribe", "params": {"channel": "book", "symbol": [symbol]}})
        await self._subscribe([symbol])

    async def on_message(self, raw: str | bytes, recv_ns: int) -> None:
        """Handle one frame."""
        self.c.record_raw("book", raw, recv_ns)
        try:
            msg = json.loads(raw, parse_float=Decimal)
        except ValueError:
            self.c.log.warning("bad_json")
            return
        if not isinstance(msg, dict):
            return
        if msg.get("method") == "subscribe" and msg.get("success") is False:
            self.c.log.warning("subscribe_rejected", error=msg.get("error"), symbol=msg.get("symbol"))
            return
        if msg.get("channel") != "book" or msg.get("type") not in ("snapshot", "update"):
            return
        for entry in msg.get("data", ()):
            await self._apply(msg["type"], entry, recv_ns)

    async def _apply(self, kind: str, entry: dict[str, Any], recv_ns: int) -> None:
        symbol = entry.get("symbol")
        book = self.books.get(symbol) if isinstance(symbol, str) else None
        if book is None or not isinstance(symbol, str):
            return
        bids = [(Decimal(str(lv["price"])), Decimal(str(lv["qty"]))) for lv in entry.get("bids", ())]
        asks = [(Decimal(str(lv["price"])), Decimal(str(lv["qty"]))) for lv in entry.get("asks", ())]
        ts = iso_to_ns(entry["timestamp"]) if entry.get("timestamp") else None
        if kind == "snapshot":
            book.apply_snapshot(bids, asks, exchange_ts_ns=ts)
            self.synced.add(symbol)
        elif symbol in self.synced:
            book.apply_deltas(bids, asks, exchange_ts_ns=ts)
        else:
            return  # delta for a book that is not synced: ignore until the next snapshot
        book.truncate(self.depth)
        expected = entry.get("checksum")
        if expected is not None:
            price_prec, qty_prec = self.precision[symbol]
            if book_checksum(book, price_prec, qty_prec) != int(expected):
                self.c.checksum_failures += 1
                self.c.log.warning("checksum_mismatch", symbol=symbol, failures=self.c.checksum_failures)
                await self.resync(symbol, "checksum mismatch")
                return
        if book.is_crossed():
            await self.resync(symbol, "crossed book")
            return
        if self.c.publish_book(book, recv_ns):
            self.c.mark_healthy()


def parse_asset_pairs(
    payload: dict[str, Any], venue: str = "kraken"
) -> tuple[list[Instrument], dict[str, tuple[int, int]]]:
    """Turn the ``AssetPairs`` response into instruments and (price, qty) decimal precisions."""
    instruments: list[Instrument] = []
    precision: dict[str, tuple[int, int]] = {}
    for info in payload.get("result", {}).values():
        parts = _v2_symbol(info.get("wsname") or "")
        if parts is None:
            continue
        base, quote = parts
        symbol = f"{base}/{quote}"
        price_dec = int(info.get("pair_decimals", 0))
        lot_dec = int(info.get("lot_decimals", 0))
        precision[symbol] = (price_dec, lot_dec)
        instruments.append(
            Instrument(
                venue=venue,
                symbol=symbol,
                kind=InstrumentKind.SPOT,
                asset_class=AssetClass.CRYPTO,
                base=base,
                quote=quote,
                tick_size=Decimal(str(info.get("tick_size") or ONE.scaleb(-price_dec))),
                lot_size=ONE.scaleb(-lot_dec),
                min_qty=Decimal(str(info.get("ordermin") or "0")),
                min_notional=Decimal(str(info.get("costmin") or "0")),
                active=info.get("status") == "online",
                display_name=f"{base}/{quote}",
            )
        )
    return instruments, precision


def parse_ticker_volumes(ticker: dict[str, Any], pairs: dict[str, Any]) -> dict[str, float]:
    """24h quote volume per v2 symbol (volume times 24h vwap). Used only for ranking."""
    out: dict[str, float] = {}
    for key, info in pairs.get("result", {}).items():
        parts = _v2_symbol(info.get("wsname") or "")
        data = ticker.get("result", {}).get(key)
        if parts is None or data is None:
            continue
        try:
            out[f"{parts[0]}/{parts[1]}"] = float(Decimal(str(data["v"][1])) * Decimal(str(data["p"][1])))
        except (KeyError, IndexError, ArithmeticError):
            continue
    return out
