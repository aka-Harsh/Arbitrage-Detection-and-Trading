"""Bitfinex spot connector.

Uses the v2 public ``book`` channel (precision ``P0``, 25 levels) with the
checksum flag enabled through the ``conf`` event. Bitfinex sends a ``cs``
message every second or so; the local book's CRC32 is compared each time, and
a mismatch drops the book (nothing is published) and re-subscribes the channel.

Symbols look like ``tBTCUSD`` or ``tAVAX:USD``. Tether is ``UST`` on Bitfinex,
which :func:`canonical_asset` maps to ``USDT``.
"""

from __future__ import annotations

import asyncio
import json
import zlib
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.core.models import Instrument
from arbiter.mapping.assets import canonical_asset
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext, VenueConnector
from arbiter.venues.http import HttpClient
from arbiter.venues.ws import ResilientWebSocket, WsSettings

REST_URL = "https://api-pub.bitfinex.com"
WS_URL = "wss://api-pub.bitfinex.com/ws/2"
BOOK_LEN = 25
CHANNELS_PER_SOCKET = 25
"""Bitfinex allows 30 channels per socket; stay below."""
FLAG_CHECKSUM = 131072
LOT_SIZE = Decimal("0.00000001")

Sender = Callable[[dict[str, Any]], Awaitable[None]]


def js_number_str(value: Decimal) -> str:
    """Render a number the way JavaScript's ``Number#toString`` does.

    Bitfinex computes checksums over JavaScript number strings: plain notation
    down to 1e-6, then exponent form (``1e-7``), with no trailing zeros.
    """
    if value == 0:
        return "0"
    norm = value.normalize()
    sign, digits, exp = norm.as_tuple()
    assert isinstance(exp, int)
    digit_str = "".join(str(d) for d in digits)
    point = len(digit_str) + exp  # position of the decimal point relative to the digits
    prefix = "-" if sign else ""
    if -6 < point <= 21:
        if exp >= 0:
            return prefix + digit_str + "0" * exp
        if point > 0:
            return prefix + digit_str[:point] + "." + digit_str[point:]
        return prefix + "0." + "0" * (-point) + digit_str
    mantissa = digit_str[0] + ("." + digit_str[1:] if len(digit_str) > 1 else "")
    e = point - 1
    return f"{prefix}{mantissa}e{'+' if e >= 0 else '-'}{abs(e)}"


def book_checksum(book: L2Book) -> int:
    """Bitfinex checksum: CRC32 (signed) of the top 25 levels, bid and ask interleaved.

    Format is ``bidPrice:bidAmount:askPrice:askAmount:...`` where ask amounts
    are negative.
    """
    bids = book.top_bids(BOOK_LEN)
    asks = book.top_asks(BOOK_LEN)
    parts: list[str] = []
    for i in range(BOOK_LEN):
        if i < len(bids):
            parts += [js_number_str(bids[i][0]), js_number_str(bids[i][1])]
        if i < len(asks):
            parts += [js_number_str(asks[i][0]), js_number_str(-asks[i][1])]
    value = zlib.crc32(":".join(parts).encode())
    return value - (1 << 32) if value >= 1 << 31 else value


def split_pair(pair: str) -> tuple[str, str] | None:
    """Split ``BTCUSD`` or ``AVAX:USD`` into base and quote, or None if unparseable."""
    if ":" in pair:
        base, _, quote = pair.partition(":")
        return (base, quote) if base and quote else None
    if len(pair) == 6:
        return pair[:3], pair[3:]
    return None


