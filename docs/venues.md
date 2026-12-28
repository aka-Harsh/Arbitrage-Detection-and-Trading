# Venue catalogue

This is the list of every venue registered in
`backend/src/arbiter/venues/registry.py`, with the defaults from
`backend/config/default.yaml`.

Read the table with these rules in mind.

* **Asset class** is the `AssetClass` value. It follows the folder the
  connector lives in (`crypto`, `prediction`, `sports`, `equity`, `fx`).
* **Enabled by default** is `true` unless the venue block sets
  `enabled: false`. A disabled venue starts no connector.
* **Fees** are fractions of notional. `0.001` means 0.10%. Maker and taker
  rates come from the `fees` block in `default.yaml`. A venue with no `fees`
  block uses the schema default, which is 0.001 for maker and 0.001 for taker
  (`FeeConfig` in `config/schema.py`). That applies to `frankfurter`,
  `sim_alpha` and `sim_beta`. Fee figures are typical entry-tier public rates
  and change often. Check the venue's fee page before trusting profit numbers.
* **API key** means the connector cannot start without the named environment
  variable. Keys are read from `backend/.env` or the shell, never from YAML.
  The "No" entries need no key for the public data the platform reads.
* **Connector task** is the task card that builds the connector. No connector
  module exists in this checkout yet, so every connector is planned.

Each connector class is named in `registry.py`. The key is also the config
block name in `default.yaml`.

## Crypto spot

| Registry key | Connector class | Asset class | Enabled by default | Kinds | Maker fee | Taker fee | API key | Connector task |
|---|---|---|---|---|---|---|---|---|
| `binance` | `BinanceSpotConnector` | crypto | yes | spot | 0.001 | 0.001 | No | T01 |
| `kraken` | `KrakenConnector` | crypto | yes | spot | 0.0025 | 0.004 | No | T02 |
| `coinbase` | `CoinbaseConnector` | crypto | yes | spot | 0.004 | 0.006 | No | T02 |
| `okx` | `OkxSpotConnector` | crypto | yes | spot | 0.0008 | 0.001 | No | T01 |
| `bybit` | `BybitSpotConnector` | crypto | yes | spot | 0.001 | 0.001 | No | T01 |
| `bitstamp` | `BitstampConnector` | crypto | yes | spot | 0.003 | 0.004 | No | T02 |
| `gemini` | `GeminiConnector` | crypto | yes | spot | 0.002 | 0.004 | No | T02 |
| `kucoin` | `KucoinConnector` | crypto | yes | spot | 0.001 | 0.001 | No | T03 |
| `bitfinex` | `BitfinexConnector` | crypto | yes | spot | 0.001 | 0.002 | No | T03 |
| `gateio` | `GateioConnector` | crypto | yes | spot | 0.002 | 0.002 | No | T03 |
| `mexc` | `MexcConnector` | crypto | yes | spot | 0 | 0.0005 | No | T03 |
| `cryptocom` | `CryptocomConnector` | crypto | yes | spot | 0.0025 | 0.005 | No | T03 |
| `bitget` | `BitgetConnector` | crypto | yes | spot | 0.001 | 0.001 | No | T03 |

## Crypto derivatives

| Registry key | Connector class | Asset class | Enabled by default | Kinds | Maker fee | Taker fee | API key | Connector task |
|---|---|---|---|---|---|---|---|---|
| `binance_usdm` | `BinanceUsdmConnector` | crypto | yes | perpetual | 0.0002 | 0.0005 | No | T01 |
| `bybit_linear` | `BybitLinearConnector` | crypto | yes | perpetual | 0.0002 | 0.00055 | No | T01 |
| `okx_swap` | `OkxSwapConnector` | crypto | yes | perpetual | 0.0002 | 0.0005 | No | T01 |
| `deribit` | `DeribitConnector` | crypto | yes | perpetual, future | 0 | 0.0005 | No | T04 |
| `hyperliquid` | `HyperliquidConnector` | crypto | yes | perpetual | 0.00015 | 0.00045 | No | T04 |

Deribit and Hyperliquid both quote in USD and USDC. The T04 card asks the
Deribit connector to set `is_inverse` on inverse contracts, with `contract_size`
in USD.

## Prediction markets

| Registry key | Connector class | Asset class | Enabled by default | Kinds | Maker fee | Taker fee | API key | Connector task |
|---|---|---|---|---|---|---|---|---|
| `polymarket` | `PolymarketConnector` | prediction | yes | outcome | 0 | 0 | No | T04 |
| `kalshi` | `KalshiConnector` | prediction | yes | outcome | 0 | 0.07 (formula) | No | T04 |
| `manifold` | `ManifoldConnector` | prediction | yes | outcome | 0 | 0 | No | T15 |

