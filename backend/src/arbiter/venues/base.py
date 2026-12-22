"""Base class for venue connectors.

A connector turns one venue's API into normalised events on the bus:

* ``InstrumentUpdate`` with every instrument and its trading rules,
* ``BookUpdate`` for each subscribed instrument after every validated change,
* ``FundingUpdate`` for perpetual contracts,
* ``VenueStatusUpdate`` whenever its health changes.

Subclasses implement :meth:`load_instruments` and :meth:`stream`. Everything
else (state reporting, instrument selection, retries around the whole
lifecycle, publishing helpers) lives here so all venues behave the same.

Read ``docs/guides/adding-a-venue.md`` before writing a connector.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import ClassVar

import structlog

from arbiter.bus.bus import EventBus
from arbiter.config.loader import secret
from arbiter.config.schema import VenueConfig
from arbiter.core.clock import Clock
from arbiter.core.enums import AssetClass, VenueState
from arbiter.core.errors import CredentialsMissingError, RateLimitedError
from arbiter.core.events import Topic
from arbiter.core.models import (
    BookUpdate,
    FundingUpdate,
    Instrument,
    InstrumentUpdate,
    TradeTick,
    VenueStatusUpdate,
)
from arbiter.marketdata.l2book import L2Book
from arbiter.venues.http import HttpClient
from arbiter.venues.ratelimit import TokenBucket

RawSink = Callable[[str, str, str | bytes, int], None]
"""(venue, channel, payload, recv_ts_ns) -> None. Used to record raw messages."""


@dataclass
class ConnectorContext:
    bus: EventBus
    clock: Clock
    config: VenueConfig
    raw_sink: RawSink | None = None
    http_clients: list[HttpClient] = field(default_factory=list)


class VenueConnector(ABC):
    venue_id: ClassVar[str]
    asset_class: ClassVar[AssetClass]
    display_name: ClassVar[str] = ""
    requires_credentials: ClassVar[bool] = False
    docs_url: ClassVar[str] = ""

    def __init__(self, ctx: ConnectorContext) -> None:
        self.ctx = ctx
        self.config = ctx.config
        self.log = structlog.get_logger(f"arbiter.venues.{self.venue_id}").bind(venue=self.venue_id)
        self.state = VenueState.STARTING
        self.instruments: dict[str, Instrument] = {}
        self.subscribed: list[Instrument] = []

    # -- to implement ------------------------------------------------------------

    @abstractmethod
    async def load_instruments(self) -> list[Instrument]:
        """Fetch every instrument with its trading rules. Called at start and on refresh."""

    @abstractmethod
    async def stream(self, instruments: list[Instrument]) -> None:
        """Run the live feed for ``instruments`` forever.

        Must keep books valid: resync on sequence gaps or checksum failures,
        never publish a crossed or partially synced book, and call
        :meth:`set_state` as health changes. Use ``ResilientWebSocket`` for
        streaming venues or :meth:`poll_forever` for REST-only sources.
        """

    def rank_key(self, instrument: Instrument) -> float:
        """Higher means more interesting for automatic selection. Override with volume if known."""
        return 0.0

    # -- lifecycle ---------------------------------------------------------------

    async def run(self) -> None:
        """Full lifecycle with retries. Cancel the task to stop."""
        if self.requires_credentials and not self.has_credentials():
            self.set_state(VenueState.DISABLED, "API credentials not configured")
            raise CredentialsMissingError(self.venue_id, "missing API credentials")
        attempt = 0
        while True:
            try:
                self.set_state(VenueState.CONNECTING, "loading instruments")
                instruments = await self.load_instruments()
                self.instruments = {i.symbol: i for i in instruments}
                self.publish_instruments(instruments)
                self.subscribed = self.select_instruments(instruments)
                if not self.subscribed:
                    self.set_state(VenueState.DEGRADED, "no instruments matched the configuration")
                self.log.info("subscribing", count=len(self.subscribed))
                self.set_state(VenueState.SYNCING, f"{len(self.subscribed)} instruments")
                attempt = 0
                await self.stream(self.subscribed)
            except asyncio.CancelledError:
                self.set_state(VenueState.DISCONNECTED, "stopped")
                raise
            except RateLimitedError as exc:
                self.set_state(VenueState.RATE_LIMITED, str(exc))
                await self.ctx.clock.sleep(exc.retry_after_s or 60.0)
            except CredentialsMissingError:
                raise
            except Exception as exc:
                attempt += 1
                self.log.exception("connector_failed", attempt=attempt)
                self.set_state(VenueState.FAILED, f"{type(exc).__name__}: {exc}")
                await self.ctx.clock.sleep(min(300.0, 5.0 * 2 ** min(attempt, 6)))

    async def close(self) -> None:
        for client in self.ctx.http_clients:
            await client.close()

    # -- helpers for subclasses ------------------------------------------------

    def select_instruments(self, instruments: Iterable[Instrument]) -> list[Instrument]:
        """Pick instruments from config: explicit symbols, else filter and rank."""
        active = [i for i in instruments if i.active]
        if self.config.symbols:
            wanted = set(self.config.symbols)
            return [i for i in active if i.symbol in wanted]
        quotes = {q.upper() for q in self.config.quotes}
        kinds = {k.lower() for k in self.config.kinds}
        candidates = [
            i for i in active if (not quotes or i.quote in quotes or i.base == "OUTCOME") and i.kind.value in kinds
        ]
        candidates.sort(key=self.rank_key, reverse=True)
        return candidates[: self.config.max_symbols]

    def http(self, base_url: str, *, rate: float = 5, capacity: float | None = None, **kw: object) -> HttpClient:
        client = HttpClient(
            self.venue_id,
            base_url,
            limiter=TokenBucket(rate, capacity),
            **kw,  # type: ignore[arg-type]
        )
        self.ctx.http_clients.append(client)
        return client

    def has_credentials(self) -> bool:
        return secret(self.config.api_key_env) is not None

    def credential(self, which: str = "key") -> str | None:
        env = self.config.api_key_env if which == "key" else self.config.api_secret_env
        return secret(env)

    def now_ns(self) -> int:
        return self.ctx.clock.now_ns()

    def set_state(self, state: VenueState, reason: str | None = None) -> None:
        if state is self.state and reason is None:
            return
        self.state = state
        self.ctx.bus.publish(
            Topic.VENUE_STATUS,
            VenueStatusUpdate(venue=self.venue_id, state=state, ts_ns=self.now_ns(), reason=reason),
        )

    def mark_healthy(self) -> None:
        """Call once data is flowing. Cheap to call repeatedly."""
        if self.state is not VenueState.HEALTHY:
            self.set_state(VenueState.HEALTHY, None)

    def record_raw(self, channel: str, payload: str | bytes, recv_ts_ns: int) -> None:
        if self.ctx.raw_sink is not None:
            self.ctx.raw_sink(self.venue_id, channel, payload, recv_ts_ns)

    def publish_instruments(self, instruments: Iterable[Instrument]) -> None:
        self.ctx.bus.publish(
            Topic.INSTRUMENTS,
            InstrumentUpdate(venue=self.venue_id, instruments=tuple(instruments), ts_ns=self.now_ns()),
        )

    def publish_book(self, book: L2Book, recv_ts_ns: int) -> bool:
        """Publish a book if it is valid. Returns False (and publishes nothing) when crossed or empty."""
        if book.is_empty() or book.is_crossed():
            return False
        self.ctx.bus.publish(Topic.BOOK, book.to_update(self.config.depth, recv_ts_ns))
        return True

    def publish_book_update(self, update: BookUpdate) -> None:
        """For sources that build ``BookUpdate`` directly, such as odds feeds."""
        self.ctx.bus.publish(Topic.BOOK, update)

    def publish_funding(self, update: FundingUpdate) -> None:
        self.ctx.bus.publish(Topic.FUNDING, update)

    def publish_trade(self, trade: TradeTick) -> None:
        self.ctx.bus.publish(Topic.TRADE, trade)

    async def poll_forever(self, poll_once: Callable[[], object], interval_s: float | None = None) -> None:
        """Call ``poll_once`` (sync or async) every interval, marking health as it goes."""
        interval = interval_s or self.config.poll_interval_s or 5.0
        failures = 0
        while True:
            try:
                result = poll_once()
                if asyncio.iscoroutine(result):
                    await result
                failures = 0
                self.mark_healthy()
            except RateLimitedError:
                raise
            except Exception as exc:
                failures += 1
                self.log.warning("poll_failed", error=str(exc), failures=failures)
                self.set_state(VenueState.DEGRADED, f"poll failed: {exc}")
            await self.ctx.clock.sleep(interval * min(8, 2 ** max(0, failures - 1)))


def parse_decimal_pairs(levels: Iterable[Iterable[str | float | int]]) -> list[tuple[Decimal, Decimal]]:
    """Turn ``[["price", "size", ...], ...]`` into Decimal pairs, ignoring extra fields."""
    out: list[tuple[Decimal, Decimal]] = []
    for level in levels:
        it = iter(level)
        price, size = next(it), next(it)
        out.append((Decimal(str(price)), Decimal(str(size))))
    return out
