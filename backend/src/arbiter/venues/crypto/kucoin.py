"""KuCoin spot connector.

Public WebSocket access needs a short-lived token from ``bullet-public``, which
is fetched by a URL factory on every (re)connect. Order books follow KuCoin's
documented level-2 procedure: subscribe, buffer the pushes, fetch the REST
snapshot, discard pushes at or below its sequence, then apply the rest while
checking that ``sequenceStart`` continues from the previous ``sequenceEnd``.
"""

from __future__ import annotations

import asyncio
import uuid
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

REST_URL = "https://api.kucoin.com"
SYMBOLS_PER_SUBSCRIBE = 100
SYMBOLS_PER_SOCKET = 100
BOOK_CAP = 500
"""Levels kept per side. The feed is full depth, so keep far more than is published."""
NS_PER_MS = 1_000_000
MAX_BUFFER = 20_000


class _SymbolSync:
    """Sync state for one symbol: buffering until the REST snapshot is applied."""

    __slots__ = ("buffer", "synced", "task")

    def __init__(self) -> None:
        self.buffer: list[dict[str, Any]] = []
        self.synced = False
        self.task: asyncio.Task[None] | None = None


class KucoinConnector(VenueConnector):
    """KuCoin spot order books via level2 with sequence sync."""

    venue_id = "kucoin"
    asset_class = AssetClass.CRYPTO
    display_name = "KuCoin"
    docs_url = "https://www.kucoin.com/docs-new/websocket-api/base-info/introduction"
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
            self._client = self.http(REST_URL, rate=5)
        return self._client

    # -- reference data ---------------------------------------------------------

    async def load_instruments(self) -> list[Instrument]:
        """Fetch ``/api/v2/symbols`` and 24h volumes from ``allTickers``."""
        payload = await self.client.get_json("/api/v2/symbols")
        instruments = self.parse_symbols(payload)
        try:
            self._volumes = self.parse_volumes(await self.client.get_json("/api/v1/market/allTickers"))
        except RateLimitedError:
            raise
        except VenueError as exc:
            self.log.warning("tickers_unavailable", error=str(exc))
        return instruments

    def parse_symbols(self, payload: dict[str, Any]) -> list[Instrument]:
        """Turn the ``symbols`` response into instruments."""
        out: list[Instrument] = []
        for row in payload["data"]:
            out.append(
                Instrument(
                    venue=self.venue_id,
                    symbol=row["symbol"],
                    kind=InstrumentKind.SPOT,
                    asset_class=AssetClass.CRYPTO,
                    base=canonical_asset(row["baseCurrency"]),
                    quote=canonical_asset(row["quoteCurrency"]),
                    tick_size=Decimal(str(row["priceIncrement"])),
                    lot_size=Decimal(str(row["baseIncrement"])),
                    min_qty=Decimal(str(row["baseMinSize"])),
                    min_notional=Decimal(str(row.get("minFunds") or row.get("quoteMinSize") or "0")),
                    active=bool(row.get("enableTrading")),
                )
            )
        return out

    @staticmethod
    def parse_volumes(payload: dict[str, Any]) -> dict[str, float]:
        """Map symbol to 24h quote volume."""
        return {t["symbol"]: float(t.get("volValue") or 0) for t in payload["data"]["ticker"]}

    def rank_key(self, instrument: Instrument) -> float:
        """24h quote volume."""
        return self._volumes.get(instrument.symbol, 0.0)

    # -- streaming --------------------------------------------------------------

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run one socket per 100 symbols, forever."""
        symbols = [i.symbol for i in instruments]
        self._books = {s: L2Book(self.venue_id, s) for s in symbols}
        self._sync = {s: _SymbolSync() for s in symbols}
        shards = [symbols[i : i + SYMBOLS_PER_SOCKET] for i in range(0, len(symbols), SYMBOLS_PER_SOCKET)]
        try:
            await asyncio.gather(*(self._run_socket(shard) for shard in shards))
        finally:
            for state in self._sync.values():
                if state.task is not None:
                    state.task.cancel()

    async def _fetch_ws_url(self) -> str:
        """Request a public token and build the connect URL."""
        payload = await self.client.request_json("POST", "/api/v1/bullet-public")
        data = payload["data"]
        server = data["instanceServers"][0]
        return f"{server['endpoint']}?token={data['token']}&connectId={uuid.uuid4().hex}"

    async def _run_socket(self, shard: list[str]) -> None:
        async def on_open(ws: ResilientWebSocket) -> None:
            for symbol in shard:
                self.reset_symbol(symbol)
            self.set_state(VenueState.SYNCING, "websocket connected")

        async def on_message(message: str | bytes, recv_ns: int) -> None:
            await self.handle_message(ws, message, recv_ns, shard)

        ws = ResilientWebSocket(
            self.venue_id,
            self._fetch_ws_url,
            on_open=on_open,
            on_message=on_message,
            settings=WsSettings(
                ping_interval_s=None,
                ping_timeout_s=None,
                app_ping_interval_s=15.0,
                app_ping_payload={"id": "arbiter-ping", "type": "ping"},
                stall_timeout_s=40.0,
            ),
            now_ns=self.now_ns,
        )
        await ws.run()

    def reset_symbol(self, symbol: str) -> None:
        """Drop a book and its buffer so it resyncs from scratch."""
        state = self._sync[symbol]
        if state.task is not None:
            state.task.cancel()
            state.task = None
        state.buffer.clear()
        state.synced = False
        self._books[symbol].clear()

    async def subscribe(self, ws: ResilientWebSocket, shard: list[str]) -> None:
        """Subscribe to level2 for a shard, 100 symbols per request, then start snapshots."""
        for i in range(0, len(shard), SYMBOLS_PER_SUBSCRIBE):
            chunk = shard[i : i + SYMBOLS_PER_SUBSCRIBE]
            await ws.send(
                {
                    "id": uuid.uuid4().hex[:12],
                    "type": "subscribe",
                    "topic": "/market/level2:" + ",".join(chunk),
                    "privateChannel": False,
                    "response": True,
                }
            )
        for symbol in shard:
            self.start_snapshot(symbol)

    def start_snapshot(self, symbol: str) -> None:
        """Begin (or restart) the snapshot fetch for one symbol."""
        state = self._sync[symbol]
        if state.task is not None:
            state.task.cancel()
        state.task = asyncio.create_task(self._snapshot_task(symbol))

    async def _snapshot_task(self, symbol: str) -> None:
        """Fetch snapshots until one is not older than the buffered pushes."""
        while True:
            try:
                payload = await self.client.get_json("/api/v1/market/orderbook/level2_100", {"symbol": symbol})
                if self.apply_snapshot(symbol, payload["data"]):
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
        """Install the REST snapshot, then replay buffered pushes in order.

        Returns False, leaving the buffer untouched, when the snapshot is older
        than the first buffered push that is not already covered by it (the
        caller then fetches a fresh snapshot).
        """
        book = self._books[symbol]
        state = self._sync[symbol]
        snap_seq = int(data["sequence"])
        first_needed = next((p for p in state.buffer if int(p["sequenceEnd"]) > snap_seq), None)
        if first_needed is not None and int(first_needed["sequenceStart"]) > snap_seq + 1:
            return False
        ts = data.get("time")
        book.apply_snapshot(
            parse_decimal_pairs(data["bids"]),
            parse_decimal_pairs(data["asks"]),
            seq=snap_seq,
            exchange_ts_ns=int(ts) * NS_PER_MS if ts else None,
        )
        state.synced = True
        buffered, state.buffer = state.buffer, []
        recv_ns = self.now_ns()
        for push in buffered:
            if not state.synced:
                break
            self._apply_push(symbol, push)
        if state.synced:
            self._publish(symbol, recv_ns)
        return True

    async def handle_message(
        self, ws: ResilientWebSocket, message: str | bytes, recv_ns: int, shard: list[str]
    ) -> None:
        """Dispatch one raw WebSocket message."""
        try:
            msg = msgspec.json.decode(message)
        except msgspec.DecodeError:
            self.log.warning("bad_json")
            return
        kind = msg.get("type")
        if kind == "welcome":
            await self.subscribe(ws, shard)
        elif kind == "message" and msg.get("subject") == "trade.l2update":
            self.record_raw("level2", message, recv_ns)
            self.on_l2update(msg["data"], recv_ns)
        elif kind == "error":
            self.log.warning("ws_error", message=msg.get("data"))
        # ack, pong and other control messages need no handling.

    def on_l2update(self, data: dict[str, Any], recv_ns: int) -> None:
        """Buffer or apply one ``trade.l2update`` push."""
        state = self._sync.get(data["symbol"])
        if state is None:
            return
        symbol = data["symbol"]
        if not state.synced:
            if len(state.buffer) >= MAX_BUFFER:
                state.buffer.clear()
            state.buffer.append(data)
            return
        if self._apply_push(symbol, data) and state.synced:
            self._publish(symbol, recv_ns)

    def _apply_push(self, symbol: str, data: dict[str, Any]) -> bool:
        """Apply one push. Returns True if the book changed."""
        book = self._books[symbol]
        start, end = int(data["sequenceStart"]), int(data["sequenceEnd"])
        local = book.seq if book.seq is not None else -1
        if end <= local:
            return False  # already contained in the snapshot
        if start > local + 1:
            self.resync_count += 1
            self.log.warning("sequence_gap", symbol=symbol, local=local, start=start, resyncs=self.resync_count)
            self.set_state(VenueState.DEGRADED, f"sequence gap on {symbol}, resyncing")
            self.reset_symbol(symbol)
            self.start_snapshot(symbol)
            return False
        changes = data["changes"]
        t = data.get("time")
        book.apply_deltas(
            self._changes(changes.get("bids", ()), local),
            self._changes(changes.get("asks", ()), local),
            seq=end,
            exchange_ts_ns=int(t) * NS_PER_MS if t else None,
        )
        book.truncate(BOOK_CAP)
        return True

    @staticmethod
    def _changes(rows: Any, local_seq: int) -> list[tuple[Decimal, Decimal]]:
        """Parse ``[price, size, sequence]`` rows, skipping changes the snapshot already holds."""
        out: list[tuple[Decimal, Decimal]] = []
        for row in rows:
            if len(row) > 2 and int(row[2]) <= local_seq:
                continue
            out.append((Decimal(str(row[0])), Decimal(str(row[1]))))
        return out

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
