"""Hyperliquid connector: perpetuals from the public API (no credentials).

* Instruments and funding: ``POST /info`` with ``{"type": "metaAndAssetCtxs"}``.
  ``funding`` is the hourly rate, so ``FundingUpdate.interval_s`` is 3600 and
  ``next_funding_ns`` is the next top of the hour.
* Books: WebSocket ``l2Book`` subscription. Every message is a full snapshot
  (20 levels per side), so there is no sequence to track; each message replaces
  the book and a crossed snapshot is simply not published.
* Quote and settlement asset is ``USDC``. Assets named ``kPEPE`` style are
  quoted per 1000 units, which is expressed as ``contract_size=1000`` on base
  ``PEPE``.
"""

from __future__ import annotations

import asyncio
import json
import re
from decimal import Decimal
from typing import Any

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.models import FundingUpdate, Instrument
from arbiter.core.numeric import ONE
from arbiter.mapping.assets import canonical_asset
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import VenueConnector
from arbiter.venues.ws import Message, ResilientWebSocket, WsSettings

REST_URL = "https://api.hyperliquid.xyz"
WS_URL = "wss://api.hyperliquid.xyz/ws"
FUNDING_INTERVAL_S = 3600
NS_PER_S = 1_000_000_000
NS_PER_MS = 1_000_000
MAX_PRICE_DECIMALS = 6
MIN_NOTIONAL = Decimal("10")
DEFAULT_FUNDING_POLL_S = 30.0
_KILO = re.compile(r"^k[A-Z0-9]+$")


def _dec(value: object) -> Decimal:
    return Decimal(str(value))


def parse_universe(meta: dict[str, Any], venue: str = "hyperliquid") -> list[Instrument]:
    """Convert the ``universe`` of a ``meta`` response to instruments (delisted ones are inactive)."""
    out: list[Instrument] = []
    for entry in meta["universe"]:
        name = str(entry["name"])
        sz_decimals = int(entry["szDecimals"])
        kilo = _KILO.match(name) is not None
        base = canonical_asset(name[1:] if kilo else name)
        lot = Decimal(1).scaleb(-sz_decimals)
        out.append(
            Instrument(
                venue=venue,
                symbol=name,
                kind=InstrumentKind.PERPETUAL,
                asset_class=AssetClass.CRYPTO,
                base=base,
                quote="USDC",
                settle="USDC",
                tick_size=Decimal(1).scaleb(-max(0, MAX_PRICE_DECIMALS - sz_decimals)),
                lot_size=lot,
                min_qty=lot,
                min_notional=MIN_NOTIONAL,
                contract_size=Decimal(1000) if kilo else ONE,
                is_inverse=False,
                active=not entry.get("isDelisted", False),
                display_name=f"{name}-PERP",
            )
        )
    return out


def parse_levels(levels: list[dict[str, Any]]) -> list[tuple[Decimal, Decimal]]:
    """``[{"px": "...", "sz": "...", "n": 3}, ...]`` to ``(price, size)`` pairs."""
    return [(_dec(level["px"]), _dec(level["sz"])) for level in levels]


