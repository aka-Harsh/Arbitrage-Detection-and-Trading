"""MEXC spot connector (REST depth polling).

MEXC's spot WebSocket market data is Protocol Buffers only. Decoding it would
need the ``protobuf`` package, which is not a project dependency, so this
connector polls ``/api/v3/depth`` for the selected symbols with
:meth:`VenueConnector.poll_forever` instead. Every poll replaces the whole
book, so there is no incremental state to corrupt; a failed or crossed fetch
simply publishes nothing for that symbol. Latency is therefore the poll
interval (2 s by default), which strategies see through the usual freshness
checks.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

from arbiter.core.enums import AssetClass, InstrumentKind
from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.core.models import Instrument
from arbiter.mapping.assets import canonical_asset
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import ConnectorContext, VenueConnector, parse_decimal_pairs
from arbiter.venues.http import HttpClient

REST_URL = "https://api.mexc.com"
DEFAULT_POLL_INTERVAL_S = 2.0
ENABLED_STATUSES = frozenset({"1", "ENABLED"})
NS_PER_MS = 1_000_000


def _step(decimals: int) -> Decimal:
    """``10 ** -decimals`` as an exact Decimal."""
    return Decimal(1).scaleb(-decimals)


class MexcConnector(VenueConnector):
    """MEXC spot order books by REST polling."""

    venue_id = "mexc"
    asset_class = AssetClass.CRYPTO
    display_name = "MEXC"
    docs_url = "https://www.mexc.com/api-docs/spot-v3/market-data-endpoints"
    requires_credentials = False

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self._volumes: dict[str, float] = {}
        self._client: HttpClient | None = None
        self.poll_failures = 0

    @property
    def client(self) -> HttpClient:
        """Shared REST client (created on first use)."""
        if self._client is None:
            self._client = self.http(REST_URL, rate=15, capacity=15)
        return self._client

    # -- reference data ---------------------------------------------------------

    async def load_instruments(self) -> list[Instrument]:
        """Fetch ``exchangeInfo`` and 24h volumes from ``ticker/24hr``."""
        payload = await self.client.get_json("/api/v3/exchangeInfo")
        instruments = self.parse_exchange_info(payload)
        try:
            self._volumes = self.parse_tickers(await self.client.get_json("/api/v3/ticker/24hr", weight=5))
        except RateLimitedError:
            raise
        except VenueError as exc:
            self.log.warning("tickers_unavailable", error=str(exc))
        return instruments

    def parse_exchange_info(self, payload: dict[str, Any]) -> list[Instrument]:
        """Turn ``exchangeInfo`` into instruments."""
        out: list[Instrument] = []
        for row in payload["symbols"]:
            lot = Decimal(str(row.get("baseSizePrecision") or "0"))
            if lot <= 0:
                lot = _step(int(row.get("baseAssetPrecision", 8)))
            active = str(row.get("status")) in ENABLED_STATUSES and bool(row.get("isSpotTradingAllowed"))
            out.append(
                Instrument(
                    venue=self.venue_id,
                    symbol=row["symbol"],
                    kind=InstrumentKind.SPOT,
                    asset_class=AssetClass.CRYPTO,
                    base=canonical_asset(row["baseAsset"]),
                    quote=canonical_asset(row["quoteAsset"]),
                    tick_size=_step(int(row["quotePrecision"])),
                    lot_size=lot,
                    min_qty=lot,
                    min_notional=Decimal(str(row.get("quoteAmountPrecision") or "0")),
                    active=active,
                )
            )
        return out

    @staticmethod
    def parse_tickers(rows: list[dict[str, Any]]) -> dict[str, float]:
        """Map symbol to 24h quote volume."""
        return {r["symbol"]: float(r.get("quoteVolume") or 0) for r in rows}

    def rank_key(self, instrument: Instrument) -> float:
        """24h quote volume."""
        return self._volumes.get(instrument.symbol, 0.0)

    # -- polling ----------------------------------------------------------------

    async def stream(self, instruments: list[Instrument]) -> None:
        """Poll depth for every selected symbol forever."""
        books = {i.symbol: L2Book(self.venue_id, i.symbol) for i in instruments}

        async def poll_once() -> None:
            await self.poll_books(books)

        interval = self.config.poll_interval_s or DEFAULT_POLL_INTERVAL_S
        await self.poll_forever(poll_once, interval)

    async def poll_books(self, books: dict[str, L2Book]) -> None:
        """Fetch depth for all symbols and publish the valid ones.

        Raises when every symbol failed, so :meth:`poll_forever` marks the
        venue degraded and backs off.
        """
        results = await asyncio.gather(*(self._poll_symbol(b) for b in books.values()), return_exceptions=True)
        errors = [r for r in results if isinstance(r, BaseException)]
        for err in errors:
            if isinstance(err, RateLimitedError):
                raise err
            if isinstance(err, asyncio.CancelledError):
                raise err
        published = sum(1 for r in results if r is True)
        if errors:
            self.poll_failures += len(errors)
            self.log.warning("depth_poll_errors", failed=len(errors), total=len(results), first=str(errors[0]))
        if books and published == 0:
            raise VenueError(self.venue_id, f"no valid depth for any of {len(books)} symbols")

    async def _poll_symbol(self, book: L2Book) -> bool:
        payload = await self.client.get_json(
            "/api/v3/depth", {"symbol": book.symbol, "limit": self.config.depth}, weight=1
        )
        recv_ns = self.now_ns()
        return self.apply_depth(book, payload, recv_ns)

    def apply_depth(self, book: L2Book, payload: dict[str, Any], recv_ns: int) -> bool:
        """Replace the book with a REST depth response. Returns True if a valid book was published."""
        self.record_raw("depth", str(payload), recv_ns)
        ts = payload.get("timestamp")
        book.apply_snapshot(
            parse_decimal_pairs(payload.get("bids") or ()),
            parse_decimal_pairs(payload.get("asks") or ()),
            seq=int(payload["lastUpdateId"]) if payload.get("lastUpdateId") is not None else None,
            exchange_ts_ns=int(ts) * NS_PER_MS if ts else None,
        )
        if book.is_crossed():
            self.log.warning("crossed_book", symbol=book.symbol)
            return False
        return self.publish_book(book, recv_ns)
