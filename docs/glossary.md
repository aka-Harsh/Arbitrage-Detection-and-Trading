# Glossary

Terms are in alphabetical order within each part. Part 1 is the trading and
market vocabulary from the product vision (product.md, section 11). Part 2
adds the terms the platform itself uses.

## Part 1: Trading and market terms

| Term | Meaning |
|---|---|
| Arbitrage | Profiting from price differences of the same or an equivalent asset |
| Backtest | Testing a strategy on historical data |
| Back and lay | Betting for an outcome versus betting against it on an exchange |
| Basis | Difference between a futures price and the spot price |
| Cash-and-carry | Buying spot and selling futures to capture the basis |
| Checksum | A value used to verify a local order book matches the venue's |
| Circuit breaker | An automatic pause after repeated failures or losses |
| Correlation ID | An identifier linking every log and record for one flow |
| Cross-venue arbitrage | Buying on one venue and selling on another |
| Depeg | A stablecoin trading away from its target value |
| Depth | Quantity available at each price level |
| Drawdown | Decline from a peak in equity |
| Funding rate | Periodic payment between long and short holders of a perpetual contract |
| Idempotency | Processing the same event twice has the same effect as once |
| Implied probability | The probability implied by odds or a prediction price |
| Inverse contract | A contract settled in the base asset rather than the quote currency |
| Kill switch | A control that stops all trading immediately |
| Leg | One trade within a multi-trade arbitrage |
| Leg risk | Risk that one leg executes and another does not |
| Liquidation | Forced closure of a leveraged position |
| Lot size | Smallest allowed quantity increment |
| Maker and taker | Adding liquidity with a resting order versus removing it with an immediate one |
| Mark price | The fair price a venue uses for margin and liquidation |
| Minimum notional | Smallest allowed order value |
| Order book | The list of buy and sell orders at each price |
| Perpetual | A futures contract with no expiry, kept near spot by funding |
| Reconciliation | Proving recorded balances match expected balances |
| Replay | Re-running recorded data through the system |
| Sequence gap | A missing update detected by a jump in sequence numbers |
| Slippage | Difference between expected and actual fill price |
| Snapshot and delta | Full order book versus an incremental change |
| Spread | Difference between best ask and best bid |
| Stale data | Data older than its allowed freshness threshold |
| Surebet | A set of bets covering all outcomes that guarantees profit |
| Tick size | Smallest allowed price increment |
| Top of book | Best bid and best ask |
| Triangular arbitrage | A cycle of trades within one venue that returns more of the starting currency |
| Venue | Any exchange, bookmaker, prediction market or data source |

## Part 2: Platform terms

| Term | Meaning |
|---|---|
| Book store | The service that keeps the latest valid book per instrument and says whether it is fresh (`BookView`). Planned in T07. |
| Bus, or event bus | The in-process publish and subscribe channel that carries every event between modules. See [architecture](architecture.md#6-threading-and-async-model). |
| Clock | The object that supplies the current time and sleeps. `LiveClock` uses the wall clock; `SimulatedClock` moves only when told to. |
| Complete set | A set of outcome contracts that covers every outcome of one event exactly once, so buying all of them pays exactly 1 whatever happens. The complete-set strategy looks for complete sets priced below 1 after fees. |
| Confidence | A score from 0 to 1 that says how much an opportunity can be trusted. It is based on data age, venue quality, depth, and mapping confidence. |
| Conflation | Keeping only the newest event per key in a subscriber's queue, for example one book per venue and symbol, so a slow consumer works on current data. |
| Connector | The module that turns one venue's API into normalised events. Every connector extends `VenueConnector`. |
| Contract, in code | A `typing.Protocol` in `arbiter/contracts.py` that defines how two modules talk to each other. |
| Contract, in markets | A tradable claim. For prediction markets and sports bets, an outcome contract pays 1 unit of quote currency if its outcome happens. Its price is the cost of that unit. See [ADR 0008](adr/0008-outcome-contracts-as-unit-payout-prices.md). |
| Correlation ID | In the platform, the opportunity id. Log lines about one opportunity carry it, so the whole path can be searched. |
| Event | A typed message on the bus, such as a `BookUpdate` or an `Opportunity`. Events are immutable. |
| Event group | One real-world event listed on several venues, with its complete, mutually exclusive set of outcomes. Only groups with status `approved` are traded. |
| Freshness | How old a book is, measured from when it was received. Each venue has a threshold (`freshness_ms`). Stale books never produce opportunities. |
| Instrument | One tradable thing on one venue, identified by its venue and symbol, for example `binance:BTCUSDT`. |
| Ledger | The double-entry record of every balance change in the simulated accounts. Planned in T06. |
| Leg, in the platform | One order in an opportunity: venue, symbol, side, quantity, expected price and worst acceptable price. |
| Mapping | A decision that two venue listings describe the same thing, such as the same question on two prediction markets. Mappings need human approval when confidence is low. |
| Message rate | How many messages per second a venue sends. Shown on the venue health board. |
| Net profit | Gross edge minus every cost: fees, conversion, latency penalty, transfers, funding and other costs (`CostBreakdown`). Decisions use net profit, never the raw price gap. |
| Notional | The capital an opportunity needs, in its currency. |
| Opportunity | A candidate trade across one or more legs, with a full cost breakdown and a status. |
| Opportunity key | An identifier for the same opportunity across updates, such as `cross_venue:BTC:binance>kraken`. Updates to a key change its record in place. |
| Outcome key, event key | `outcome_key` is the normalised outcome name (`YES`, `NO`, a team, `DRAW`). `event_key` is the venue's event identifier, written as `<venue>:<native id>`. |
| Paper trading | Trading with virtual balances on real market data, using simulated fills. The only mode the platform supports. |
| Recording | The files that hold every event the platform received, written with their timestamps so the period can be replayed. Planned in T10. |
| Report currency | The currency every profit and balance is converted into for reporting, set by `report_ccy` (default `USD`). |
| Reservation | Funds set aside for a pending trade, so two opportunities cannot spend the same money. |
| Risk engine | The module that runs pre-trade checks and tracks exposure, losses and breakers. Planned in T11. |
| Tracker | The opportunity tracker. It assigns ids, merges repeated detections, applies cooldowns and anomaly limits, and publishes each state change. Planned in T08. |
| Venue health, venue state | The state of one venue, from `disabled` through `starting`, `connecting`, `syncing`, `healthy`, `degraded`, `stale`, `rate_limited`, `maintenance`, `disconnected` and `failed`. |
| Worktree | A separate working folder that Git creates for one branch, so several workers can edit the repository at once without touching each other's files. Each worker uses its own worktree. See [ADR 0009](adr/0009-multi-agent-development-workflow.md). |
