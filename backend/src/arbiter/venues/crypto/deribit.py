"""Deribit connector: BTC and ETH perpetuals and dated futures over public JSON-RPC.

Instruments come from ``public/get_instruments`` (inverse ``BTC``/``ETH`` books
and the linear ``USDC`` book). Books use the ``book.{instrument}.100ms``
channel: one snapshot, then incremental changes chained by
``change_id``/``prev_change_id``. A broken chain suppresses publishing for that
instrument and resubscribes its channel to obtain a fresh snapshot.

Quantity units in published books follow Deribit's own amounts:

* inverse contracts (``BTC-PERPETUAL``, ``BTC-26MAR27``): **USD notional**.
  ``Instrument.is_inverse`` is True, ``quote`` is ``USD``, ``settle`` is the
  coin and ``contract_size`` is the USD value of one contract (10 for BTC, 1
  for ETH). ``lot_size`` and ``min_qty`` are in USD too.
* linear contracts (``BTC_USDC-PERPETUAL``): base-asset units.

Funding comes from the ``ticker`` channel. Deribit accrues funding
continuously, so ``FundingUpdate.rate`` is the 8-hour funding rate
(``funding_8h``), ``interval_s`` is 28800, ``predicted_rate`` is the
instantaneous ``current_funding`` and ``next_funding_ns`` is left unset.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.models import FundingUpdate, Instrument
from arbiter.core.numeric import ONE, ZERO
from arbiter.mapping.assets import canonical_asset
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import VenueConnector
from arbiter.venues.ws import Message, ResilientWebSocket, WsSettings

REST_URL = "https://www.deribit.com/api/v2"
WS_URL = "wss://www.deribit.com/ws/api/v2"
CURRENCIES = ("BTC", "ETH", "USDC")
"""Deribit ``currency`` values to list: inverse BTC and ETH books, linear USDC book."""
DEFAULT_BASES = ("BTC", "ETH")
FUNDING_INTERVAL_S = 8 * 3600
FUNDING_MIN_GAP_NS = 5_000_000_000
MAX_BOOK_LEVELS = 500
SUBSCRIBE_BATCH = 25
HEARTBEAT_S = 15
NS_PER_MS = 1_000_000
NS_PER_US = 1_000


def _dec(value: object) -> Decimal:
    return Decimal(str(value))


def _loads(message: Message) -> Any:
    """Decode JSON with floats as exact ``Decimal`` so no binary float touches prices."""
    return json.loads(message, parse_float=Decimal)


def parse_instrument(raw: dict[str, Any], venue: str = "deribit") -> Instrument | None:
    """Convert one ``get_instruments`` entry to an ``Instrument``. Returns None for non-futures."""
    if raw.get("kind") != "future":
        return None
    perpetual = raw.get("settlement_period") == "perpetual"
    inverse = raw.get("instrument_type") == "reversed" or raw.get("future_type") == "reversed"
    expiry = raw.get("expiration_timestamp")
    min_trade = _dec(raw["min_trade_amount"])
    return Instrument(
        venue=venue,
        symbol=str(raw["instrument_name"]),
        kind=InstrumentKind.PERPETUAL if perpetual else InstrumentKind.FUTURE,
        asset_class=AssetClass.CRYPTO,
        base=canonical_asset(str(raw["base_currency"])),
        quote=canonical_asset(str(raw["quote_currency"])),
        settle=canonical_asset(str(raw["settlement_currency"])),
        tick_size=_dec(raw["tick_size"]),
        lot_size=min_trade,
        min_qty=min_trade,
        min_notional=ZERO,
        contract_size=_dec(raw["contract_size"]) if inverse else ONE,
        is_inverse=inverse,
        expiry_ns=None if perpetual or expiry is None else int(expiry) * NS_PER_MS,
        active=bool(raw.get("is_active", True)) and raw.get("state") == "open",
        display_name=str(raw["instrument_name"]),
    )


class DeribitConnector(VenueConnector):
    """Deribit futures and perpetuals (public market data only, no credentials)."""

    venue_id = "deribit"
    asset_class = AssetClass.CRYPTO
    display_name = "Deribit"
    docs_url = "https://docs.deribit.com/"
    requires_credentials = False

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._volume_usd: dict[str, float] = {}
        self._books: dict[str, L2Book] = {}
        self._synced: set[str] = set()
        self._last_funding_ns: dict[str, int] = {}
        self._perps: set[str] = set()
        self._ws: ResilientWebSocket | None = None
        self._next_id = 100
        self.gap_count = 0

    # -- reference data ----------------------------------------------------------

    def _bases(self) -> set[str]:
        configured = self.config.options.get("bases")
        return {canonical_asset(str(b)) for b in (configured or DEFAULT_BASES)}

    async def load_instruments(self) -> list[Instrument]:
        """List BTC/ETH futures from the inverse and USDC books and remember their volumes."""
        http = self.http(REST_URL, rate=10)
        bases = self._bases()
        out: dict[str, Instrument] = {}
        self._volume_usd = {}
        for currency in CURRENCIES:
            payload = await http.get_json("public/get_instruments", {"currency": currency, "kind": "future"})
            for raw in payload["result"]:
                inst = parse_instrument(raw, self.venue_id)
                if inst is not None and inst.base in bases:
                    out[inst.symbol] = inst
            summary = await http.get_json(
                "public/get_book_summary_by_currency", {"currency": currency, "kind": "future"}
            )
            for item in summary["result"]:
                volume = item.get("volume_usd") or item.get("volume_notional") or 0
                self._volume_usd[str(item["instrument_name"])] = float(volume)
        return list(out.values())

    def rank_key(self, instrument: Instrument) -> float:
        """24-hour USD volume, so liquid contracts are subscribed first."""
        return self._volume_usd.get(instrument.symbol, 0.0)

    # -- streaming ---------------------------------------------------------------

    async def stream(self, instruments: list[Instrument]) -> None:
        """Subscribe to book (and ticker for perpetuals) channels and keep books valid forever."""
        self._books = {i.symbol: L2Book(self.venue_id, i.symbol) for i in instruments}
        self._perps = {i.symbol for i in instruments if i.kind is InstrumentKind.PERPETUAL}
        self._synced = set()

        async def on_open(ws: ResilientWebSocket) -> None:
            self._ws = ws
            self.reset_books()
            self.set_state(VenueState.SYNCING, "subscribing")
            await ws.send(self._rpc("public/set_heartbeat", {"interval": HEARTBEAT_S}))
            channels = [book_channel(s) for s in self._books] + [ticker_channel(s) for s in sorted(self._perps)]
            for chunk in _chunks(channels, SUBSCRIBE_BATCH):
                await ws.send(self._rpc("public/subscribe", {"channels": chunk}))

        async def on_message(message: Message, recv_ns: int) -> None:
            await self.handle_message(message, recv_ns)

        ws = ResilientWebSocket(
            "deribit",
            WS_URL,
            on_open=on_open,
            on_message=on_message,
            settings=WsSettings(stall_timeout_s=60.0),
            now_ns=self.now_ns,
        )
        await ws.run()

    def reset_books(self) -> None:
        """Forget all book state. Called on every (re)connect before resubscribing."""
        for book in self._books.values():
            book.clear()
        self._synced.clear()

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        return {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}

    async def handle_message(self, message: Message, recv_ns: int) -> None:
        """Dispatch one raw WebSocket message."""
        data = _loads(message)
        if not isinstance(data, dict):
            return
        method = data.get("method")
        if method == "subscription":
            params = data["params"]
            channel = str(params["channel"])
            self.record_raw(channel, message, recv_ns)
            if channel.startswith("book."):
                await self.handle_book(params["data"], recv_ns)
            elif channel.startswith("ticker."):
                self.handle_ticker(params["data"], recv_ns)
        elif method == "heartbeat":
            if data.get("params", {}).get("type") == "test_request" and self._ws is not None:
                await self._ws.send(self._rpc("public/test", {}))
        elif "error" in data:
            self.log.warning("deribit_rpc_error", error=str(data["error"]))

    async def handle_book(self, data: dict[str, Any], recv_ns: int) -> None:
        """Apply a book snapshot or change, checking the ``change_id`` chain."""
        symbol = str(data["instrument_name"])
        book = self._books.get(symbol)
        if book is None:
            return
        change_id = int(data["change_id"])
        exchange_ts = int(data["timestamp"]) * NS_PER_MS if data.get("timestamp") is not None else None
        if data.get("type") == "snapshot":
            book.apply_snapshot(_levels(data["bids"]), _levels(data["asks"]), change_id, exchange_ts)
            self._synced.add(symbol)
        else:
            if symbol not in self._synced:
                return
            prev = data.get("prev_change_id")
            if prev is None or int(prev) != book.seq:
                await self._gap(symbol, book, f"expected prev_change_id {book.seq}, got {prev}")
                return
            book.apply_deltas(_levels(data["bids"]), _levels(data["asks"]), change_id, exchange_ts)
        book.truncate(MAX_BOOK_LEVELS)
        if symbol in self._synced and self.publish_book(book, recv_ns):
            self.mark_healthy()

    async def _gap(self, symbol: str, book: L2Book, reason: str) -> None:
        self.gap_count += 1
        self._synced.discard(symbol)
        book.clear()
        self.log.warning("deribit_book_gap", symbol=symbol, reason=reason, gaps=self.gap_count)
        self.set_state(VenueState.DEGRADED, f"{symbol}: {reason}; resyncing")
        if self._ws is not None:
            channel = book_channel(symbol)
            await self._ws.send(self._rpc("public/unsubscribe", {"channels": [channel]}))
            await self._ws.send(self._rpc("public/subscribe", {"channels": [channel]}))

    def handle_ticker(self, data: dict[str, Any], recv_ns: int) -> None:
        """Publish funding for a perpetual, at most once every few seconds per instrument."""
        symbol = str(data["instrument_name"])
        if symbol not in self._perps or data.get("funding_8h") is None:
            return
        last = self._last_funding_ns.get(symbol)
        if last is not None and recv_ns - last < FUNDING_MIN_GAP_NS:
            return
        self._last_funding_ns[symbol] = recv_ns
        current = data.get("current_funding")
        self.publish_funding(
            FundingUpdate(
                venue=self.venue_id,
                symbol=symbol,
                rate=_dec(data["funding_8h"]),
                interval_s=FUNDING_INTERVAL_S,
                recv_ts_ns=recv_ns,
                predicted_rate=_dec(current) if current is not None else None,
                mark_price=_dec(data["mark_price"]) if data.get("mark_price") is not None else None,
                index_price=_dec(data["index_price"]) if data.get("index_price") is not None else None,
            )
        )


def book_channel(symbol: str) -> str:
    """Channel name of the 100 ms full-depth book feed."""
    return f"book.{symbol}.100ms"


def ticker_channel(symbol: str) -> str:
    """Channel name of the aggregated ticker feed (funding, mark and index price)."""
    return f"ticker.{symbol}.agg2"


def _levels(raw: Iterable[list[Any]]) -> list[tuple[Decimal, Decimal]]:
    """``[action, price, amount]`` entries to ``(price, size)``; ``delete`` becomes size zero."""
    out: list[tuple[Decimal, Decimal]] = []
    for entry in raw:
        action, price, amount = entry[0], _dec(entry[1]), _dec(entry[2])
        out.append((price, ZERO if action == "delete" else amount))
    return out


def _chunks(items: list[str], size: int) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]
