"""The Odds API connector (REST v4, decimal odds, ``h2h`` market).

Docs: https://the-odds-api.com/liveapi/guides/v4/

``GET /v4/sports/{sport}/odds`` returns events with every bookmaker's prices.
Each bookmaker becomes its own venue id ``theoddsapi.<bookmaker_key>``, so a
strategy sees, say, Pinnacle and Unibet as separate venues. One outcome is one
instrument; its book holds a single ask at ``1 / decimal_odds`` (the cost of a
unit of payout) and no bids, because a bookmaker only sells bets.

Quota: every response reports ``x-requests-remaining``. The poller slows down
when it runs low and stops when it is exhausted.
"""

from __future__ import annotations

import contextlib
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

import aiohttp
import msgspec

from arbiter.core.enums import AssetClass, InstrumentKind, VenueState
from arbiter.core.errors import RateLimitedError, VenueError
from arbiter.core.events import Topic
from arbiter.core.models import BookUpdate, Instrument, InstrumentUpdate
from arbiter.core.numeric import ONE
from arbiter.venues.base import ConnectorContext, VenueConnector

BASE_URL = "https://api.the-odds-api.com"
NS_PER_S = 1_000_000_000
DEFAULT_MAX_STAKE = Decimal(100)
QUOTA_LOW = 100
QUOTA_CRITICAL = 20


def parse_time_ns(text: str) -> int:
    """Parse an ISO 8601 UTC timestamp such as ``2021-09-10T00:20:00Z`` to Unix ns."""
    return int(datetime.fromisoformat(text).timestamp()) * NS_PER_S


def outcome_key(name: str) -> str:
    """Normalised outcome: team name as given, or ``DRAW`` for the draw outcome."""
    return "DRAW" if name.strip().lower() == "draw" else name.strip()


def odds_to_price(odds: object) -> Decimal | None:
    """Cost of one unit of payout for decimal ``odds``, or ``None`` if the odds are unusable.

    Decimal odds must exceed 1. ``2.5`` becomes ``0.4``.
    """
    try:
        d = Decimal(str(odds))
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= ONE:
        return None
    return ONE / d


def bookmaker_venue(key: str) -> str:
    """Venue id for one bookmaker, for example ``theoddsapi.pinnacle``."""
    return f"theoddsapi.{key}"


def parse_events(
    events: list[dict[str, Any]], *, now_ns: int, max_stake: Decimal
) -> tuple[list[Instrument], list[BookUpdate]]:
    """Turn one ``/odds`` response into instruments and one-ask books.

    Skips events that already started (prices would be in-play and stale),
    non-``h2h`` markets, and outcomes with unusable odds. The ask size is the
    payout bought by ``max_stake``: ``max_stake * odds`` units at ``1 / odds``
    each, so filling the book never costs more than ``max_stake``.
    """
    instruments: list[Instrument] = []
    books: list[BookUpdate] = []
    for event in events:
        try:
            event_id = str(event["id"])
            commence = str(event["commence_time"])
            start_ns = parse_time_ns(commence)
        except (KeyError, ValueError):
            continue
        if start_ns <= now_ns:
            continue
        home, away = event.get("home_team"), event.get("away_team")
        title = f"{home} vs {away}" if home and away else event_id
        for bookmaker in event.get("bookmakers", []):
            venue = bookmaker_venue(str(bookmaker["key"]))
            for market in bookmaker.get("markets", []):
                if market.get("key") != "h2h":
                    continue
                try:
                    updated_ns = parse_time_ns(str(market["last_update"]))
                except (KeyError, ValueError):
                    updated_ns = None
                seen: set[str] = set()
                for outcome in market.get("outcomes", []):
                    name = str(outcome.get("name", "")).strip()
                    price = odds_to_price(outcome.get("price"))
                    key = outcome_key(name)
                    if not name or price is None or key in seen:
                        continue
                    seen.add(key)
                    symbol = f"{event_id}:{key}"
                    instruments.append(
                        Instrument(
                            venue=venue,
                            symbol=symbol,
                            kind=InstrumentKind.OUTCOME,
                            asset_class=AssetClass.SPORTS,
                            base="OUTCOME",
                            quote="USD",
                            lot_size=Decimal("0.01"),
                            event_key=f"theoddsapi:{event_id}",
                            outcome_key=key,
                            display_name=f"{title} - {name} ({bookmaker.get('title', bookmaker['key'])})",
                            tags=(
                                f"starts:{commence}",
                                f"closes:{commence}",
                                f"sport:{event.get('sport_key', '')}",
                                f"home:{home}",
                                f"away:{away}",
                            ),
                        )
                    )
                    books.append(
                        BookUpdate(
                            venue=venue,
                            symbol=symbol,
                            bids=(),
                            asks=((price, max_stake / price),),
                            recv_ts_ns=now_ns,
                            exchange_ts_ns=updated_ns,
                        )
                    )
    return instruments, books


