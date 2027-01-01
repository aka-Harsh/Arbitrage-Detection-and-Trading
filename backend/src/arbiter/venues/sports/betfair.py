"""Betfair Exchange connector (betting API, REST/JSON, ``listMarketBook`` polling).

Docs: https://betfair-developer-docs.atlassian.net/wiki/spaces/1smk3cen4v3lu3yomq5qye0ni/overview

Credentials come from the environment: the application key from the variable
named by ``api_key_env`` (``BETFAIR_APP_KEY``) and a session token from
``BETFAIR_SESSION_TOKEN`` (override the name with option ``session_token_env``).
Obtaining and renewing the session token (certificate or interactive login) is
outside this connector; when it expires the connector reports ``FAILED`` and
stops, asking for a new token.

Outcome pricing, per runner of a MATCH_ODDS market:

* **Back** offers (``availableToBack``) are what you can buy at: asks at
  ``1 / odds``, sized in payout units ``stake * odds``.
* **Lay** offers (``availableToLay``) are what you can sell at: bids at
  ``1 / odds`` with the same sizing.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

from arbiter.config.loader import secret
from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.errors import CredentialsMissingError, RateLimitedError, VenueError
from arbiter.core.models import BookUpdate, Instrument, PriceLevel
from arbiter.core.numeric import ONE, ZERO
from arbiter.venues.base import ConnectorContext, VenueConnector

BETTING_URL = "https://api.betfair.com/exchange/betting/rest/v1.0"
NS_PER_S = 1_000_000_000
BOOK_CHUNK = 25
"""Markets per ``listMarketBook`` call. EX_BEST_OFFERS weighs 5 points and a request may carry 200."""
SESSION_ERRORS = ("INVALID_SESSION_INFORMATION", "NO_SESSION", "NO_APP_KEY", "INVALID_APP_KEY")


def parse_time_ns(text: str) -> int:
    """Parse an ISO 8601 UTC timestamp such as ``2024-05-01T14:00:00.000Z`` to Unix ns."""
    return int(datetime.fromisoformat(text).timestamp()) * NS_PER_S


def runner_outcome_key(name: str) -> str:
    """Normalised outcome name: ``DRAW`` for Betfair's "The Draw", otherwise the runner name."""
    clean = name.strip()
    return "DRAW" if clean.lower() in ("the draw", "draw") else clean


def parse_catalogue(venue: str, items: list[dict[str, Any]], *, currency: str) -> list[Instrument]:
    """Turn ``listMarketCatalogue`` rows (with EVENT, RUNNER_DESCRIPTION, MARKET_START_TIME) into instruments."""
    instruments: list[Instrument] = []
    for market in items:
        try:
            market_id = str(market["marketId"])
            start = str(market["marketStartTime"])
            start_ns = parse_time_ns(start)
        except (KeyError, ValueError):
            continue
        event = market.get("event") or {}
        title = str(event.get("name") or market.get("marketName") or market_id)
        tags = [f"starts:{start}", f"closes:{start}", f"market:{market.get('marketName', '')}"]
        if event.get("countryCode"):
            tags.append(f"country:{event['countryCode']}")
        seen: set[str] = set()
        for runner in market.get("runners", []):
            name = str(runner.get("runnerName", "")).strip()
            key = runner_outcome_key(name)
            if "selectionId" not in runner or not name or key in seen:
                continue
            seen.add(key)
            instruments.append(
                Instrument(
                    venue=venue,
                    symbol=f"{market_id}:{runner['selectionId']}",
                    kind=InstrumentKind.OUTCOME,
                    asset_class=AssetClass.SPORTS,
                    base="OUTCOME",
                    quote=currency,
                    tick_size=ZERO,
                    lot_size=Decimal("0.01"),
                    min_notional=Decimal("2"),
                    expiry_ns=start_ns,
                    event_key=f"betfair:{market_id}",
                    outcome_key=key,
                    display_name=f"{title} - {name}",
                    tags=tuple(tags),
                )
            )
    return instruments


