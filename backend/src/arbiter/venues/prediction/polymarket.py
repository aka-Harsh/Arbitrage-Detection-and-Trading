"""Polymarket connector: Gamma REST for market discovery, CLOB WebSocket for books.

Every Gamma market has one CLOB token per outcome. Each token becomes one
``OUTCOME`` instrument whose ``symbol`` is the CLOB token id, with
``event_key="polymarket:<condition id>"`` and ``outcome_key`` ``YES``/``NO`` (or
the outcome label for markets that are not Yes/No). Prices are USDC per share
and already lie in 0..1, so no conversion is needed.

The ``market`` WebSocket channel sends a full ``book`` snapshot per token on
subscribe and then ``price_change`` events carrying the new absolute size at a
price (``0`` removes the level). A level change before the first snapshot is
ignored, and a book that becomes crossed forces a reconnect and fresh snapshot.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from arbiter.core.enums import AssetClass, InstrumentKind, Side, VenueState
from arbiter.core.errors import BookIntegrityError
from arbiter.core.models import Instrument
from arbiter.core.numeric import ZERO
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import VenueConnector
from arbiter.venues.ws import Message, ResilientWebSocket, WsSettings

GAMMA_URL = "https://gamma-api.polymarket.com"
WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
PAGE_SIZE = 100
DEFAULT_MAX_MARKETS = 300
ASSETS_PER_SOCKET = 200
MAX_BOOK_LEVELS = 300
RULES_TAG_CHARS = 300
NS_PER_S = 1_000_000_000
NS_PER_MS = 1_000_000


def _dec(value: object) -> Decimal:
    return Decimal(str(value))


def _json_list(value: Any) -> list[Any]:
    """Gamma encodes some arrays as JSON strings; accept both forms."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        decoded = json.loads(value)
        return decoded if isinstance(decoded, list) else []
    return list(value)


