"""OANDA v20 connector: forex pricing stream.

Docs: https://developer.oanda.com/rest-live-v20/pricing-ep/

Instruments come from ``GET /v3/accounts/{id}/instruments`` and prices from the
HTTP streaming endpoint ``GET /v3/accounts/{id}/pricing/stream``, which sends
one JSON object per line: ``PRICE`` messages and a ``HEARTBEAT`` every five
seconds. The practice host is the default (option ``practice: true``).

The stream is a long-lived chunked HTTP response, which the shared
``HttpClient`` (request/response JSON) does not support, so this module owns a
small ``aiohttp`` session for it.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

import aiohttp
import msgspec

from arbiter.config.loader import secret
from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.errors import CredentialsMissingError, RateLimitedError, VenueError
from arbiter.core.models import Instrument
from arbiter.core.numeric import ZERO
from arbiter.mapping.assets import canonical_asset
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext, VenueConnector
from arbiter.venues.stocks.alpaca import is_fx_open, parse_rfc3339_ns, run_while_open

PRACTICE_REST = "https://api-fxpractice.oanda.com"
PRACTICE_STREAM = "https://stream-fxpractice.oanda.com"
LIVE_REST = "https://api-fxtrade.oanda.com"
LIVE_STREAM = "https://stream-fxtrade.oanda.com"
STREAM_CHUNK = 20
"""Instruments per pricing stream connection."""
STALL_S = 20.0
"""Heartbeats arrive every 5 s, so silence for this long means a dead connection."""


def parse_instrument(venue: str, item: dict[str, Any]) -> Instrument | None:
    """Turn one account instrument into an ``FX_PAIR`` instrument. Non-currency types are skipped."""
    name = item.get("name")
    if item.get("type") != "CURRENCY" or not isinstance(name, str) or "_" not in name:
        return None
    base, _, quote = name.partition("_")
    try:
        tick = Decimal(1).scaleb(-int(item["displayPrecision"]))
        lot = Decimal(1).scaleb(-int(item.get("tradeUnitsPrecision", 0)))
        min_qty = Decimal(str(item.get("minimumTradeSize", lot)))
    except (KeyError, ValueError, InvalidOperation):
        return None
    return Instrument(
        venue=venue,
        symbol=name,
        kind=InstrumentKind.FX_PAIR,
        asset_class=AssetClass.FX,
        base=canonical_asset(base),
        quote=canonical_asset(quote),
        tick_size=tick,
        lot_size=lot,
        min_qty=min_qty,
        display_name=item.get("displayName"),
    )


def parse_levels(levels: Any) -> list[tuple[Decimal, Decimal]]:
    """Parse ``[{"price": "1.1", "liquidity": 10000000}, ...]``, dropping invalid levels."""
    out: list[tuple[Decimal, Decimal]] = []
    for level in levels or []:
        try:
            price, size = Decimal(str(level["price"])), Decimal(str(level["liquidity"]))
        except (KeyError, InvalidOperation, TypeError):
            continue
        if price.is_finite() and size.is_finite() and price > ZERO and size > ZERO:
            out.append((price, size))
    return out


class OandaConnector(VenueConnector):
    """Forex quotes from the OANDA v20 pricing stream."""

    venue_id: ClassVar[str] = "oanda"
    asset_class: ClassVar[AssetClass] = AssetClass.FX
    display_name: ClassVar[str] = "OANDA"
    docs_url: ClassVar[str] = "https://developer.oanda.com/rest-live-v20/pricing-ep/"
    requires_credentials: ClassVar[bool] = True

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self.books: dict[str, L2Book] = {}
        self._session_http: aiohttp.ClientSession | None = None

    # -- configuration -----------------------------------------------------------

    @property
    def practice(self) -> bool:
        """Whether to use the practice (demo) hosts. Defaults to True."""
        return bool(self.config.options.get("practice", True))

    @property
    def account_id(self) -> str | None:
        return secret(str(self.config.options.get("account_env", "OANDA_ACCOUNT_ID")))

    def has_credentials(self) -> bool:
        return self.credential("key") is not None and self.account_id is not None

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.credential('key') or ''}",
            "Accept-Datetime-Format": "RFC3339",
        }

    def _http_session(self) -> aiohttp.ClientSession:
        if self._session_http is None or self._session_http.closed:
            self._session_http = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10), headers=self._headers()
            )
        return self._session_http

    async def close(self) -> None:
        if self._session_http is not None and not self._session_http.closed:
            await self._session_http.close()
        await super().close()

    # -- instruments -------------------------------------------------------------

    async def load_instruments(self) -> list[Instrument]:
        """List the account's tradable currency pairs."""
        host = PRACTICE_REST if self.practice else LIVE_REST
        http = self.http(host, rate=5, headers=self._headers())
        data = await http.get_json(f"/v3/accounts/{self.account_id}/instruments")
        instruments = [i for item in data.get("instruments", []) if (i := parse_instrument(self.venue_id, item))]
        if not instruments:
            raise VenueError(self.venue_id, "account returned no currency instruments")
        return instruments

    # -- streaming ---------------------------------------------------------------

    async def stream(self, instruments: list[Instrument]) -> None:
        """Stream prices while the forex week is open."""
        await run_while_open(self, is_fx_open, self._session)

    async def _session(self) -> None:
        names = [i.symbol for i in self.subscribed]
        chunks = [names[i : i + STREAM_CHUNK] for i in range(0, len(names), STREAM_CHUNK)]
        await asyncio.gather(*(self._stream_chunk(chunk) for chunk in chunks))

    async def _stream_chunk(self, names: list[str]) -> None:
        """Keep one pricing stream connected, reconnecting with backoff."""
        attempt = 0
        host = PRACTICE_STREAM if self.practice else LIVE_STREAM
        url = f"{host}/v3/accounts/{self.account_id}/pricing/stream"
        while True:
            try:
                async with self._http_session().get(url, params={"instruments": ",".join(names)}) as resp:
                    if resp.status == 429:
                        raise RateLimitedError(self.venue_id, 30.0)
                    if resp.status in (401, 403):
                        self.set_state(VenueState.FAILED, f"authorization failed (HTTP {resp.status})")
                        raise CredentialsMissingError(self.venue_id, f"HTTP {resp.status}: check the OANDA token")
                    if resp.status >= 400:
                        raise VenueError(self.venue_id, f"stream HTTP {resp.status}")
                    for name in names:
                        self.books[name] = L2Book(self.venue_id, name)
                    while True:
                        raw = await asyncio.wait_for(resp.content.readline(), timeout=STALL_S)
                        if not raw:
                            raise ConnectionError("stream closed by server")
                        attempt = 0
                        self.handle_line(raw, self.now_ns())
            except (RateLimitedError, CredentialsMissingError):
                raise
            except (aiohttp.ClientError, ConnectionError, TimeoutError, VenueError) as exc:
                attempt += 1
                self.log.warning("stream_disconnected", error=str(exc), attempt=attempt)
                self.set_state(VenueState.DEGRADED, f"stream disconnected: {type(exc).__name__}")
                for book in self.books.values():
                    book.clear()
                await self.ctx.clock.sleep(min(30.0, 2.0**attempt))

    def handle_line(self, raw: bytes | str, recv_ts_ns: int) -> None:
        """Process one line of the pricing stream."""
        if not raw.strip():
            return
        self.record_raw("pricing", raw, recv_ts_ns)
        try:
            msg = msgspec.json.decode(raw)
        except msgspec.DecodeError:
            self.log.warning("bad_stream_line")
            return
        kind = msg.get("type")
        if kind == "HEARTBEAT":
            if self.state is not VenueState.MAINTENANCE:
                self.mark_healthy()
        elif kind == "PRICE":
            self.handle_price(msg, recv_ts_ns)

    def handle_price(self, msg: dict[str, Any], recv_ts_ns: int) -> None:
        """Apply a ``PRICE`` message. Non-tradeable prices mean the market is closed."""
        book = self.books.get(str(msg.get("instrument")))
        if book is None:
            return
        if not msg.get("tradeable", msg.get("status") == "tradeable"):
            book.clear()
            if self.state is not VenueState.MAINTENANCE:
                self.set_state(VenueState.MAINTENANCE, "market closed")
            return
        try:
            ts_ns: int | None = parse_rfc3339_ns(str(msg["time"]))
        except (KeyError, ValueError):
            ts_ns = None
        book.apply_snapshot(parse_levels(msg.get("bids")), parse_levels(msg.get("asks")), exchange_ts_ns=ts_ns)
        if self.publish_book(book, recv_ts_ns):
            self.mark_healthy()