def _levels(offers: Any, depth: int) -> tuple[PriceLevel, ...]:
    """Convert ``[{"price": odds, "size": stake}, ...]`` into ``(1/odds, stake*odds)`` levels, best first.

    ``stake * odds`` is the payout the offer covers, which is the book's size unit.
    """
    levels: list[PriceLevel] = []
    for offer in offers or []:
        try:
            odds, stake = Decimal(str(offer["price"])), Decimal(str(offer["size"]))
        except (KeyError, InvalidOperation, TypeError):
            continue
        if odds.is_finite() and stake.is_finite() and odds > ONE and stake > ZERO:
            levels.append((ONE / odds, stake * odds))
    return tuple(levels[:depth])


def parse_market_books(
    venue: str,
    books: list[dict[str, Any]],
    runner_symbols: dict[str, str],
    *,
    recv_ts_ns: int,
    depth: int = 3,
) -> tuple[list[BookUpdate], list[str]]:
    """Convert ``listMarketBook`` rows into books.

    ``runner_symbols`` maps ``"<marketId>:<selectionId>"`` to the instrument
    symbol (the same string, for known runners). Markets that are suspended,
    closed or in play yield *empty* books, so downstream consumers drop old
    prices. Markets with delayed data (a delayed app key) yield no book and
    are listed in the second return value.
    """
    updates: list[BookUpdate] = []
    delayed: list[str] = []
    for market in books:
        market_id = str(market.get("marketId"))
        if market.get("isMarketDataDelayed"):
            delayed.append(market_id)
            continue
        live = market.get("status") == "OPEN" and not market.get("inplay")
        for runner in market.get("runners", []):
            symbol = runner_symbols.get(f"{market_id}:{runner.get('selectionId')}")
            if symbol is None:
                continue
            asks: tuple[PriceLevel, ...] = ()
            bids: tuple[PriceLevel, ...] = ()
            if live and runner.get("status") == "ACTIVE":
                ex = runner.get("ex") or {}
                asks = _levels(ex.get("availableToBack"), depth)
                bids = _levels(ex.get("availableToLay"), depth)
                if asks and bids and bids[0][0] >= asks[0][0]:
                    continue  # crossed: never publish
            updates.append(BookUpdate(venue=venue, symbol=symbol, bids=bids, asks=asks, recv_ts_ns=recv_ts_ns))
    return updates, delayed