def parse_iso_ns(value: str | None) -> int | None:
    """Parse an ISO-8601 timestamp (``Z`` suffix allowed) to Unix nanoseconds, or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp()) * NS_PER_S


def normalise_outcome(label: str) -> str:
    """``Yes``/``No`` become ``YES``/``NO``; other labels (team names, ranges) are kept as given."""
    clean = label.strip()
    return clean.upper() if clean.lower() in ("yes", "no") else clean


def parse_market(raw: dict[str, Any], venue: str = "polymarket") -> list[Instrument]:
    """Convert one Gamma market to one instrument per outcome token. Malformed markets yield nothing."""
    condition_id = raw.get("conditionId")
    tokens = [str(t) for t in _json_list(raw.get("clobTokenIds"))]
    labels = [str(o) for o in _json_list(raw.get("outcomes"))]
    if not condition_id or len(tokens) < 2 or len(tokens) != len(labels):
        return []
    question = str(raw.get("question") or "").strip()
    end_date = raw.get("endDate") or ""
    tags: list[str] = []
    if end_date:
        tags.append(f"closes:{end_date}")
    source = str(raw.get("resolutionSource") or "").strip()
    if source:
        tags.append(f"resolution:{source}")
    rules = " ".join(str(raw.get("description") or "").split())
    if rules:
        tags.append(f"rules:{rules[:RULES_TAG_CHARS]}")
    if raw.get("negRisk"):
        tags.append("neg_risk")
    events = raw.get("events") or []
    if events and events[0].get("title"):
        tags.append(f"event:{events[0]['title']}")
    if raw.get("slug"):
        tags.append(f"slug:{raw['slug']}")
    tick = _dec(raw.get("orderPriceMinTickSize") or "0.01")
    min_size = _dec(raw.get("orderMinSize") or "5")
    active = (
        bool(raw.get("active", True))
        and not raw.get("closed", False)
        and bool(raw.get("enableOrderBook", True))
        and bool(raw.get("acceptingOrders", True))
    )
    expiry = parse_iso_ns(end_date)
    out: list[Instrument] = []
    for token, label in zip(tokens, labels, strict=True):
        out.append(
            Instrument(
                venue=venue,
                symbol=token,
                kind=InstrumentKind.OUTCOME,
                asset_class=AssetClass.PREDICTION,
                base="OUTCOME",
                quote="USDC",
                settle="USDC",
                tick_size=tick,
                lot_size=Decimal("0.01"),
                min_qty=min_size,
                min_notional=ZERO,
                expiry_ns=expiry,
                event_key=f"{venue}:{condition_id}",
                outcome_key=normalise_outcome(label),
                display_name=question,
                active=active,
                tags=tuple(tags),
            )
        )
    return out


class PolymarketConnector(VenueConnector):
    """Polymarket binary and multi-outcome markets (public data only)."""

    venue_id = "polymarket"
    asset_class = AssetClass.PREDICTION
    display_name = "Polymarket"
    docs_url = "https://docs.polymarket.com/"
    requires_credentials = False

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._volume: dict[str, float] = {}
        self._books: dict[str, L2Book] = {}
        self._synced: set[str] = set()

    # -- reference data ----------------------------------------------------------

    async def load_instruments(self) -> list[Instrument]:
        """Page through the most active Gamma markets (by 24h volume) and expand them to tokens."""
        http = self.http(GAMMA_URL, rate=5)
        limit = int(self.config.options.get("max_markets", DEFAULT_MAX_MARKETS))
        out: dict[str, Instrument] = {}
        self._volume = {}
        offset = 0
        markets_seen = 0
        while markets_seen < limit:
            page = await http.get_json(
                "markets",
                {
                    "active": "true",
                    "closed": "false",
                    "order": "volume24hr",
                    "ascending": "false",
                    "limit": PAGE_SIZE,
                    "offset": offset,
                },
            )
            if not page:
                break
            for raw in page:
                markets_seen += 1
                volume = float(raw.get("volume24hr") or raw.get("volumeNum") or 0)
                for inst in parse_market(raw, self.venue_id):
                    out[inst.symbol] = inst
                    self._volume[inst.symbol] = volume
            if len(page) < PAGE_SIZE:
                break
            offset += PAGE_SIZE
        return list(out.values())

    def rank_key(self, instrument: Instrument) -> float:
        """24-hour traded volume of the market the token belongs to."""
        return self._volume.get(instrument.symbol, 0.0)

    # -- streaming ---------------------------------------------------------------

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run one market WebSocket per shard of tokens until cancelled."""

        self._books = {i.symbol: L2Book(self.venue_id, i.symbol) for i in instruments}
        tokens = list(self._books)
        shards = [tokens[i : i + ASSETS_PER_SOCKET] for i in range(0, len(tokens), ASSETS_PER_SOCKET)]
        await asyncio.gather(*(self._run_shard(n, shard) for n, shard in enumerate(shards)))

    async def _run_shard(self, index: int, tokens: list[str]) -> None:
        async def on_open(ws: ResilientWebSocket) -> None:
            for token in tokens:
                self._books[token].clear()
                self._synced.discard(token)
            self.set_state(VenueState.SYNCING, f"shard {index}: subscribing {len(tokens)} tokens")
            await ws.send({"assets_ids": tokens, "type": "market"})

        async def on_message(message: Message, recv_ns: int) -> None:
            self.handle_message(message, recv_ns)

        ws = ResilientWebSocket(
            f"polymarket-{index}",
            WS_URL,
            on_open=on_open,
            on_message=on_message,
            settings=WsSettings(
                ping_interval_s=None,
                ping_timeout_s=None,
                stall_timeout_s=60.0,
                app_ping_interval_s=10.0,
                app_ping_payload="PING",
            ),
            now_ns=self.now_ns,
        )
        await ws.run()

    def handle_message(self, message: Message, recv_ns: int) -> None:
        """Handle one frame: a list of book snapshots, or a single event object."""
        text = message.decode() if isinstance(message, bytes) else message
        if not text or text in ("PONG", "PING"):
            return
        data = json.loads(text)
        events = data if isinstance(data, list) else [data]
        touched: dict[str, L2Book] = {}
        for event in events:
            if not isinstance(event, dict):
                continue
            kind = event.get("event_type")
            if kind == "price_change" or "price_changes" in event:
                self.record_raw("price_change", text, recv_ns)
                self._apply_price_changes(event, touched)
            elif kind == "book" or "bids" in event:
                self.record_raw("book", text, recv_ns)
                self._apply_book(event, touched)
        for book in touched.values():
            self._publish(book, recv_ns)

    def _apply_book(self, event: dict[str, Any], touched: dict[str, L2Book]) -> None:
        token = str(event["asset_id"])
        book = self._books.get(token)
        if book is None:
            return
        bids = [(_dec(level["price"]), _dec(level["size"])) for level in event.get("bids", [])]
        asks = [(_dec(level["price"]), _dec(level["size"])) for level in event.get("asks", [])]
        ts = int(event["timestamp"]) * NS_PER_MS if event.get("timestamp") else None
        book.apply_snapshot(bids, asks, None, ts)
        self._synced.add(token)
        touched[token] = book

    def _apply_price_changes(self, event: dict[str, Any], touched: dict[str, L2Book]) -> None:
        ts = int(event["timestamp"]) * NS_PER_MS if event.get("timestamp") else None
        for change in event.get("price_changes", []):
            token = str(change["asset_id"])
            book = self._books.get(token)
            if book is None or token not in self._synced:
                continue
            side = Side.BUY if str(change["side"]).upper() == "BUY" else Side.SELL
            book.set_level(side, _dec(change["price"]), _dec(change["size"]))
            if ts is not None:
                book.exchange_ts_ns = ts
            touched[token] = book

    def _publish(self, book: L2Book, recv_ns: int) -> None:
        book.truncate(MAX_BOOK_LEVELS)
        if book.is_crossed():
            self._synced.discard(book.symbol)
            self.set_state(VenueState.DEGRADED, f"{book.symbol}: crossed book, resyncing")
            raise BookIntegrityError(self.venue_id, f"crossed book for token {book.symbol}")
        if self.publish_book(book, recv_ns):
            self.mark_healthy()