class TheOddsApiConnector(VenueConnector):
    """Sports odds from many bookmakers via The Odds API."""

    venue_id: ClassVar[str] = "theoddsapi"
    asset_class: ClassVar[AssetClass] = AssetClass.SPORTS
    display_name: ClassVar[str] = "The Odds API"
    docs_url: ClassVar[str] = "https://the-odds-api.com/liveapi/guides/v4/"
    requires_credentials: ClassVar[bool] = True

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self.quota_remaining: int | None = None
        self.quota_used: int | None = None
        self._session: aiohttp.ClientSession | None = None
        self._by_venue: dict[str, tuple[Instrument, ...]] = {}

    # -- configuration -----------------------------------------------------------

    @property
    def max_stake(self) -> Decimal:
        return Decimal(str(self.config.options.get("max_stake", DEFAULT_MAX_STAKE)))

    @property
    def sports(self) -> list[str]:
        return [str(s) for s in self.config.options.get("sports", [])]

    def _params(self) -> dict[str, str]:
        options = self.config.options
        return {
            "apiKey": self.credential("key") or "",
            "regions": str(options.get("regions", "uk,eu")),
            "markets": "h2h",
            "oddsFormat": "decimal",
            "dateFormat": "iso",
        }

    # -- HTTP --------------------------------------------------------------------

    async def fetch(self, path: str, params: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        """GET ``path`` and return ``(status, headers, body)``. Overridable in tests.

        ``HttpClient`` hides response headers, and the quota lives in headers.
        """
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        async with self._session.get(f"{BASE_URL}{path}", params=params) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, await resp.read()

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        await super().close()

    def _track_quota(self, headers: dict[str, str]) -> None:
        for header, attr in (("x-requests-remaining", "quota_remaining"), ("x-requests-used", "quota_used")):
            with contextlib.suppress(KeyError, ValueError):
                setattr(self, attr, int(float(headers[header])))

    async def fetch_sport(self, sport: str) -> list[dict[str, Any]]:
        """Fetch odds for one sport. Returns an empty list when the sport has no active events."""
        status, headers, body = await self.fetch(f"/v4/sports/{sport}/odds", self._params())
        self._track_quota(headers)
        if status == 429:
            raise RateLimitedError(self.venue_id, float(headers.get("retry-after", 60)))
        if status in (401, 403):
            raise VenueError(self.venue_id, f"HTTP {status}: API key rejected or quota exhausted")
        if status == 404:
            self.log.warning("unknown_sport", sport=sport)
            return []
        if status >= 400:
            raise VenueError(self.venue_id, f"HTTP {status} for sport {sport}: {body[:200].decode(errors='replace')}")
        data = msgspec.json.decode(body)
        if not isinstance(data, list):
            raise VenueError(self.venue_id, f"unexpected response shape for {sport}")
        return data

    async def _snapshot(self) -> tuple[list[Instrument], list[BookUpdate]]:
        instruments: list[Instrument] = []
        books: list[BookUpdate] = []
        now = self.now_ns()
        for sport in self.sports:
            events = await self.fetch_sport(sport)
            i, b = parse_events(events, now_ns=now, max_stake=self.max_stake)
            instruments += i
            books += b
        return instruments, books

    # -- connector interface -----------------------------------------------------

    async def load_instruments(self) -> list[Instrument]:
        """Fetch the odds once to discover events and bookmakers.

        Also publishes an ``InstrumentUpdate`` per bookmaker venue, which is
        where consumers should look. The base class additionally publishes the
        combined list under ``theoddsapi``.
        """
        instruments, _ = await self._snapshot()
        self._publish_by_bookmaker(instruments)
        return instruments

    def _publish_by_bookmaker(self, instruments: list[Instrument]) -> None:
        """Publish an ``InstrumentUpdate`` for every bookmaker whose instrument list changed."""
        grouped: dict[str, list[Instrument]] = {v: [] for v in self._by_venue}
        for instrument in instruments:
            grouped.setdefault(instrument.venue, []).append(instrument)
        for venue, items in grouped.items():
            current = tuple(items)
            if self._by_venue.get(venue) == current:
                continue
            self.ctx.bus.publish(
                Topic.INSTRUMENTS, InstrumentUpdate(venue=venue, instruments=current, ts_ns=self.now_ns())
            )
            if current:
                self._by_venue[venue] = current
            else:
                self._by_venue.pop(venue, None)

    async def stream(self, instruments: list[Instrument]) -> None:
        """Poll the odds on a schedule that backs off as the quota shrinks."""
        failures = 0
        while True:
            try:
                await self.poll_once()
                failures = 0
                if self.quota_remaining == 0:
                    self.set_state(VenueState.RATE_LIMITED, "API quota exhausted")
                else:
                    self.mark_healthy()
            except RateLimitedError:
                raise
            except (aiohttp.ClientError, TimeoutError, VenueError, msgspec.DecodeError) as exc:
                failures += 1
                self.log.warning("poll_failed", error=str(exc), failures=failures)
                self.set_state(VenueState.DEGRADED, f"poll failed: {exc}")
            await self.ctx.clock.sleep(self.next_interval_s() * min(8, 2 ** max(0, failures - 1)))

    async def poll_once(self) -> None:
        """Fetch every configured sport and publish one book per outcome and bookmaker."""
        instruments, books = await self._snapshot()
        self.instruments = {i.key: i for i in instruments}
        self._publish_by_bookmaker(instruments)
        for book in books:
            self.publish_book_update(book)

    def next_interval_s(self) -> float:
        """Poll interval from config, stretched when the remaining quota is low."""
        base = self.config.poll_interval_s or 300.0
        remaining = self.quota_remaining
        if remaining is None:
            return base
        if remaining <= 0:
            return 3600.0
        if remaining < QUOTA_CRITICAL:
            return base * 20
        if remaining < QUOTA_LOW:
            return base * 4
        return base
