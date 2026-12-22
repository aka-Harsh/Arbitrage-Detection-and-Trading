# T04: Deribit, Hyperliquid, Polymarket, Kalshi

**Worker:** Claude Sonnet sub-agent. **Branch:** given at launch.

## Goal
| Registry key | Class | Notes |
|---|---|---|
| `deribit` | `DeribitConnector` | public JSON-RPC WS; BTC and ETH perpetuals and dated futures; `book.{instrument}.100ms` with `change_id`/`prev_change_id` gap detection; funding from `ticker` (`current_funding`, `funding_8h`). Inverse contracts: set `is_inverse=True`, `contract_size` in USD |
| `hyperliquid` | `HyperliquidConnector` | public WS `l2Book` snapshots for top perps; funding from `metaAndAssetCtxs` (hourly funding, `interval_s=3600`); quote `USDC` |
| `polymarket` | `PolymarketConnector` | Gamma REST API for active markets with volume ranking; CLOB market WebSocket for books per outcome token. One `OUTCOME` instrument per token (YES and NO), `event_key="polymarket:<condition_id>"`, outcome_key `YES`/`NO` (or the outcome label for multi-outcome), question, end date and resolution source in `display_name`/`tags` |
| `kalshi` | `KalshiConnector` | public REST market data (no key needed for market and orderbook GETs). Poll open markets ranked by volume and their orderbooks with `poll_forever`. Prices in cents become 0.00–1.00 USD. Publish YES and NO instruments: YES asks come from NO bids (`1 - price`) and vice versa. `event_key="kalshi:<market ticker>"`. If the WebSocket works without a key you may use it, otherwise polling is fine |

Read `docs/guides/adding-a-venue.md`, section 4, for outcome markets.

## Files you own
* `backend/src/arbiter/venues/crypto/deribit.py`, `hyperliquid.py`
* `backend/src/arbiter/venues/prediction/polymarket.py`, `kalshi.py`
* matching tests and fixtures under `backend/tests/venues/` and `backend/tests/fixtures/<venue>/`
* `.orchestration/reports/T04.md`

## Done when
Unit tests for parsing, outcome price conversion, sync and funding; a live test
per venue; clean `pytest`/`ruff`/`mypy`; report committed.