Polymarket prices are in USDC. Kalshi prices are in cents, and its taker fee
is not a flat rate. It is `0.07 × contracts × price × (1 − price)`, rounded up
to the cent, selected by `options.fee_formula: kalshi`. The `0.07` in the table
is the formula's coefficient, not a percentage of notional. Manifold is a
play-money market in MANA, useful for testing matching logic.

## Sports betting

| Registry key | Connector class | Asset class | Enabled by default | Kinds | Maker fee | Taker fee | API key | Connector task |
|---|---|---|---|---|---|---|---|---|
| `theoddsapi` | `TheOddsApiConnector` | sports | no | outcome | 0 | 0 | Yes: `THE_ODDS_API_KEY` | T05 |
| `betfair` | `BetfairConnector` | sports | no | outcome | 0 | 0 | Yes: `BETFAIR_APP_KEY` (and a session token, see below) | T05 |

The Odds API publishes each bookmaker as its own venue id, such as
`theoddsapi.<bookmaker>`. Its free quota is small, so it is polled every 300
seconds by default. Betfair charges a commission on winnings: `settlement`
is `0.05`, charged on the winnings of each settled outcome. The Betfair
connector also reads a session token from `BETFAIR_SESSION_TOKEN`, as the
T05 card describes. That variable is not in `default.yaml`.

## Stocks

| Registry key | Connector class | Asset class | Enabled by default | Kinds | Maker fee | Taker fee | API key | Connector task |
|---|---|---|---|---|---|---|---|---|
| `alpaca` | `AlpacaConnector` | equity | no | equity | 0 | 0 | Yes: `ALPACA_API_KEY` and `ALPACA_API_SECRET` | T05 |
| `finnhub` | `FinnhubConnector` | equity | no | equity | 0 | 0 | Yes: `FINNHUB_API_KEY` | T05 |

Both connectors cover the same ten US symbols by default (SPY, QQQ, AAPL,
MSFT, NVDA, TSLA, AMZN, GOOGL, META, AMD). Alpaca uses the IEX feed, a subset
of US trading. Finnhub sends trades only, so it does not produce a book. The
product rule is that a partial feed is never treated as the full market
price (product.md, section 5.8).

## FX and reference rates

| Registry key | Connector class | Asset class | Enabled by default | Kinds | Maker fee | Taker fee | API key | Connector task |
|---|---|---|---|---|---|---|---|---|
| `oanda` | `OandaConnector` | fx | no | fx_pair | 0 | 0 | Yes: `OANDA_API_TOKEN` and `OANDA_ACCOUNT_ID` | T05 |
| `frankfurter` | `FrankfurterConnector` | fx | yes | fx_pair | 0.001 (schema default) | 0.001 (schema default) | No | T15 |

OANDA streams prices from its practice host by default (`practice: true`).
Frankfurter publishes daily ECB reference rates, polled hourly, with a
freshness limit of two days. It is a sanity check on conversion, not a
trading venue, so its fee figures have no real meaning.

## Synthetic venues

| Registry key | Connector class | Asset class | Enabled by default | Kinds | Maker fee | Taker fee | API key | Connector task |
|---|---|---|---|---|---|---|---|---|
| `sim_alpha` | `SimAlphaConnector` | not stated in the task card | no | spot (default) | 0.001 (schema default) | 0.001 (schema default) | No | T09 |
| `sim_beta` | `SimBetaConnector` | not stated in the task card | no | spot (default) | 0.001 (schema default) | 0.001 (schema default) | No | T09 |

These two venues produce seeded, random-walk books for BTCUSDT and ETHUSDT,
with occasional injected dislocations. They need no network. Use them for
demos and tests.

## Keys needed, in one place

| Environment variable | Venue | Notes |
|---|---|---|
| `THE_ODDS_API_KEY` | `theoddsapi` | |
| `BETFAIR_APP_KEY` | `betfair` | |
| `BETFAIR_SESSION_TOKEN` | `betfair` | Read by the connector per T05; not in `default.yaml` |
| `ALPACA_API_KEY` | `alpaca` | |
| `ALPACA_API_SECRET` | `alpaca` | |
| `FINNHUB_API_KEY` | `finnhub` | |
| `OANDA_API_TOKEN` | `oanda` | |
| `OANDA_ACCOUNT_ID` | `oanda` | Named in `options.account_env` |

Put these in `backend/.env`, which is git-ignored. A venue whose variable is
missing goes to the `disabled` state with the reason `API credentials not
configured`, and the rest of the platform starts normally (product rule
section 5.10).

## Keeping this table current

When a venue is added or changed, update the registry, `default.yaml` and this
table together. The guide for adding a venue is
[docs/guides/adding-a-venue.md](guides/adding-a-venue.md).
