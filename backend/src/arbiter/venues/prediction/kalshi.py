"""Kalshi connector: public REST market data, polled.

Kalshi's WebSocket requires API-key authentication even for market data, so
this connector polls the unauthenticated REST endpoints with ``poll_forever``.

Discovery: ``GET /series?include_volume=true`` ranks series by traded volume,
then ``GET /markets?series_ticker=...&status=open`` lists the open markets of the
busiest series (combo/multivariate markets are excluded). Markets are ranked by
24-hour volume.

Each market yields two ``OUTCOME`` instruments, ``<ticker>:YES`` and
``<ticker>:NO``, both with ``event_key="kalshi:<market ticker>"``. Prices are
dollars per 1-dollar contract. Kalshi's book holds only bids for each side, so

* YES bids are the YES bids, YES asks are ``1 - NO bid``,
* NO bids are the NO bids, NO asks are ``1 - YES bid``.

A book where the two sides cross (``yes bid + no bid >= 1``) is never published.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from arbiter.core.enums import AssetClass, InstrumentKind
from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.core.models import Instrument
from arbiter.core.numeric import ONE, ZERO
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.base import VenueConnector
from arbiter.venues.prediction.polymarket import parse_iso_ns

BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
DEFAULT_SERIES_LIMIT = 60
DEFAULT_MAX_MARKETS = 300
MAX_PAGES_PER_SERIES = 3
POLL_CONCURRENCY = 5
RULES_TAG_CHARS = 300
DEFAULT_TICK = Decimal("0.01")
Levels = list[tuple[Decimal, Decimal]]


def _dec(value: object) -> Decimal:
    return Decimal(str(value))


def tick_size_of(raw: dict[str, Any]) -> Decimal:
    """Price step in the middle of the range (where most trading happens), default one cent."""
    half = Decimal("0.5")
    for rng in raw.get("price_ranges") or []:
        if _dec(rng["start"]) <= half < _dec(rng["end"]):
            return _dec(rng["step"])
    return DEFAULT_TICK


def parse_market(raw: dict[str, Any], venue: str = "kalshi") -> list[Instrument]:
    """Convert one Kalshi market to a YES and a NO instrument. Non-binary markets yield nothing."""
    ticker = raw.get("ticker")
    if not ticker or raw.get("market_type", "binary") != "binary":
        return []
    title = str(raw.get("title") or "").strip()
    sub = str(raw.get("yes_sub_title") or "").strip()
    name = f"{title} ({sub})" if sub and sub not in title else title
    tags: list[str] = []
    if raw.get("close_time"):
        tags.append(f"closes:{raw['close_time']}")
    if raw.get("event_ticker"):
        tags.append(f"event:{raw['event_ticker']}")
    rules = " ".join(str(raw.get("rules_primary") or "").split())
    if rules:
        tags.append(f"rules:{rules[:RULES_TAG_CHARS]}")
    expiry = parse_iso_ns(raw.get("close_time"))
    active = raw.get("status") in ("active", "open")
    tick = tick_size_of(raw)
    out: list[Instrument] = []
    for outcome in ("YES", "NO"):
        out.append(
            Instrument(
                venue=venue,
                symbol=f"{ticker}:{outcome}",
                kind=InstrumentKind.OUTCOME,
                asset_class=AssetClass.PREDICTION,
                base="OUTCOME",
                quote="USD",
                settle="USD",
                tick_size=tick,
                lot_size=ONE,
                min_qty=ONE,
                min_notional=ZERO,
                expiry_ns=expiry,
                event_key=f"{venue}:{ticker}",
                outcome_key=outcome,
                display_name=name,
                active=active,
                tags=tuple(tags),
            )
        )
    return out


def _valid(levels: Iterable[tuple[Decimal, Decimal]]) -> Levels:
    return [(p, s) for p, s in levels if ZERO < p < ONE and s > ZERO]


def parse_orderbook(payload: dict[str, Any]) -> tuple[Levels, Levels]:
    """Return ``(yes_bids, no_bids)`` in dollars from an orderbook response.

    Supports the current ``orderbook_fp`` form (dollar strings) and the legacy
    ``orderbook`` form (integer cents). Invalid levels (price outside 0..1
    exclusive, non-positive size) are dropped.
    """
    yes: Levels = []
    no: Levels = []
    if payload.get("orderbook_fp") is not None:
        fp = payload["orderbook_fp"]
        yes = [(_dec(p), _dec(s)) for p, s in fp.get("yes_dollars") or []]
        no = [(_dec(p), _dec(s)) for p, s in fp.get("no_dollars") or []]
    elif payload.get("orderbook") is not None:
        ob = payload["orderbook"]
        yes = [(_dec(p) / 100, _dec(s)) for p, s in ob.get("yes") or []]
        no = [(_dec(p) / 100, _dec(s)) for p, s in ob.get("no") or []]
    return _valid(yes), _valid(no)


def apply_orderbook(yes_book: L2Book, no_book: L2Book, yes_bids: Levels, no_bids: Levels, depth: int) -> None:
    """Fill the YES and NO books: each side's asks are the other side's bids priced at ``1 - p``."""
    yes_book.apply_snapshot(yes_bids, [(ONE - p, s) for p, s in no_bids])
    no_book.apply_snapshot(no_bids, [(ONE - p, s) for p, s in yes_bids])
    yes_book.truncate(depth)
    no_book.truncate(depth)


class KalshiConnector(VenueConnector):
    """Kalshi event contracts via public REST (no credentials)."""

    venue_id = "kalshi"
    asset_class = AssetClass.PREDICTION
    display_name = "Kalshi"
    docs_url = "https://docs.kalshi.com/"
    requires_credentials = False

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._volume: dict[str, float] = {}
        self._books: dict[str, tuple[L2Book, L2Book]] = {}
        self._rest = self.http(BASE_URL, rate=10, capacity=10)

    # -- reference data ----------------------------------------------------------

    async def load_instruments(self) -> list[Instrument]:
        """Find the busiest series, list their open markets and rank markets by 24h volume."""
        series_limit = int(self.config.options.get("series_limit", DEFAULT_SERIES_LIMIT))
        max_markets = int(self.config.options.get("max_markets", DEFAULT_MAX_MARKETS))
        big = self.http(BASE_URL, rate=2, timeout_s=90.0)
        payload = await big.get_json("series", {"include_volume": "true"})
        ranked = sorted(payload.get("series") or [], key=lambda s: float(s.get("volume_fp") or 0), reverse=True)
        raw_markets: list[dict[str, Any]] = []
        for series in ranked[:series_limit]:
            raw_markets.extend(await self._series_markets(str(series["ticker"])))
        raw_markets.sort(key=lambda m: float(m.get("volume_24h_fp") or 0), reverse=True)
        out: list[Instrument] = []
        self._volume = {}
        for raw in raw_markets[:max_markets]:
            insts = parse_market(raw, self.venue_id)
            for inst in insts:
                self._volume[inst.symbol] = float(raw.get("volume_24h_fp") or 0)
            out.extend(insts)
        return out

    async def _series_markets(self, series_ticker: str) -> list[dict[str, Any]]:
        markets: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(MAX_PAGES_PER_SERIES):
            params: dict[str, Any] = {
                "series_ticker": series_ticker,
                "status": "open",
                "mve_filter": "exclude",
                "limit": 1000,
            }
            if cursor:
                params["cursor"] = cursor
            page = await self._rest.get_json("markets", params)
            markets.extend(page.get("markets") or [])
            cursor = page.get("cursor") or ""
            if not cursor:
                break
        return markets

    def rank_key(self, instrument: Instrument) -> float:
        """24-hour contract volume of the market."""
        return self._volume.get(instrument.symbol, 0.0)

    # -- polling -----------------------------------------------------------------

    async def stream(self, instruments: list[Instrument]) -> None:
        """Poll the orderbook of every subscribed market and publish YES and NO books."""
        self._books = {}
        for inst in instruments:
            ticker = inst.symbol.rpartition(":")[0]
            if ticker not in self._books:
                self._books[ticker] = (
                    L2Book(self.venue_id, f"{ticker}:YES"),
                    L2Book(self.venue_id, f"{ticker}:NO"),
                )
        await self.poll_forever(self._poll_once)

    async def _poll_once(self) -> None:
        sem = asyncio.Semaphore(POLL_CONCURRENCY)

        async def one(ticker: str) -> None:
            async with sem:
                await self.poll_market(ticker)

        results = await asyncio.gather(*(one(t) for t in self._books), return_exceptions=True)
        for result in results:
            if isinstance(result, RateLimitedError):
                raise result
        failures = [r for r in results if isinstance(r, BaseException)]
        if failures and len(failures) == len(results):
            raise VenueError(self.venue_id, f"all {len(failures)} orderbook polls failed: {failures[0]}")
        for failure in failures:
            self.log.warning("kalshi_orderbook_failed", error=str(failure))

    async def poll_market(self, ticker: str) -> None:
        """Fetch one orderbook and publish the YES and NO books if they are valid."""
        payload = await self._rest.get_json(f"markets/{ticker}/orderbook", {"depth": min(self.config.depth, 100)})
        self.process_orderbook(ticker, payload, self.now_ns())

    def process_orderbook(self, ticker: str, payload: dict[str, Any], recv_ns: int) -> None:
        """Convert an orderbook response and publish both books (crossed or empty ones are skipped)."""
        pair = self._books.get(ticker)
        if pair is None:
            return
        yes_bids, no_bids = parse_orderbook(payload)
        apply_orderbook(pair[0], pair[1], yes_bids, no_bids, self.config.depth)
        for book in pair:
            if not self.publish_book(book, recv_ns) and not book.is_empty():
                self.log.warning("kalshi_book_crossed", symbol=book.symbol)
