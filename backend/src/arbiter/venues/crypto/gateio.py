"""Gate.io spot connector.

Uses the v4 ``spot.order_book_update`` channel (100 ms) with the documented
local-book procedure: subscribe, buffer updates, fetch ``/spot/order_book`` with
``with_id=true``, drop updates whose last id ``u`` is at or below the snapshot
id, require the first applied update to straddle ``id + 1`` (``U <= id + 1 <= u``)
and every later update to continue with ``U == previous u + 1``.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

import msgspec

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.core.models import Instrument
from arbiter.mapping.assets import canonical_asset
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext, VenueConnector, parse_decimal_pairs
from arbiter.venues.http import HttpClient
from arbiter.venues.ws import ResilientWebSocket, WsSettings

REST_URL = "https://api.gateio.ws"
WS_URL = "wss://api.gateio.ws/ws/v4/"
SNAPSHOT_LIMIT = 100
BOOK_CAP = 500
"""Levels kept per side. The feed is full depth, so keep far more than is published."""
NS_PER_MS = 1_000_000
MAX_BUFFER = 20_000


class _SymbolSync:
    """Sync state for one pair: buffering until the REST snapshot is applied."""

    __slots__ = ("awaiting_first", "buffer", "synced", "task")

    def __init__(self) -> None:
        self.buffer: list[dict[str, Any]] = []
        self.synced = False
        self.awaiting_first = False
        """True until the first update after the snapshot has been applied."""
        self.task: asyncio.Task[None] | None = None


def _step(decimals: int) -> Decimal:
    """``10 ** -decimals`` as an exact Decimal."""
    return Decimal(1).scaleb(-decimals)


class GateioConnector(VenueConnector):
    """Gate.io spot order books via ``order_book_update`` with snapshot sync."""

    venue_id = "gateio"
    asset_class = AssetClass.CRYPTO
    display_name = "Gate.io"
    docs_url = "https://www.gate.io/docs/developers/apiv4/ws/en/"
    requires_credentials = False

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self._books: dict[str, L2Book] = {}
        self._sync: dict[str, _SymbolSync] = {}
        self._volumes: dict[str, float] = {}
        self._client: HttpClient | None = None
        self.resync_count = 0

    @property
    def client(self) -> HttpClient:
        """Shared REST client (created on first use)."""
        if self._client is None:
            self._client = self.http(REST_URL, rate=8)
        return self._client

    # -- reference data ---------------------------------------------------------

    async def load_instruments(self) -> list[Instrument]:
        """Fetch ``currency_pairs`` and 24h volumes from ``tickers``."""
        payload = await self.client.get_json("/api/v4/spot/currency_pairs")
        instruments = self.parse_pairs(payload)
        try:
            self._volumes = self.parse_tickers(await self.client.get_json("/api/v4/spot/tickers"))
        except RateLimitedError:
            raise
        except VenueError as exc:
            self.log.warning("tickers_unavailable", error=str(exc))
        return instruments

    def parse_pairs(self, rows: list[dict[str, Any]]) -> list[Instrument]:
        """Turn the ``currency_pairs`` response into instruments."""
        out: list[Instrument] = []
        for row in rows:
            out.append(
                Instrument(
                    venue=self.venue_id,
                    symbol=row["id"],
                    kind=InstrumentKind.SPOT,
                    asset_class=AssetClass.CRYPTO,
                    base=canonical_asset(row["base"]),
                    quote=canonical_asset(row["quote"]),
                    tick_size=_step(int(row["precision"])),
                    lot_size=_step(int(row["amount_precision"])),
                    min_qty=Decimal(str(row.get("min_base_amount") or "0")),
                    min_notional=Decimal(str(row.get("min_quote_amount") or "0")),
                    active=row.get("trade_status") == "tradable",
                )
            )
        return out

    @staticmethod
    def parse_tickers(rows: list[dict[str, Any]]) -> dict[str, float]:
        """Map pair to 24h quote volume."""
        return {r["currency_pair"]: float(r.get("quote_volume") or 0) for r in rows}

    def rank_key(self, instrument: Instrument) -> float:
        """24h quote volume."""
        return self._volumes.get(instrument.symbol, 0.0)

    # -- streaming --------------------------------------------------------------

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run the feed for all pairs on one socket, forever."""
        symbols = [i.symbol for i in instruments]
        self._books = {s: L2Book(self.venue_id, s) for s in symbols}
        self._sync = {s: _SymbolSync() for s in symbols}

        async def on_open(ws: ResilientWebSocket) -> None:
            for symbol in symbols:
                self.reset_symbol(symbol)
            self.set_state(VenueState.SYNCING, "websocket connected")
            for symbol in symbols:
                await self.subscribe(ws, symbol)
                self.start_snapshot(symbol)
                await self.ctx.clock.sleep(0.05)

        async def on_message(message: str | bytes, recv_ns: int) -> None:
            self.handle_message(message, recv_ns)

        ws = ResilientWebSocket(
            self.venue_id,
            WS_URL,
            on_open=on_open,
            on_message=on_message,
            settings=WsSettings(
                ping_interval_s=None,
                ping_timeout_s=None,
                app_ping_interval_s=15.0,
                app_ping_payload={"time": 0, "channel": "spot.ping"},
                stall_timeout_s=30.0,
            ),
            now_ns=self.now_ns,
        )
        try:
            await ws.run()
        finally:
            for state in self._sync.values():
                if state.task is not None:
                    state.task.cancel()

    async def subscribe(self, ws: ResilientWebSocket, symbol: str) -> None:
        """Subscribe to 100 ms order book updates for one pair."""
        await ws.send(
            {
                "time": self.now_ns() // 1_000_000_000,
                "channel": "spot.order_book_update",
                "event": "subscribe",
                "payload": [symbol, "100ms"],
            }
        )

    def reset_symbol(self, symbol: str) -> None:
        """Drop a book and its buffer so it resyncs from scratch."""
        state = self._sync[symbol]
        if state.task is not None:
            state.task.cancel()
            state.task = None
        state.buffer.clear()
        state.synced = False
        state.awaiting_first = False
        self._books[symbol].clear()

    def start_snapshot(self, symbol: str) -> None:
        """Begin (or restart) the snapshot fetch for one pair."""
        state = self._sync[symbol]
        if state.task is not None:
            state.task.cancel()
        state.task = asyncio.create_task(self._snapshot_task(symbol))

    async def _snapshot_task(self, symbol: str) -> None:
        """Fetch snapshots until one is not older than the buffered updates."""
        while True:
            try:
                payload = await self.client.get_json(
                    "/api/v4/spot/order_book",
                    {"currency_pair": symbol, "limit": SNAPSHOT_LIMIT, "with_id": "true"},
                )
                if self.apply_snapshot(symbol, payload):
                    return
                delay = 0.25  # the REST book lagged the stream; keep the buffer and fetch again
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.warning("snapshot_failed", symbol=symbol, error=str(exc))
                self.set_state(VenueState.DEGRADED, f"snapshot failed for {symbol}")
                delay = 2.0
            await self.ctx.clock.sleep(delay)

    def apply_snapshot(self, symbol: str, data: dict[str, Any]) -> bool:
        """Install the REST snapshot, then replay buffered updates in order.

        Returns False, leaving the buffer untouched, when the snapshot is older
        than the first buffered update that is not already covered by it (the
        caller then fetches a fresh snapshot).
        """
        book = self._books[symbol]
        state = self._sync[symbol]
        snap_id = int(data["id"])
        first_needed = next((u for u in state.buffer if int(u["u"]) > snap_id), None)
        if first_needed is not None and int(first_needed["U"]) > snap_id + 1:
            return False
        ts = data.get("update") or data.get("current")
        book.apply_snapshot(
            parse_decimal_pairs(data["bids"]),
            parse_decimal_pairs(data["asks"]),
            seq=snap_id,
            exchange_ts_ns=int(ts) * NS_PER_MS if ts else None,
        )
        state.synced = True
        state.awaiting_first = True
        buffered, state.buffer = state.buffer, []
        recv_ns = self.now_ns()
        for update in buffered:
            if not state.synced:
                break
            self._apply_update(symbol, update)
        if state.synced:
            self._publish(symbol, recv_ns)
        return True

    def handle_message(self, message: str | bytes, recv_ns: int) -> None:
        """Dispatch one raw WebSocket message."""
        try:
            msg = msgspec.json.decode(message)
        except msgspec.DecodeError:
            self.log.warning("bad_json")
            return
        channel = msg.get("channel")
        if channel != "spot.order_book_update":
            if msg.get("error"):
                self.log.warning("ws_error", error=msg["error"])
            return
        if msg.get("event") != "update":
            return
        self.record_raw("order_book_update", message, recv_ns)
        result = msg["result"]
        symbol = result["s"]
        state = self._sync.get(symbol)
        if state is None:
            return
        if not state.synced:
            if len(state.buffer) >= MAX_BUFFER:
                state.buffer.clear()
            state.buffer.append(result)
            return
        self._apply_update(symbol, result)
        if state.synced:
            self._publish(symbol, recv_ns)

    def _apply_update(self, symbol: str, result: dict[str, Any]) -> None:
        book = self._books[symbol]
        first, last = int(result["U"]), int(result["u"])
        local = book.seq if book.seq is not None else -1
        if last <= local:
            return  # already contained in the snapshot
        state = self._sync[symbol]
        ok = first <= local + 1 if state.awaiting_first else first == local + 1
        if not ok:
            self.resync_count += 1
            self.log.warning("sequence_gap", symbol=symbol, local=local, first=first, resyncs=self.resync_count)
            self.set_state(VenueState.DEGRADED, f"sequence gap on {symbol}, resyncing")
            self.reset_symbol(symbol)
            self.start_snapshot(symbol)
            return
        state.awaiting_first = False
        t = result.get("t")
        book.apply_deltas(
            parse_decimal_pairs(result.get("b") or ()),
            parse_decimal_pairs(result.get("a") or ()),
            seq=last,
            exchange_ts_ns=int(t) * NS_PER_MS if t else None,
        )
        book.truncate(BOOK_CAP)

    def _publish(self, symbol: str, recv_ns: int) -> None:
        book = self._books[symbol]
        if book.is_crossed():
            self.log.warning("crossed_book", symbol=symbol)
            self.set_state(VenueState.DEGRADED, f"crossed book on {symbol}, resyncing")
            self.reset_symbol(symbol)
            self.start_snapshot(symbol)
            return
        if self.publish_book(book, recv_ns):
            self.mark_healthy()
