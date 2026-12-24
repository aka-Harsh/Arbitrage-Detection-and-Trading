"""Frankfurter FX reference-rate connector.

Frankfurter publishes daily ECB reference rates over a public, unauthenticated
REST API. There is no streaming feed, so the connector polls the latest USD
rates and publishes one synthetic top-of-book per configured currency.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from arbiter.core.clock import NS_PER_SECOND
from arbiter.core.enums import AssetClass, InstrumentKind
from arbiter.core.errors import VenueError
from arbiter.core.models import BookUpdate, Instrument
from arbiter.mapping.assets import canonical_asset
from arbiter.venues.base import ConnectorContext, VenueConnector

_API_URL = "https://api.frankfurter.app"
_RATE_SIZE = Decimal("1000000")
_RATE_DECIMALS = Decimal("0.000001")
_PUBLISH_HOUR_UTC = 16


class FrankfurterConnector(VenueConnector):
    """Daily ECB reference rates from ``frankfurter.app``."""

    venue_id = "frankfurter"
    asset_class = AssetClass.FX
    display_name = "Frankfurter (ECB reference rates)"
    docs_url = "https://www.frankfurter.app/docs/"
    requires_credentials = False

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self._client = self.http(_API_URL, rate=1.0, capacity=2.0)

    async def load_instruments(self) -> list[Instrument]:
        """Return one ``USD/<currency>`` pair for every configured quote."""
        seen: set[str] = set()
        instruments: list[Instrument] = []
        for raw_quote in self.config.quotes:
            quote = canonical_asset(raw_quote)
            if quote == "USD" or quote in seen:
                continue
            seen.add(quote)
            instruments.append(
                Instrument(
                    venue=self.venue_id,
                    symbol=f"USD{quote}",
                    kind=InstrumentKind.FX_PAIR,
                    asset_class=self.asset_class,
                    base="USD",
                    quote=quote,
                    tick_size=_RATE_DECIMALS,
                    display_name=f"USD/{quote} ECB reference rate",
                )
            )
        return instruments

    async def stream(self, instruments: list[Instrument]) -> None:
        """Poll the latest reference rates forever."""
        await self.poll_forever(self._poll_once)

    async def _poll_once(self) -> None:
        payload = await self._client.get_json("latest", params={"from": "USD"})
        if not isinstance(payload, dict):
            raise VenueError(self.venue_id, "unexpected payload for latest rates")
        rates = payload.get("rates")
        if not isinstance(rates, dict):
            raise VenueError(self.venue_id, "missing rates in latest response")
        exchange_ts_ns = _rate_date_ns(payload.get("date"))
        recv_ts_ns = self.now_ns()
        for instrument in self.subscribed:
            raw_rate = rates.get(instrument.quote)
            if raw_rate is None:
                self.log.warning("missing_rate", quote=instrument.quote)
                continue
            price = Decimal(str(raw_rate))
            if price <= 0:
                self.log.warning("invalid_rate", quote=instrument.quote, rate=str(raw_rate))
                continue
            self.publish_book_update(
                BookUpdate(
                    venue=self.venue_id,
                    symbol=instrument.symbol,
                    bids=((price, _RATE_SIZE),),
                    asks=((price, _RATE_SIZE),),
                    recv_ts_ns=recv_ts_ns,
                    exchange_ts_ns=exchange_ts_ns,
                )
            )


def _rate_date_ns(value: object) -> int | None:
    """Convert the response's ``YYYY-MM-DD`` date to 16:00 UTC in nanoseconds."""
    if not isinstance(value, str):
        return None
    try:
        day = datetime.fromisoformat(value).replace(tzinfo=UTC)
    except ValueError:
        return None
    published = day.replace(hour=_PUBLISH_HOUR_UTC)
    return int(published.timestamp()) * NS_PER_SECOND