def next_funding_ns(now_ns: int) -> int:
    """Hyperliquid funding is paid every hour on the hour."""
    step = FUNDING_INTERVAL_S * NS_PER_S
    return (now_ns // step + 1) * step


class HyperliquidConnector(VenueConnector):
    """Hyperliquid perpetuals (public market data only)."""

    venue_id = "hyperliquid"
    asset_class = AssetClass.CRYPTO
    display_name = "Hyperliquid"
    docs_url = "https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api"
    requires_credentials = False

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._volume: dict[str, float] = {}
        self._books: dict[str, L2Book] = {}

    # -- reference data ----------------------------------------------------------

    async def _meta_and_ctxs(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        http = self.http(REST_URL, rate=5)
        payload = await http.request_json("POST", "info", json_body={"type": "metaAndAssetCtxs"})
        return payload[0], payload[1]

    async def load_instruments(self) -> list[Instrument]:
        """Fetch the perpetual universe and remember 24h notional volume for ranking."""
        meta, ctxs = await self._meta_and_ctxs()
        instruments = parse_universe(meta, self.venue_id)
        self._volume = {
            inst.symbol: float(ctx.get("dayNtlVlm") or 0) for inst, ctx in zip(instruments, ctxs, strict=False)
        }
        return instruments

    def rank_key(self, instrument: Instrument) -> float:
        """24-hour notional volume."""
        return self._volume.get(instrument.symbol, 0.0)

    # -- funding -----------------------------------------------------------------

    def funding_updates(
        self, symbols: set[str], meta: dict[str, Any], ctxs: list[dict[str, Any]], recv_ns: int
    ) -> list[FundingUpdate]:
        """Build funding updates for ``symbols`` from a ``metaAndAssetCtxs`` response."""
        out: list[FundingUpdate] = []
        for entry, ctx in zip(meta["universe"], ctxs, strict=False):
            name = str(entry["name"])
            if name not in symbols or ctx.get("funding") is None:
                continue
            out.append(
                FundingUpdate(
                    venue=self.venue_id,
                    symbol=name,
                    rate=_dec(ctx["funding"]),
                    interval_s=FUNDING_INTERVAL_S,
                    recv_ts_ns=recv_ns,
                    next_funding_ns=next_funding_ns(recv_ns),
                    mark_price=_dec(ctx["markPx"]) if ctx.get("markPx") is not None else None,
                    index_price=_dec(ctx["oraclePx"]) if ctx.get("oraclePx") is not None else None,
                )
            )
        return out

    async def _poll_funding(self) -> None:
        meta, ctxs = await self._meta_and_ctxs()
        recv_ns = self.now_ns()
        for update in self.funding_updates(set(self._books), meta, ctxs, recv_ns):
            self.publish_funding(update)

    # -- streaming ---------------------------------------------------------------

    async def stream(self, instruments: list[Instrument]) -> None:
        """Run the ``l2Book`` WebSocket and the funding poller until cancelled."""
        self._books = {i.symbol: L2Book(self.venue_id, i.symbol) for i in instruments}

        async def on_open(ws: ResilientWebSocket) -> None:
            for book in self._books.values():
                book.clear()
            self.set_state(VenueState.SYNCING, "subscribing")
            for symbol in self._books:
                await ws.send({"method": "subscribe", "subscription": {"type": "l2Book", "coin": symbol}})

        async def on_message(message: Message, recv_ns: int) -> None:
            self.handle_message(message, recv_ns)

        ws = ResilientWebSocket(
            "hyperliquid",
            WS_URL,
            on_open=on_open,
            on_message=on_message,
            settings=WsSettings(
                ping_interval_s=None,
                ping_timeout_s=None,
                stall_timeout_s=45.0,
                app_ping_interval_s=20.0,
                app_ping_payload={"method": "ping"},
            ),
            now_ns=self.now_ns,
        )
        interval = self.config.poll_interval_s or DEFAULT_FUNDING_POLL_S
        await asyncio.gather(ws.run(), self.poll_forever(self._poll_funding, interval))

    def handle_message(self, message: Message, recv_ns: int) -> None:
        """Handle one WebSocket message; only ``l2Book`` snapshots change state."""
        data = json.loads(message)
        if not isinstance(data, dict) or data.get("channel") != "l2Book":
            return
        self.record_raw("l2Book", message, recv_ns)
        body = data["data"]
        book = self._books.get(str(body["coin"]))
        if book is None:
            return
        bids, asks = body["levels"]
        book.apply_snapshot(
            parse_levels(bids),
            parse_levels(asks),
            None,
            int(body["time"]) * NS_PER_MS if body.get("time") is not None else None,
        )
        book.truncate(self.config.depth)
        if self.publish_book(book, recv_ns):
            self.mark_healthy()
        else:
            self.log.warning("hyperliquid_book_rejected", symbol=book.symbol, empty=book.is_empty())