class BitfinexConnector(VenueConnector):
    """Bitfinex spot order books with checksum validation."""

    venue_id = "bitfinex"
    asset_class = AssetClass.CRYPTO
    display_name = "Bitfinex"
    docs_url = "https://docs.bitfinex.com/reference/ws-public-books"
    requires_credentials = False

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self._volumes: dict[str, float] = {}
        self._client: HttpClient | None = None
        self._books: dict[str, L2Book] = {}
        self._chan_symbol: dict[int, str] = {}
        self._unsynced: set[str] = set()
        self.checksum_mismatches = 0

    @property
    def client(self) -> HttpClient:
        """Shared REST client (created on first use)."""
        if self._client is None:
            self._client = self.http(REST_URL, rate=2)
        return self._client

    # -- reference data ---------------------------------------------------------

    async def load_instruments(self) -> list[Instrument]:
        """Fetch pair list, min order sizes and 24h volumes."""
        pairs = await self.client.get_json("/v2/conf/pub:list:pair:exchange")
        info = await self.client.get_json("/v2/conf/pub:info:pair")
        try:
            self._volumes = self.parse_tickers(await self.client.get_json("/v2/tickers", {"symbols": "ALL"}))
        except RateLimitedError:
            raise
        except VenueError as exc:
            self.log.warning("tickers_unavailable", error=str(exc))
        return self.parse_instruments(pairs, info)

    def parse_instruments(self, pairs: list[Any], info: list[Any]) -> list[Instrument]:
        """Build instruments from ``list:pair:exchange`` and ``info:pair``."""
        min_sizes: dict[str, Decimal] = {}
        for pair, details in info[0]:
            if details[3] is not None:
                min_sizes[pair] = Decimal(str(details[3]))
        out: list[Instrument] = []
        for pair in pairs[0]:
            if pair.startswith("TEST"):
                continue  # paper-trading pairs
            parts = split_pair(pair)
            if parts is None:
                continue
            min_qty = min_sizes.get(pair, Decimal(0))
            out.append(
                Instrument(
                    venue=self.venue_id,
                    symbol=f"t{pair}",
                    kind=InstrumentKind.SPOT,
                    asset_class=AssetClass.CRYPTO,
                    base=canonical_asset(parts[0]),
                    quote=canonical_asset(parts[1]),
                    lot_size=LOT_SIZE,
                    min_qty=min_qty,
                )
            )
        return out

    @staticmethod
    def parse_tickers(rows: list[Any]) -> dict[str, float]:
        """Map symbol to approximate 24h quote volume (base volume times last price)."""
        out: dict[str, float] = {}
        for row in rows:
            if isinstance(row[0], str) and row[0].startswith("t") and len(row) >= 9:
                out[row[0]] = float(row[8]) * float(row[7])
        return out

    def rank_key(self, instrument: Instrument) -> float:
        """Approximate 24h quote volume."""
        return self._volumes.get(instrument.symbol, 0.0)

    # -- streaming --------------------------------------------------------------

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run one socket per 25 symbols, forever."""
        symbols = [i.symbol for i in instruments]
        self._books = {s: L2Book(self.venue_id, s) for s in symbols}
        shards = [symbols[i : i + CHANNELS_PER_SOCKET] for i in range(0, len(symbols), CHANNELS_PER_SOCKET)]
        await asyncio.gather(*(self._run_socket(shard) for shard in shards))

    async def _run_socket(self, shard: list[str]) -> None:
        async def on_open(ws: ResilientWebSocket) -> None:
            for symbol in shard:
                self._books[symbol].clear()
                self._unsynced.add(symbol)
            stale = [c for c, s in self._chan_symbol.items() if s in shard]
            for chan in stale:
                del self._chan_symbol[chan]
            self.set_state(VenueState.SYNCING, "websocket connected")
            await ws.send({"event": "conf", "flags": FLAG_CHECKSUM})
            for symbol in shard:
                await self.subscribe(ws.send, symbol)
                await self.ctx.clock.sleep(0.05)

        async def on_message(message: str | bytes, recv_ns: int) -> None:
            await self.handle_message(ws.send, message, recv_ns)

        ws = ResilientWebSocket(
            self.venue_id,
            WS_URL,
            on_open=on_open,
            on_message=on_message,
            settings=WsSettings(stall_timeout_s=30.0),
            now_ns=self.now_ns,
        )
        await ws.run()

    @staticmethod
    async def subscribe(send: Sender, symbol: str) -> None:
        """Subscribe to the 25-level raw-precision book of one symbol."""
        await send(
            {
                "event": "subscribe",
                "channel": "book",
                "symbol": symbol,
                "prec": "P0",
                "freq": "F0",
                "len": str(BOOK_LEN),
            }
        )

    async def resync(self, send: Sender, symbol: str, reason: str) -> None:
        """Drop the book and re-subscribe its channel to get a fresh snapshot."""
        self.set_state(VenueState.DEGRADED, f"{reason} on {symbol}, resyncing")
        self._books[symbol].clear()
        self._unsynced.add(symbol)
        for chan, sym in list(self._chan_symbol.items()):
            if sym == symbol:
                del self._chan_symbol[chan]
                await send({"event": "unsubscribe", "chanId": chan})
        await self.subscribe(send, symbol)

    async def handle_message(self, send: Sender, message: str | bytes, recv_ns: int) -> None:
        """Dispatch one raw WebSocket message."""
        try:
            msg = json.loads(message, parse_float=Decimal)
        except ValueError:
            self.log.warning("bad_json")
            return
        if isinstance(msg, dict):
            self._handle_event(msg)
            return
        if not isinstance(msg, list) or len(msg) < 2:
            return
        symbol = self._chan_symbol.get(msg[0])
        if symbol is None:
            return
        self.record_raw("book", message, recv_ns)
        payload = msg[1]
        if payload == "hb":
            return
        if payload == "cs":
            await self._on_checksum(send, symbol, int(msg[2]))
            return
        if self._apply(symbol, payload):
            book = self._books[symbol]
            if book.is_crossed():
                await self.resync(send, symbol, "crossed book")
            elif self.publish_book(book, recv_ns):
                self.mark_healthy()

    def _handle_event(self, msg: dict[str, Any]) -> None:
        event = msg.get("event")
        if event == "subscribed" and msg.get("channel") == "book":
            self._chan_symbol[int(msg["chanId"])] = msg["symbol"]
        elif event == "error":
            self.log.warning("ws_error", code=msg.get("code"), message=msg.get("msg"))
        elif event == "info" and msg.get("code") in (20051, 20060):
            self.log.warning("ws_info", code=msg.get("code"), message=msg.get("msg"))

    def _apply(self, symbol: str, payload: list[Any]) -> bool:
        """Apply a snapshot (list of rows) or one update row. Returns False if ignored."""
        book = self._books[symbol]
        if payload and isinstance(payload[0], list):
            book.clear()
            for row in payload:
                self._apply_row(book, row)
            self._unsynced.discard(symbol)
        else:
            if symbol in self._unsynced:
                return False  # update before a snapshot: ignore until synced
            self._apply_row(book, payload)
        book.truncate(BOOK_LEN)
        return True

    @staticmethod
    def _apply_row(book: L2Book, row: list[Any]) -> None:
        """One ``[price, count, amount]`` row: count 0 deletes, amount sign picks the side."""
        price = Decimal(str(row[0]))
        count = int(row[1])
        amount = Decimal(str(row[2]))
        if count == 0:
            levels = book.bids if amount > 0 else book.asks
            levels.pop(price, None)
        elif amount > 0:
            book.bids[price] = amount
        else:
            book.asks[price] = -amount

    async def _on_checksum(self, send: Sender, symbol: str, expected: int) -> None:
        """Compare the venue's checksum with the local book; resync on mismatch."""
        if symbol in self._unsynced:
            return
        actual = book_checksum(self._books[symbol])
        if actual != expected:
            self.checksum_mismatches += 1
            self.log.warning(
                "checksum_mismatch", symbol=symbol, expected=expected, actual=actual, total=self.checksum_mismatches
            )
            await self.resync(send, symbol, "checksum mismatch")
