"""Manifold Markets prediction-market connector.

Manifold exposes open binary yes/no markets over a public REST API. Each market
becomes two outcome instruments (YES and NO) quoted in MANA. The connector polls
each market's probability and publishes a one-level book for both outcomes, with
the YES price equal to the probability and the NO price equal to its complement.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from arbiter.core.clock import NS_PER_MS
from arbiter.core.enums import AssetClass, InstrumentKind
from arbiter.core.errors import VenueError
from arbiter.core.models import BookUpdate, Instrument
from arbiter.venues.base import ConnectorContext, VenueConnector

_API_URL = "https://api.manifold.markets"
_QUOTE = "MANA"
_OUTCOME_SIZE = Decimal("100")
_TICK = Decimal("0.01")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_OUTCOMES = ("YES", "NO")


class ManifoldConnector(VenueConnector):
    """Binary prediction markets from ``manifold.markets``."""

    venue_id = "manifold"
    asset_class = AssetClass.PREDICTION
    display_name = "Manifold Markets"
    docs_url = "https://docs.manifold.markets/api"
    requires_credentials = False

    def __init__(self, ctx: ConnectorContext) -> None:
        super().__init__(ctx)
        self._client = self.http(_API_URL, rate=5.0, capacity=10.0)

    async def load_instruments(self) -> list[Instrument]:
        """Fetch open binary markets and build YES/NO outcome instruments."""
        payload = await self._client.get_json(
            "v0/search-markets",
            params={
                "term": "",
                "sort": "liquidity",
                "filter": "open",
                "contractType": "BINARY",
                "limit": self.config.max_symbols,
            },
        )
        if not isinstance(payload, list):
            raise VenueError(self.venue_id, "unexpected search-markets payload")
        instruments: list[Instrument] = []
        for market in payload:
            if isinstance(market, dict):
                instruments.extend(_instruments_for_market(market))
        return instruments

    async def stream(self, instruments: list[Instrument]) -> None:
        """Poll the probability of every subscribed market forever."""
        await self.poll_forever(self._poll_once)

    async def _poll_once(self) -> None:
        recv_ts_ns = self.now_ns()
        groups: dict[str, list[Instrument]] = {}
        for instrument in self.subscribed:
            market_id = _market_id(instrument)
            if market_id is not None:
                groups.setdefault(market_id, []).append(instrument)
        fetched = 0
        last_error: Exception | None = None
        for market_id, outcomes in groups.items():
            try:
                market = await self._client.get_json(f"v0/market/{market_id}")
            except Exception as exc:  # one bad market must not stop the others
                last_error = exc
                self.log.warning("market_poll_failed", market=market_id, error=str(exc))
                continue
            fetched += 1
            if not isinstance(market, dict):
                self.log.warning("market_payload_invalid", market=market_id)
                continue
            raw_probability = market.get("probability")
            if raw_probability is None:
                self.log.warning("market_probability_missing", market=market_id)
                continue
            probability = Decimal(str(raw_probability))
            if probability < _ZERO or probability > _ONE:
                self.log.warning("market_probability_invalid", market=market_id, value=str(raw_probability))
                continue
            for instrument in outcomes:
                ask = _outcome_ask(instrument, probability)
                if ask is None:
                    continue
                bid = max(_ZERO, ask - _TICK)
                self.publish_book_update(
                    BookUpdate(
                        venue=self.venue_id,
                        symbol=instrument.symbol,
                        bids=((bid, _OUTCOME_SIZE),),
                        asks=((ask, _OUTCOME_SIZE),),
                        recv_ts_ns=recv_ts_ns,
                    )
                )
        if fetched == 0 and last_error is not None:
            raise VenueError(self.venue_id, f"could not poll any market: {last_error}")


def _instruments_for_market(market: dict[str, object]) -> list[Instrument]:
    """Build the YES and NO instruments for one Manifold market."""
    raw_id = market.get("id")
    if not isinstance(raw_id, str) or not raw_id:
        return []
    outcome_type = market.get("outcomeType")
    if outcome_type is not None and outcome_type != "BINARY":
        return []
    if any(bool(market.get(flag)) for flag in ("isResolved", "isCancelled")):
        return []
    question = market.get("question")
    display_name = question if isinstance(question, str) and question else raw_id
    close_time = market.get("closeTime")
    closes = _closes_tag(close_time)
    expiry_ns = _timestamp_ms_to_ns(close_time)
    tags = (closes,) if closes is not None else ()
    return [
        Instrument(
            venue="manifold",
            symbol=f"{raw_id}:{outcome}",
            kind=InstrumentKind.OUTCOME,
            asset_class=AssetClass.PREDICTION,
            base="OUTCOME",
            quote=_QUOTE,
            event_key=f"manifold:{raw_id}",
            outcome_key=outcome,
            display_name=display_name,
            expiry_ns=expiry_ns,
            tags=tags,
        )
        for outcome in _OUTCOMES
    ]


def _market_id(instrument: Instrument) -> str | None:
    if instrument.event_key is not None and instrument.event_key.startswith("manifold:"):
        return instrument.event_key.removeprefix("manifold:") or None
    market_id, _, _ = instrument.symbol.partition(":")
    return market_id or None


def _outcome_ask(instrument: Instrument, probability: Decimal) -> Decimal | None:
    if instrument.outcome_key == "YES":
        return probability
    if instrument.outcome_key == "NO":
        return _ONE - probability
    return None


def _closes_tag(close_time: object) -> str | None:
    if not isinstance(close_time, int | float) or isinstance(close_time, bool):
        return None
    try:
        closes = datetime.fromtimestamp(close_time / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return f"closes:{closes.strftime('%Y-%m-%dT%H:%M:%SZ')}"


def _timestamp_ms_to_ns(close_time: object) -> int | None:
    if not isinstance(close_time, int | float) or isinstance(close_time, bool):
        return None
    return int(close_time) * NS_PER_MS
