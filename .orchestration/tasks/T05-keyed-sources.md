# T05: Sources that need API keys (The Odds API, Betfair, Alpaca, Finnhub, OANDA)

**Worker:** Claude Sonnet sub-agent. **Branch:** given at launch.

## Goal
These connectors are disabled until the user adds keys, so build them from the
official documentation and test them with hand-written fixtures that match the
documented response shapes. All set `requires_credentials = True`.

| Registry key | Class | Notes |
|---|---|---|
| `theoddsapi` | `TheOddsApiConnector` | REST v4 `/sports/{sport}/odds`, decimal odds, `h2h` market. Each bookmaker becomes its own venue id `theoddsapi.<bookmaker_key>`; publish `InstrumentUpdate` per bookmaker venue. Outcome price = `1/decimal_odds`, ask only, size from config option `max_stake` (default 100). `event_key="theoddsapi:<event id>"`, outcome_key = team name or `DRAW`. Track quota from `x-requests-remaining` header and slow down when low. Poll interval from config |
| `betfair` | `BetfairConnector` | Exchange API: login with app key + session token from env (`BETFAIR_SESSION_TOKEN`), `listMarketBook` polling for match odds; back prices are asks (`1/odds`), lay prices are bids |
| `alpaca` | `AlpacaConnector` | market data WebSocket v2 `iex` feed, quotes for configured symbols, `EQUITY` instruments quoted in USD. One-level book from best bid and ask |
| `finnhub` | `FinnhubConnector` | WebSocket trades only, so publish `TradeTick`s and a synthetic one-level book is NOT allowed. Publish trades and mark the venue healthy |
| `oanda` | `OandaConnector` | v20 pricing stream on the practice host, `FX_PAIR` instruments like `EUR_USD`, base and quote from the pair |

Respect the stock and forex market hours: when the market is closed, set
`VenueState.MAINTENANCE` with reason `"market closed"` instead of failing.

## Files you own
* `backend/src/arbiter/venues/sports/theoddsapi.py`, `betfair.py`
* `backend/src/arbiter/venues/stocks/alpaca.py`, `finnhub.py`
* `backend/src/arbiter/venues/fx/oanda.py`
* matching tests and fixtures
* `.orchestration/reports/T05.md`

## Done when
Parsing and conversion fully unit tested, live tests written but skipped when
the key env var is missing, clean `pytest`/`ruff`/`mypy`, report committed.