class BetfairConnector(VenueConnector):
    """Betfair Exchange football match odds."""

    venue_id: ClassVar[str] = "betfair"
    asset_class: ClassVar[AssetClass] = AssetClass.SPORTS
    display_name: ClassVar[str] = "Betfair Exchange"
    docs_url: ClassVar[str] = (
        "https://betfair-developer-docs.atlassian.net/wiki/spaces/1smk3cen4v3lu3yomq5qye0ni/overview"
    )
    requires_credentials: ClassVar[bool] = True

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self._next_refresh_ns = 0

    # -- credentials -------------------------------------------------------------

    @property
    def session_token(self) -> str | None:
        return secret(str(self.config.options.get("session_token_env", "BETFAIR_SESSION_TOKEN")))

    def has_credentials(self) -> bool:
        return self.credential("key") is not None and self.session_token is not None

    def _headers(self) -> dict[str, str]:
        return {
            "X-Application": self.credential("key") or "",
            "X-Authentication": self.session_token or "",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def call(self, operation: str, body: dict[str, Any]) -> Any:
        """POST one betting API operation, translating session and throttling errors."""
        http = self.http(str(self.config.options.get("base_url", BETTING_URL)), rate=2, capacity=4)
        try:
            return await http.request_json("POST", f"{operation}/", json_body=body, headers=self._headers())
        except RateLimitedError:
            raise
        except VenueError as exc:
            text = str(exc)
            if any(code in text for code in SESSION_ERRORS):
                self.set_state(
                    VenueState.FAILED, "session token or app key rejected; set a fresh BETFAIR_SESSION_TOKEN"
                )
                raise CredentialsMissingError(self.venue_id, "session token or app key rejected") from exc
            if "TOO_MANY_REQUESTS" in text or "TEMPORARY_BAN" in text:
                raise RateLimitedError(self.venue_id, 60.0) from exc
            raise

    # -- instruments -------------------------------------------------------------

    async def load_instruments(self) -> list[Instrument]:
        """List upcoming (not in-play) match-odds markets with their runners."""
        options = self.config.options
        from_time = datetime.fromtimestamp(self.now_ns() // NS_PER_S, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {
            "filter": {
                "eventTypeIds": [str(e) for e in options.get("event_type_ids", ["1"])],
                "marketTypeCodes": [str(options.get("market_type", "MATCH_ODDS"))],
                "inPlayOnly": False,
                "marketStartTime": {"from": from_time},
            },
            "marketProjection": ["EVENT", "RUNNER_DESCRIPTION", "MARKET_START_TIME"],
            "sort": "FIRST_TO_START",
            "maxResults": str(options.get("max_markets", 100)),
        }
        items = await self.call("listMarketCatalogue", body)
        currency = str(options.get("currency", "GBP")).upper()
        instruments = parse_catalogue(self.venue_id, items, currency=currency)
        self._next_refresh_ns = self.now_ns() + int(float(options.get("catalogue_refresh_s", 1800)) * NS_PER_S)
        return instruments

    def rank_key(self, instrument: Instrument) -> float:
        """Earliest kick-off first."""
        return -float(instrument.expiry_ns or 0)

    def select_instruments(self, instruments: Any) -> list[Instrument]:
        """Select whole markets (never a partial runner set) up to ``max_symbols`` instruments."""
        if self.config.symbols:
            return super().select_instruments(instruments)
        by_market: dict[str, list[Instrument]] = {}
        for instrument in instruments:
            if instrument.active:
                by_market.setdefault(str(instrument.event_key), []).append(instrument)
        chosen: list[Instrument] = []
        for runners in sorted(by_market.values(), key=lambda r: self.rank_key(r[0]), reverse=True):
            if len(chosen) + len(runners) > self.config.max_symbols:
                break
            chosen += runners
        return chosen

    # -- polling -----------------------------------------------------------------

    async def stream(self, instruments: list[Instrument]) -> None:
        """Poll ``listMarketBook`` forever, refreshing the market list periodically."""
        failures = 0
        subscribed = instruments
        while True:
            try:
                if self.now_ns() >= self._next_refresh_ns:
                    fresh = await self.load_instruments()
                    self.instruments = {i.symbol: i for i in fresh}
                    self.publish_instruments(fresh)
                    subscribed = self.subscribed = self.select_instruments(fresh)
                await self.poll_once(subscribed)
                failures = 0
            except (RateLimitedError, CredentialsMissingError):
                raise
            except VenueError as exc:
                failures += 1
                self.log.warning("poll_failed", error=str(exc), failures=failures)
                self.set_state(VenueState.DEGRADED, f"poll failed: {exc}")
            interval = self.config.poll_interval_s or 5.0
            await self.ctx.clock.sleep(interval * min(8, 2 ** max(0, failures - 1)))

    async def poll_once(self, instruments: list[Instrument]) -> None:
        """Fetch best offers for every subscribed market and publish the books."""
        symbols = {i.symbol: i.symbol for i in instruments}
        market_ids = list(dict.fromkeys(s.split(":", 1)[0] for s in symbols))
        any_delayed = False
        for start in range(0, len(market_ids), BOOK_CHUNK):
            body = {
                "marketIds": market_ids[start : start + BOOK_CHUNK],
                "priceProjection": {
                    "priceData": ["EX_BEST_OFFERS"],
                    "exBestOfferOverRides": {"bestPricesDepth": min(self.config.depth, 3)},
                },
                "matchProjection": "NO_ROLLUP",
            }
            rows = await self.call("listMarketBook", body)
            recv = self.now_ns()
            updates, delayed = parse_market_books(self.venue_id, rows, symbols, recv_ts_ns=recv)
            any_delayed = any_delayed or bool(delayed)
            for update in updates:
                self.publish_book_update(update)
        if any_delayed:
            self.set_state(VenueState.DEGRADED, "delayed market data (app key without live access)")
        else:
            self.mark_healthy()
