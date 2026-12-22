# Product Vision: Multi-Market Arbitrage Detection and Paper Trading System

> Working name: **Arbitrage Intelligence Platform**
> Document type: Product vision and requirements reference
> Status: Draft v1.0
> Scope: What the system is, what it does and what it must handle. It intentionally does not prescribe code, folder layout, architecture or a build plan.

---

## 1. Vision

A fully automated, locally run platform that continuously watches **many trading venues across many asset classes**, detects **arbitrage opportunities** in real time, judges whether each one is **genuinely profitable after every real-world cost**, and trades them with **virtual money** through a realistic simulated execution engine.

The platform should feel like a product built by a professional trading-technology team. It must be:

- **Correct before it is fast.** A wrong opportunity is worse than a missed one.
- **Honest about profit.** Every reported profit already includes fees, slippage, latency, spreads, currency conversion and failure risk.
- **Resilient.** Any single venue, feed or component can fail without taking the system down.
- **Observable.** At any moment the operator can see what every venue, strategy and trade is doing and why.
- **Reproducible.** Any past day can be replayed exactly to explain, debug or re-test a decision.
- **Extensible.** Adding a new venue, market type or strategy does not require changing existing ones.

### 1.1 Problem statement

Prices for the same or equivalent assets differ across venues for short periods. Most apparent differences are not real opportunities because of fees, thin order books, stale data, latency, settlement rules or transfer delays. Retail tools usually show raw price gaps, which overstate profit. This platform exists to find the small set of opportunities that survive realistic costs, measure how often they appear and how long they last, and prove through simulated trading whether they could be captured.

### 1.2 Goals

1. Connect to **at least 10 venues** at launch, growing to 20 or more, across crypto, prediction markets, sports betting, stocks and forex.
2. Detect three families of arbitrage: **cross-venue**, **triangular** and **funding / basis**.
3. Calculate **net, executable profit** for every opportunity, never raw price spread.
4. Trade automatically with **virtual balances** using realistic fills, fees and latency.
5. Record all market data so every decision can be **replayed and backtested**.
6. Provide a **live dashboard**, metrics, alerts and reports.
7. Run entirely **on a local machine** using free data sources.

### 1.3 Non-goals

- Trading real money. The system is paper trading only.
- Competing with co-located high-frequency firms on microsecond latency.
- Giving financial advice or managing anyone else's funds.
- Market making, directional prediction or price forecasting as primary strategies.
- Using an LLM to make trading decisions. Decisions are deterministic and rule-based. An LLM may optionally be used for reporting and explanations only.

### 1.4 Target users

- **Primary:** the owner and operator, a technically skilled individual running the system locally for research, learning and portfolio demonstration.
- **Secondary:** reviewers such as recruiters, interviewers or collaborators who read the repository, run a demo and judge its quality.

### 1.5 Guiding principles

- Every number has a unit, a currency and a timestamp.
- Every price has a freshness. Old data is never treated as current.
- Every opportunity has a full cost breakdown that a human can audit.
- Every trade can be traced from the market event that caused it to the ledger entry it produced.
- Failure of one part degrades the system gracefully instead of crashing it.
- Defaults are conservative. Risky behaviour must be switched on deliberately.

---

## 2. Markets and Venues in Scope

### 2.1 Asset classes

| Asset class | Why it is in scope | Arbitrage forms that apply |
|---|---|---|
| Crypto spot | Many venues, free real-time WebSocket data, 24/7 trading | Cross-venue, triangular |
| Crypto perpetuals and futures | Funding rates and basis create slower, larger opportunities | Funding, basis, cross-venue |
| Prediction markets | The same real-world question is often listed on several platforms at different prices | Cross-venue, where YES on one plus NO on another costs less than the payout |
| Sports betting | Bookmakers price the same match differently | Surebets and cross-book arbitrage |
| Stocks and ETFs | Same security on different feeds, ETF versus basket, dual listings | Cross-venue, statistical relationships later |
| Forex | Currency triangles and cross-rates | Triangular, cross-venue |
| Decentralised exchanges, optional and later | Prices often lag centralised exchanges | Cross-venue CEX versus DEX |

### 2.2 Candidate venues and data sources

All of these have free access or a free tier. Always check current limits, terms of service and regional availability before relying on a source. Some venues are unavailable in certain countries.

**Crypto centralised exchanges.** Public WebSocket market data needs no account.

| Venue | Notes |
|---|---|
| Binance | Very high liquidity. Diff-depth order book requires snapshot sync. Connections drop every 24 hours. Region restrictions apply. |
| Coinbase Advanced Trade | USD and USDC markets. Some channels need an authenticated key. |
| Kraken | Order book checksum provided. Uses XBT for bitcoin in places. |
| OKX | Spot, perpetuals and futures. Order book checksum provided. |
| Bybit | Spot and derivatives. Strong funding-rate data. |
| KuCoin | WebSocket connection needs a token fetched first. |
| Bitfinex | Checksums available. Unusual symbol format. |
| Gate.io | Many small-cap pairs, which produce many false opportunities. |
| Bitstamp | Long-running EUR and USD markets. |
| Gemini | USD markets. |
| MEXC | Many listings, often thin books. |
| Crypto.com Exchange | Spot and derivatives. |
| Bitget | Spot and derivatives. |
| Deribit | Futures and options. Free testnet. |
| Hyperliquid | On-chain perpetuals with a public API. |

**Prediction markets**

| Venue | Notes |
|---|---|
| Polymarket | Public order book API and WebSocket. Prices in USDC. |
| Kalshi | Regulated US exchange. API access needs an account. Prices in cents. |
| Manifold Markets | Play-money market, useful for testing matching logic. |
| PredictIt | Public market data endpoint with low limits and slower updates. |

**Sports betting**

| Source | Notes |
|---|---|
| The Odds API | Aggregates many bookmakers. Free tier has a small monthly request quota, so data is polled, not streamed. |
| Betfair Exchange API | Exchange back and lay prices. Account and application key needed. A free delayed key exists. |

**Stocks and ETFs**

| Source | Notes |
|---|---|
| Alpaca | Free paper trading account and real-time IEX feed over WebSocket. |
| Finnhub | Free WebSocket trades for US stocks, with limits. |
| Twelve Data | Free tier with low limits. |
| Alpha Vantage | Free tier with very low limits, mostly useful for reference data. |
| Polygon.io | Free tier is delayed or limited. Check current name and plan. |

**Forex**

| Source | Notes |
|---|---|
| OANDA | Free demo account with streaming prices. |
| Frankfurter | Free daily ECB reference rates for conversion sanity checks. |

**Reference and conversion data**

- Stablecoin prices such as USDT/USD and USDC/USD from several venues, used to detect depegs.
- Exchange status pages and announcement feeds for maintenance and delistings.
- Market calendars for stock exchange holidays and trading hours.

### 2.3 Latency reality

| Source type | Typical behaviour |
|---|---|
| Crypto WebSocket order books | Real-time, many updates per second |
| Prediction market WebSockets | Real-time with less frequent updates |
| Free stock feeds | Real-time for a subset of exchanges, otherwise delayed |
| Sports odds on a free tier | Polled, often seconds to minutes old |
| Forex demo streaming | Near real-time |

The system must **treat latency as a measured property of each venue**. It shows that latency on the dashboard and uses it when judging whether an opportunity is real.

---

## 3. Arbitrage Strategies

### 3.1 Cross-venue arbitrage

Buy an asset where it is cheap and sell the same or an equivalent asset where it is expensive, at the same time.

Variants:

- **Crypto spot across exchanges.** Buy BTC on venue A and sell BTC on venue B. This needs pre-positioned balances on both venues, because transfers are too slow.
- **Crypto derivatives across exchanges.** The same perpetual contract priced differently on two venues.
- **Prediction markets across platforms.** Buy YES on platform A and NO on platform B when the combined cost is below the guaranteed payout after fees.
- **Sports surebets.** Back every outcome of a match across bookmakers when the sum of inverse odds is below 1 after commissions.
- **Betting exchange versus bookmaker.** Back at a bookmaker and lay on an exchange at a lower price.
- **Stocks across feeds.** The same ticker priced differently across feeds. On free tiers this is mainly a data quality signal.
- **CEX versus DEX, optional.** Centralised exchange price versus on-chain pool price, including gas cost.

### 3.2 Triangular arbitrage

A cycle of trades within one venue that ends in the starting currency with more than it began with. An example is USDT to BTC to ETH and back to USDT.

Requirements:

- Find all profitable cycles of length 3, and optionally 4 or more.
- Use the correct side of each book, bid or ask, for each leg.
- Include fees and order book depth on every leg.
- Respect minimum order sizes and lot sizes on every leg, which can break otherwise valid cycles.
- Apply to crypto venues and to forex cross-rates.
- Optionally detect cycles that span two or more venues.

### 3.3 Funding rate and basis arbitrage

Slower opportunities that last minutes to days.

- **Funding rate arbitrage.** Hold spot long and perpetual short, or the reverse, to collect funding payments.
- **Cross-venue funding spread.** Go long the perpetual on the venue with lower funding and short on the venue with higher funding.
- **Basis or cash-and-carry.** Buy spot and sell a dated future trading at a premium, then hold to expiry.

Requirements:

- Track funding rate history, predicted next funding, funding interval and next funding time per venue.
- Handle differing funding intervals across venues, such as 1, 4 or 8 hours.
- Annualise returns for comparison and include entry and exit costs.
- Model margin, leverage, liquidation price and the capital locked in each position.
- Track the position over its whole lifetime, not as a single instant trade.

### 3.4 Future strategy candidates

These are not required at launch.

- Statistical arbitrage between correlated pairs.
- ETF versus its underlying basket.
- Options put-call parity violations.
- Latency arbitrage, where one venue leads and others follow.
- Stablecoin depeg arbitrage.

---

## 4. Product Features

Each feature describes what the user experiences and what must be true. Feature IDs exist so they can be referenced later.

### 4.1 Venue connectivity

- **F-CON-01 Venue catalogue.** A list of every supported venue with its asset class, status, region notes, rate limits, fee schedule and data quality rating.
- **F-CON-02 Enable or disable a venue** without restarting the system.
- **F-CON-03 Instrument subscriptions per venue** by explicit list, by filter such as top N by volume, or automatically for everything that has a counterpart elsewhere.
- **F-CON-04 Live health per venue.** States include connecting, syncing, healthy, degraded, stale, rate-limited, maintenance, disconnected and disabled.
- **F-CON-05 Automatic reconnect and resync** after any disconnect, with exponential backoff and jitter.
- **F-CON-06 Rate limit awareness.** The system tracks its own usage against each venue's limits and never exceeds them.
- **F-CON-07 Latency measurement per venue.** Exchange timestamp versus local receive time, request round-trip time and message rate.
- **F-CON-08 Polling support** for sources without WebSockets, with a configurable interval that respects quotas.
- **F-CON-09 Quota budgeting** for limited free tiers, such as spreading a monthly sports odds quota across the most valuable events.
- **F-CON-10 Feed quality scoring.** Each venue gets a rolling score based on gaps, staleness, checksum failures and disconnects.

### 4.2 Market data

- **F-MD-01 Normalised order books.** Every venue's book has the same shape: bids, asks, sizes, sequence number, exchange time, receive time and freshness.
- **F-MD-02 Order book integrity checks.** Sequence gap detection, checksum validation, crossed-book detection and automatic rebuild.
- **F-MD-03 Top of book, depth and trades** for every instrument.
- **F-MD-04 Freshness.** Every book is labelled fresh or stale against a per-venue threshold. Stale books never generate opportunities.
- **F-MD-05 Normalised odds.** Decimal, American and fractional odds converted to one format and to implied probability.
- **F-MD-06 Normalised prediction prices.** Cents, dollars and probabilities converted to one representation of price per share with a payout of 1.
- **F-MD-07 Derivatives data.** Funding rates, next funding time, mark price, index price and open interest.
- **F-MD-08 Instrument metadata.** Tick size, lot size, minimum order value, price precision, quantity precision, contract size and trading status.
- **F-MD-09 Market hours.** Open, closed, pre-market, after-hours, holidays and weekends for stocks and forex.
- **F-MD-10 Reference prices** used to convert everything into one base currency.

### 4.3 Instrument and event mapping

- **F-MAP-01 Universal instrument identity.** One internal identity for the same thing across venues, such as BTC/USDT, XBT/USD and BTC-PERP.
- **F-MAP-02 Asset aliases.** Known aliases such as XBT and BTC, plus wrapped or bridged tokens.
- **F-MAP-03 Quote currency rules.** USD, USDT, USDC, FDUSD and EUR are distinct currencies with explicit, monitored conversion rates. Equivalence is never assumed.
- **F-MAP-04 Same-ticker protection.** Two venues can use the same ticker for different tokens. Mappings must be verified, never guessed from the ticker.
- **F-MAP-05 Prediction market event matching.** Match the same question across Polymarket, Kalshi and others using title similarity, dates, resolution source and outcomes. New matches need human confirmation.
- **F-MAP-06 Resolution rule comparison.** Show each platform's resolution criteria side by side. Flag differences in time zone, source, deadline and edge-case wording.
- **F-MAP-07 Sports event matching.** Match teams, players, leagues and start times across bookmakers despite spelling differences.
- **F-MAP-08 Market type matching.** Confirm the markets are truly equivalent, such as match result with or without extra time, handicap lines and over/under lines.
- **F-MAP-09 Mapping review queue.** Low-confidence matches wait for human approval. Every approval and rejection is remembered.
- **F-MAP-10 Mapping audit trail.** Who or what created each mapping, when, and with what confidence.

### 4.4 Opportunity detection

- **F-DET-01 Continuous detection** for all three strategy families on every relevant update.
- **F-DET-02 Net profit calculation** that includes:
  - taker or maker fees per leg, by venue and fee tier
  - order book depth, walking the book to the intended size
  - the spread on each leg
  - currency conversion costs
  - withdrawal and transfer fees when rebalancing is needed
  - funding payments for derivatives
  - gas fees for on-chain venues
  - bookmaker commission and exchange commission on winnings
  - a latency penalty based on the venue's measured latency and recent volatility
- **F-DET-03 Optimal size.** The trade size that maximises net profit given depth and balances, not just the top-of-book size.
- **F-DET-04 Minimum thresholds.** Configurable minimum net profit in currency and in percentage, per strategy and per asset class.
- **F-DET-05 Confidence score** per opportunity, based on data freshness, venue quality, liquidity, mapping confidence and historical capture rate.
- **F-DET-06 Opportunity lifecycle.** States include detected, validated, rejected with reason, executed, missed and expired.
- **F-DET-07 Deduplication.** The same opportunity is never reported or traded twice. Updates to an open opportunity change it in place.
- **F-DET-08 Cooldowns** per instrument pair and per venue after a failure.
- **F-DET-09 Rejection reasons** recorded for every rejected candidate, such as stale data, below threshold, insufficient depth, insufficient balance, venue degraded or risk limit.
- **F-DET-10 Duration tracking.** How long each opportunity existed, its peak profit and how it disappeared.
- **F-DET-11 Anomaly filter.** Opportunities with implausibly high profit are flagged as probable data errors instead of being traded.

### 4.5 Paper trading and simulated execution

- **F-EXE-01 Virtual balances** per venue and per asset, configurable at start and resettable.
- **F-EXE-02 Realistic fills.** Fills happen against the order book as it looks after the simulated latency, not as it looked at detection.
- **F-EXE-03 Latency model.** Configurable and measured per venue, with random variation, applied to each leg independently.
- **F-EXE-04 Partial fills** when depth is insufficient.
- **F-EXE-05 Order types.** Market, limit, immediate-or-cancel and fill-or-kill behaviour.
- **F-EXE-06 Leg risk handling.** When one leg fills and another fails, the system hedges, unwinds or holds according to policy, and records the resulting loss.
- **F-EXE-07 Fee schedules** per venue with maker and taker rates, volume tiers, discounts and fee currency.
- **F-EXE-08 Exchange constraints.** Orders are rounded to tick and lot sizes and rejected below the minimum order value, exactly as a real venue would.
- **F-EXE-09 Simulated rejections.** Random and rule-based rejections such as insufficient balance, venue down, rate limit and price moved.
- **F-EXE-10 Funds reservation.** Balances are reserved before execution so two opportunities cannot spend the same money.
- **F-EXE-11 Position lifecycle** for funding and basis trades, including funding payments, margin, liquidation risk and exit.
- **F-EXE-12 Bet settlement** for sports and prediction markets, including wins, losses, voids, pushes and disputed resolutions.
- **F-EXE-13 Transfer and rebalancing simulation.** Moving funds between venues takes realistic time and costs realistic fees. Funds are unavailable while in transit.
- **F-EXE-14 Execution quality report** per trade, comparing expected profit at detection with realised profit after simulation.

### 4.6 Risk management

- **F-RSK-01 Global kill switch** that stops all new trading instantly.
- **F-RSK-02 Limits** on position size, exposure per venue, exposure per asset, exposure per asset class and number of open trades.
- **F-RSK-03 Daily and total drawdown limits** that pause trading when breached.
- **F-RSK-04 Circuit breakers** per venue and per strategy after repeated failures, losses or data problems.
- **F-RSK-05 Concentration limits** so too much capital never sits on one venue.
- **F-RSK-06 Counterparty risk scoring** per venue, used to cap how much may sit there.
- **F-RSK-07 Stablecoin depeg guard** that pauses strategies relying on a stablecoin when it drifts from its peg.
- **F-RSK-08 Volatility guard** that raises thresholds or pauses trading during extreme volatility.
- **F-RSK-09 Event risk guard** for prediction markets with mismatched resolution rules and sports events with rule differences.
- **F-RSK-10 Pre-trade checks** with a recorded pass or fail for every check on every trade.
- **F-RSK-11 Manual override** to pause, resume or close positions per strategy, venue or instrument.

### 4.7 Portfolio, ledger and accounting

- **F-ACC-01 Double-entry ledger.** Every balance change has a matching entry and the books always balance.
- **F-ACC-02 Profit and loss,** realised and unrealised, per trade, strategy, venue, asset class and day.
- **F-ACC-03 Base currency reporting** with every value converted at a recorded rate.
- **F-ACC-04 Fee accounting,** including fees paid in a different currency from the trade.
- **F-ACC-05 Reconciliation** proving ledger balances equal simulated venue balances, run continuously and on demand.
- **F-ACC-06 Idempotency.** No trade, fill, fee or settlement is ever recorded twice, even after a crash or replay.
- **F-ACC-07 Inventory drift tracking.** How balances drift across venues as arbitrage moves funds in one direction.
- **F-ACC-08 Capital efficiency metrics** such as return on capital, capital utilisation and idle capital per venue.

### 4.8 Recording, replay and backtesting

- **F-REC-01 Record everything.** Raw venue messages and normalised events, with receive timestamps.
- **F-REC-02 Deterministic replay.** Any recorded period can be replayed through the same detection and execution logic and must produce identical results.
- **F-REC-03 Variable replay speed,** from real time to as fast as possible.
- **F-REC-04 Backtesting** of strategies and parameter sets on recorded data.
- **F-REC-05 Parameter sweeps** comparing thresholds, latency assumptions and fee tiers.
- **F-REC-06 What-if analysis,** such as halving latency or applying a VIP fee tier.
- **F-REC-07 Incident replay** to reproduce exactly what the system saw before a bad trade.
- **F-REC-08 Data retention policy** with compression and archiving of old data.
- **F-REC-09 Data export** to common analysis formats.

### 4.9 Dashboard and user interface

- **F-UI-01 Overview.** Total equity, today's profit, open positions, active opportunities, system health and the kill switch.
- **F-UI-02 Live opportunity feed** with strategy, venues, instrument, gross spread, net profit, size, confidence, age and status.
- **F-UI-03 Opportunity detail** with the full cost breakdown, the order books at detection, the simulated fills and the outcome.
- **F-UI-04 Venue health board** with status, latency, message rate, last update, error count and quality score per venue.
- **F-UI-05 Cross-venue price matrix** showing every venue's bid and ask side by side for a chosen instrument.
- **F-UI-06 Order book viewer** per venue and instrument, including a comparison view.
- **F-UI-07 Trades and positions** with filters and export.
- **F-UI-08 Profit and loss charts** over time, by strategy, venue and asset class.
- **F-UI-09 Balances view** per venue and asset, including reserved and in-transit funds.
- **F-UI-10 Funding rate board** across venues with annualised rates and spreads.
- **F-UI-11 Prediction market match board** with matched events, prices on each platform, combined cost and rule differences.
- **F-UI-12 Sports surebet board** with events, best odds per outcome, bookmaker, implied margin and stake split.
- **F-UI-13 Mapping review queue** for approving or rejecting instrument and event matches.
- **F-UI-14 Risk panel** with limits, current usage, breaches and circuit breaker status.
- **F-UI-15 Settings** for venues, strategies, thresholds, limits and latency models, with validation.
- **F-UI-16 Replay and backtest console** to start runs and compare results.
- **F-UI-17 Audit log viewer** of every operator action and system decision.
- **F-UI-18 Light and dark themes,** a responsive layout and real-time updates without refreshing.

### 4.10 Alerts and notifications

- **F-ALR-01 Alerts** for high-value opportunities, executed trades, leg failures, limit breaches, venue outages, stale feeds, depegs and reconciliation errors.
- **F-ALR-02 Channels** such as desktop notifications, Telegram, Discord, Slack or email.
- **F-ALR-03 Severity levels** with routing by severity.
- **F-ALR-04 Throttling and grouping** so the operator is not flooded.
- **F-ALR-05 Quiet hours** and alert acknowledgement.

### 4.11 Reporting and analytics

- **F-RPT-01 Daily summary** of opportunities seen, taken, missed and rejected, plus profit, fees and failures.
- **F-RPT-02 Opportunity statistics** by venue pair, instrument, time of day and strategy, covering frequency, duration, size and capture rate.
- **F-RPT-03 Venue league table** ranking venues by opportunity contribution, data quality and latency.
- **F-RPT-04 Cost attribution** showing how much profit was lost to fees, slippage, latency and failed legs.
- **F-RPT-05 Strategy comparison** with return, drawdown, win rate, Sharpe-style ratios and capital usage.
- **F-RPT-06 Optional natural-language summary** written by an LLM from the day's statistics. It explains results and never makes trading decisions.

### 4.12 Observability and operations

- **F-OPS-01 Metrics** for message rates, latencies, queue sizes, detection time, opportunity counts, errors and resource usage.
- **F-OPS-02 Structured logs** with a correlation ID that follows one opportunity from market event to ledger entry.
- **F-OPS-03 Tracing** of each event's path through the system, with timing for each step.
- **F-OPS-04 Health checks** for every component.
- **F-OPS-05 Monitoring dashboards** for system health, separate from the trading dashboard.
- **F-OPS-06 Graceful start and stop** with state saved and restored.
- **F-OPS-07 Crash recovery** that resumes with correct balances, open positions and open opportunities.
- **F-OPS-08 Configuration validation** at start-up with clear errors.
- **F-OPS-09 Secrets handling** so API keys never appear in code or logs.
- **F-OPS-10 Runbook** describing what to do for each alert.

### 4.13 Developer and quality features

- **F-DEV-01 One-command local start** of the full system, including databases and monitoring.
- **F-DEV-02 Mock venues** producing synthetic or recorded data for demos and tests without the internet.
- **F-DEV-03 Demo mode** replaying an interesting recorded session so reviewers see opportunities immediately.
- **F-DEV-04 Automated tests,** including unit, property-based, integration, replay and recorded-connection tests.
- **F-DEV-05 Continuous integration** running lint, type checks, tests and security scans on every change.
- **F-DEV-06 Documentation** covering concepts, venues, strategies, a glossary, decision records and how to add a venue.
- **F-DEV-07 Versioned releases** with a changelog.

---

## 5. Edge Cases and Expected Behaviour

Each edge case states what must happen. All of these should be handled from the first version.

### 5.1 Market data integrity

| Edge case | Expected behaviour |
|---|---|
| Missed order book delta, found by a sequence gap | Mark the book invalid, stop using it, fetch a fresh snapshot and resync. |
| Checksum mismatch on venues that provide one | Treat as a gap and resync. Count it against the feed quality score. |
| Out-of-order messages | Buffer briefly and reorder by sequence, or drop older updates. Never apply an older update over a newer one. |
| Duplicate messages | Ignore duplicates using sequence numbers or message IDs. |
| Snapshot older than buffered deltas | Discard deltas older than the snapshot and apply newer ones in order. |
| Crossed book, best bid above best ask | Treat as corrupt, resync and never generate opportunities from it. |
| Locked book, best bid equals best ask | Allowed but flagged. Not an opportunity on its own. |
| Empty book side | That side is not tradable. No opportunities. |
| Zero or negative price or size | Reject the message and log it. |
| Stale book with no update past the threshold | Mark stale and exclude from detection until fresh. |
| Silent connection, open but sending nothing | Detect with heartbeats and expected message rates, then reconnect. |
| Burst of messages after reconnect | Process in order without blocking other venues. |
| Exchange timestamp far from local time | Flag clock skew. Use receive time for freshness and log the skew. |
| Local clock drift | Check against a time server and warn when drift exceeds a limit. |
| Floating point rounding | Never use binary floating point for money. Use exact decimal arithmetic. |
| Price precision differs per venue | Normalise without losing precision and round only at execution. |
| Extremely large spread that looks like profit | Flag as an anomaly and require extra validation, such as a second feed. |
| Fat-finger or flash-crash prints | Ignore single outlier trades and require book confirmation. |

### 5.2 Instruments, symbols and metadata

| Edge case | Expected behaviour |
|---|---|
| Same asset with different symbols, such as XBT and BTC | Map through the alias table. |
| Same ticker for different assets on two venues | Verify by contract address, name or explicit mapping. Never match by ticker alone. |
| Token migration, rebrand or redenomination | Detect, update mappings and pause trading on that asset until confirmed. |
| Delisting announced or completed | Stop new trades, unwind simulated positions and mark inactive. |
| New listing | Do not trade until metadata and mapping are confirmed. |
| Trading halted on one venue | Exclude that venue's instrument until it resumes. |
| Deposits or withdrawals suspended | Prices often diverge but cannot be arbitraged. Flag and exclude from strategies that need transfers. |
| Venue changes tick size or lot size | Refresh metadata regularly and on errors. |
| Minimum order value not met after rounding | Reject the opportunity with a clear reason. |
| Different futures contract sizes | Convert to the same underlying quantity before comparing. |
| Inverse versus linear contracts | Convert profit and exposure correctly for each type. |
| Futures expiry and rollover | Stop trading near expiry and handle settlement. |
| Stock splits, dividends and corporate actions | Adjust prices and positions, and pause around the event. |

### 5.3 Currencies and conversion

| Edge case | Expected behaviour |
|---|---|
| USDT, USDC and USD treated as equal | Never. Convert at live rates and include conversion cost. |
| Stablecoin depeg | Detect the deviation, pause affected strategies and alert. |
| Conversion rate missing or stale | Do not value the opportunity. Reject with a reason. |
| Fees charged in a third currency, such as BNB | Convert at the recorded rate and include in profit. |
| Multiple fiat currencies, such as EUR and USD | Use forex rates with their own freshness checks. |
| Prediction prices in cents versus dollars | Normalise before comparing. |
| Odds in different formats | Normalise to decimal odds and implied probability. |

### 5.4 Connectivity and venue behaviour

| Edge case | Expected behaviour |
|---|---|
| Disconnect | Reconnect with exponential backoff and jitter, then resync every book. |
| Scheduled forced disconnect, such as every 24 hours | Reconnect proactively before the deadline to avoid gaps. |
| Rate limited with HTTP 429 | Slow down immediately and honour any retry-after time. |
| Temporary IP ban | Stop requests to that venue, alert and wait out the ban. |
| Maintenance window | Recognise maintenance messages or status pages and mark the venue as in maintenance. |
| Partial outage, such as REST working but WebSocket down | Track each channel separately and degrade gracefully. |
| Subscription limit per connection | Spread subscriptions across several connections. |
| Connection token expiry, such as KuCoin | Refresh the token before it expires. |
| API or message format change | Ignore unknown fields, log missing required fields and mark the venue degraded. |
| Region block | Detect and disable the venue with a clear message. |
| Venue sends wrong data or freezes | Quality score drops and the venue is excluded automatically past a threshold. |
| Free tier quota exhausted | Stop polling, show quota status and resume when the quota resets. |
| Local internet loss | Mark all venues down, stop trading and recover automatically when connectivity returns. |

### 5.5 Detection and execution

| Edge case | Expected behaviour |
|---|---|
| Opportunity disappears during latency | The simulated fill uses the later book and records the trade as missed or reduced. |
| Partial fill on one leg | Resize the other legs to match, or hedge the difference according to policy. |
| One leg fills and another fails | Apply the leg-risk policy of retry, hedge elsewhere or unwind. Record the loss. |
| Same opportunity detected repeatedly | Deduplicate and update the existing opportunity. |
| Two opportunities need the same balance | Reservation lets only one proceed. The other is rejected with a reason. |
| Insufficient balance on one venue | Trade a smaller size or reject. Flag the venue for rebalancing. |
| Rounding makes net profit negative | Recalculate after rounding and reject if no longer profitable. |
| Fee tier changes with volume | Use the tier that applies at trade time. |
| Price moves past the slippage limit | Cancel or reject the leg. |
| Triangular cycle with one illiquid leg | Size by the most constrained leg or reject. |
| Overlapping profitable cycles | Choose by net profit and confidence, and never double-use funds. |
| Funding rate flips sign before payment | Re-evaluate and exit if no longer profitable after costs. |
| Liquidation risk on a leveraged leg | Monitor margin and reduce or exit before liquidation. |
| Funding intervals differ between venues | Normalise to a common period before comparing. |
| Extreme volatility | Raise thresholds, widen latency penalties or pause. |

### 5.6 Prediction markets

| Edge case | Expected behaviour |
|---|---|
| Same question resolves differently on two platforms | The biggest risk. Compare resolution rules and block matches with material differences. |
| Different deadlines or time zones | Treat as different events unless confirmed equivalent. |
| Multi-outcome versus binary markets | Combine only when all outcomes are covered exactly. |
| Market closes early or is cancelled | Handle refunds or voids in settlement. |
| Resolution disputed or delayed | Keep capital locked and show the position as pending. |
| Capital locked until resolution, possibly for months | Include time value of money and annualised return in the decision. |
| Platform fees on profit or trades | Include in net profit. |
| Thin books with large price jumps | Respect depth and minimum sizes. |
| Jurisdiction restrictions on a platform | Flag and exclude as configured. |

### 5.7 Sports betting

| Edge case | Expected behaviour |
|---|---|
| Different rules for extra time, penalties or overtime | Match only markets with identical settlement rules. |
| Void rules for retirements, abandoned or postponed matches | Model voids and their effect on each leg. |
| Stale odds because of polling | Apply a freshness threshold and a confidence penalty. |
| Odds change before the bet is placed | Simulate odds movement and possible rejection. |
| Bookmaker stake limits | Apply per-bookmaker maximum stakes. |
| Bookmakers restrict accounts that arbitrage | Report as a real-world limitation. |
| In-play suspension | Exclude suspended markets. |
| Team or player name mismatch | Use fuzzy matching with review for low-confidence matches. |
| Start time differs slightly across sources | Allow a tolerance and confirm by teams and league. |
| Exchange commission on net winnings | Include in profit and stake split. |
| Handicap or total lines that differ slightly | Never treat different lines as the same market. |

### 5.8 Stocks and forex

| Edge case | Expected behaviour |
|---|---|
| Market closed, pre-market or after-hours | Never compare a closed market with an open one. Label the session clearly. |
| Holidays and half days | Use a market calendar. |
| Free feed covers only some exchanges | Never treat a partial feed as the full market price. |
| Delayed data presented as real-time | Detect delay from timestamps and label it. |
| Trading halt or limit up/limit down | Exclude halted instruments. |
| Forex weekend gap | No trading over the weekend. Reset state after the gap. |
| Forex spreads widen at daily rollover | Apply wider thresholds or pause around rollover. |

### 5.9 Accounting and state

| Edge case | Expected behaviour |
|---|---|
| Crash during a trade | On restart, recover the trade and finish or unwind it. Never lose or double-count funds. |
| Duplicate fill events | Idempotent processing gives one ledger entry per fill. |
| Ledger does not balance | Stop trading and raise a critical alert. |
| Reconciliation mismatch | Alert, record the difference and pause the affected venue. |
| Rounding dust accumulates | Track dust explicitly instead of losing it. |
| Funds in transit between venues | Show as unavailable but included in total equity. |
| Configuration change mid-run | Apply safely without corrupting open positions. |

### 5.10 System and performance

| Edge case | Expected behaviour |
|---|---|
| Data arrives faster than detection can process | Prioritise the newest data per instrument, measure lag and alert. Never fall behind silently. |
| One slow component blocks others | Isolate venues and strategies so one cannot stall the rest. |
| Memory growth over long runs | Use bounded buffers and monitoring. Run for days without growth. |
| Disk fills up from recording | Monitor space, compress, archive and warn before it is full. |
| Database unavailable | Buffer briefly, then pause trading rather than trade without recording. |
| Daylight saving time changes | Store all times in UTC and convert only for display. |
| Mixed timestamp formats | Accept seconds, milliseconds, microseconds and nanoseconds and normalise them. |
| Invalid configuration | Refuse to start and explain the error. |
| Missing secrets for a venue that needs them | Disable that venue with a clear message and start the rest. |

---

## 6. Configurable Parameters

The operator must be able to configure at least:

- Enabled venues, instruments and strategies.
- Starting virtual balances per venue and asset.
- Base reporting currency.
- Minimum net profit per strategy, in absolute and percentage terms.
- Maximum trade size and maximum exposure per venue, asset and asset class.
- Daily and total drawdown limits.
- Freshness thresholds per venue.
- Latency model per venue, fixed or measured, with variation.
- Slippage tolerance per strategy.
- Fee tiers per venue.
- Leg-risk policy of retry, hedge or unwind.
- Cooldown times after failures.
- Polling intervals and quota budgets for limited sources.
- Mapping confidence threshold for automatic approval.
- Alert channels, severities and quiet hours.
- Data retention period.

---

## 7. Key Metrics and Success Criteria

### 7.1 Product metrics

| Metric | Meaning |
|---|---|
| Opportunities detected per hour | Raw detection volume by strategy and venue |
| Validated opportunities | Those passing all cost and risk checks |
| Capture rate | Share of validated opportunities executed profitably in simulation |
| Expected versus realised profit | How much detection overestimates real profit |
| Average opportunity duration | How long opportunities live before disappearing |
| Net profit and return on capital | Overall simulated performance |
| Maximum drawdown | Worst peak-to-trough loss |
| Leg failure rate | How often multi-leg trades break |
| Cost attribution | Profit lost to fees, slippage, latency and failures |

### 7.2 System metrics

| Metric | Meaning |
|---|---|
| Venue uptime | Share of time each venue is healthy |
| Feed latency | Delay from exchange time to local receive time |
| Detection latency | Time from receiving an update to producing a decision |
| Book resync count | How often integrity checks force a rebuild |
| Message rate | Messages per second per venue |
| Processing lag | How far processing trails incoming data |
| Error rate | Errors per component per hour |

### 7.3 Launch success criteria

- At least 10 venues connected and healthy at the same time.
- All three strategy families producing validated opportunities.
- 72 hours of unattended running without crashes, memory leaks or data loss.
- The ledger reconciles exactly at all times.
- A recorded day replays with identical decisions.
- Every trade can be traced end to end through its correlation ID.
- The dashboard shows live opportunities, venue health and profit in real time.
- A new reviewer can start the demo with one command.

---

## 8. Tools and Technologies

This is a catalogue of suitable tools, not a mandated design. Choose what fits.

### 8.1 Languages

- **Python 3.12 or newer** for the core system, connectors and strategies.
- **TypeScript** for the dashboard.
- **Rust or Go,** optionally and later, for performance-critical parts.
- **SQL** for analytics and reporting.

### 8.2 Python libraries

| Purpose | Options |
|---|---|
| Async networking | asyncio, aiohttp, websockets, httpx |
| Faster event loop | uvloop on Linux or macOS. Not supported on native Windows, so use WSL2 or the default loop. |
| Fast JSON | orjson, msgspec |
| Data models and validation | Pydantic, msgspec |
| Exact money arithmetic | decimal from the standard library |
| Exchange abstraction, optional | CCXT, which includes WebSocket support |
| Dataframes and analysis | Polars, pandas, NumPy |
| Embedded analytics | DuckDB |
| Columnar files | PyArrow and Parquet |
| Graph algorithms for cycles | NetworkX or a custom Bellman-Ford |
| Fuzzy text matching | RapidFuzz |
| Semantic event matching | sentence-transformers |
| Scheduling | APScheduler |
| Retry logic | tenacity |
| Configuration | pydantic-settings with YAML or TOML |
| Logging | structlog |
| Metrics | prometheus-client |
| Tracing | OpenTelemetry |
| API server | FastAPI with WebSockets |
| Command-line interface | Typer, Rich |
| Market calendars | exchange_calendars, pandas_market_calendars |
| Time zones | zoneinfo from the standard library |

### 8.3 Infrastructure and storage

| Purpose | Options |
|---|---|
| Message bus | Redis Streams, NATS, ZeroMQ |
| Time-series storage | TimescaleDB, QuestDB, ClickHouse |
| Relational storage | PostgreSQL |
| Cache and state | Redis |
| Long-term archive | Parquet files |
| Local orchestration | Docker and Docker Compose |
| Metrics dashboards | Prometheus and Grafana |
| Log aggregation | Grafana Loki |
| Trace viewer | Grafana Tempo or Jaeger |

### 8.4 Frontend

| Purpose | Options |
|---|---|
| Framework | React with TypeScript built with Vite, or Next.js |
| UI components | shadcn/ui, Radix, Tailwind CSS |
| Data tables | TanStack Table |
| Server state | TanStack Query |
| Charts | Recharts, ECharts, TradingView Lightweight Charts |
| Real-time updates | Native WebSockets |

### 8.5 Quality and delivery

| Purpose | Options |
|---|---|
| Testing | pytest, pytest-asyncio, Hypothesis, pytest-benchmark |
| Coverage | coverage.py |
| Lint and format | Ruff |
| Type checking | mypy or Pyright in strict mode |
| Frontend testing | Vitest, Playwright |
| Git hooks | pre-commit |
| Continuous integration | GitHub Actions |
| Security scanning | Bandit, pip-audit, Dependabot, gitleaks |
| Dependency management | uv or Poetry |
| Task runner | Make, just or Taskfile |
| Documentation site | MkDocs Material |
| Diagrams | Mermaid, Excalidraw |
| Commit style | Conventional Commits |

---

## 9. Resources and References

### 9.1 Venue documentation

Links can move. If one fails, search the venue name plus "API docs".

- Binance: https://developers.binance.com/docs/
- Coinbase: https://docs.cdp.coinbase.com/
- Kraken: https://docs.kraken.com/
- OKX: https://www.okx.com/docs-v5/en/
- Bybit: https://bybit-exchange.github.io/docs/
- KuCoin: https://www.kucoin.com/docs/
- Bitfinex: https://docs.bitfinex.com/
- Gate.io: https://www.gate.io/docs/developers/apiv4/
- Bitstamp: https://www.bitstamp.net/api/
- Gemini: https://docs.gemini.com/
- MEXC: https://mexcdevelop.github.io/apidocs/
- Crypto.com Exchange: https://exchange-docs.crypto.com/
- Bitget: https://www.bitget.com/api-doc/
- Deribit: https://docs.deribit.com/
- Hyperliquid: https://hyperliquid.gitbook.io/hyperliquid-docs
- Polymarket: https://docs.polymarket.com/
- Kalshi: https://docs.kalshi.com/
- Manifold: https://docs.manifold.markets/api
- The Odds API: https://the-odds-api.com/
- Betfair: https://developer.betfair.com/
- Alpaca: https://docs.alpaca.markets/
- Finnhub: https://finnhub.io/docs/api
- Twelve Data: https://twelvedata.com/docs
- Alpha Vantage: https://www.alphavantage.co/documentation/
- OANDA: https://developer.oanda.com/
- Frankfurter: https://www.frankfurter.app/

### 9.2 Topics worth reading before development

- Maintaining a local order book from a snapshot plus diff updates, especially Binance's guide.
- Order book checksum validation on Kraken and OKX.
- Perpetual futures funding mechanics and how each venue calculates funding.
- Triangular arbitrage as negative cycle detection with log prices.
- Sports betting surebet maths and stake splitting.
- Prediction market resolution rules on Polymarket and Kalshi.
- Market microstructure: spreads, depth, slippage, maker and taker models.
- Event sourcing and deterministic replay.
- Idempotency and double-entry bookkeeping.
- Exponential backoff with jitter.
- Observability with metrics, logs and traces.

### 9.3 Open-source projects to study

- **Hummingbot,** an open-source market-making and arbitrage bot: https://hummingbot.org/
- **NautilusTrader,** a professional event-driven trading platform with backtesting: https://nautilustrader.io/
- **Freqtrade,** a crypto trading bot with strong backtesting and documentation: https://www.freqtrade.io/
- **CCXT,** a unified exchange library: https://docs.ccxt.com/

### 9.4 Historical data sources

- Tardis.dev for professional tick data, with some free samples.
- CryptoDataDownload for free historical candles.
- Venue public data portals, such as Binance's public data repository.
- The platform's own recorder, which becomes the most valuable dataset over time.

---

## 10. Risks and Constraints

| Risk | Impact | Product response |
|---|---|---|
| Most opportunities are not real | Misleading profit | Strict net-profit model, anomaly filter and expected-versus-realised reporting |
| Free tiers are slow or limited | Missed or stale opportunities | Latency measured per venue, freshness thresholds and quota budgeting |
| Venue terms of service | Access could be revoked | Respect rate limits and terms |
| Regional restrictions | Some venues unavailable | Region notes per venue and easy disabling |
| Resolution mismatches in prediction markets | Total loss on a "risk-free" trade | Rule comparison and human approval for matches |
| Bookmaker account restrictions | The real-world strategy would not scale | Reported as a known limitation |
| Local machine limits | Performance ceilings | Resource monitoring and configurable venue counts |
| Paper results overstate real results | False confidence | Conservative latency and fill models by default |
| Complexity for its own sake | Harder to maintain and less credible | Every component must serve a stated feature |

### 10.1 Legal and ethical notes

- The system trades virtual money only.
- It complies with each data source's terms of service and rate limits.
- It never attempts to bypass geo-restrictions, rate limits or access controls.
- Betting and prediction market rules vary by jurisdiction. The operator must check local law before any real-world use.
- Nothing the system produces is financial advice.

---

## 11. Glossary

| Term | Meaning |
|---|---|
| Arbitrage | Profiting from price differences of the same or an equivalent asset |
| Cross-venue arbitrage | Buying on one venue and selling on another |
| Triangular arbitrage | A cycle of trades within one venue that returns more of the starting currency |
| Funding rate | Periodic payment between long and short holders of a perpetual contract |
| Basis | Difference between a futures price and the spot price |
| Cash-and-carry | Buying spot and selling futures to capture the basis |
| Surebet | A set of bets covering all outcomes that guarantees profit |
| Back and lay | Betting for an outcome versus betting against it on an exchange |
| Implied probability | The probability implied by odds or a prediction price |
| Order book | The list of buy and sell orders at each price |
| Top of book | Best bid and best ask |
| Depth | Quantity available at each price level |
| Spread | Difference between best ask and best bid |
| Slippage | Difference between expected and actual fill price |
| Maker and taker | Adding liquidity with a resting order versus removing it with an immediate one |
| Tick size | Smallest allowed price increment |
| Lot size | Smallest allowed quantity increment |
| Minimum notional | Smallest allowed order value |
| Leg | One trade within a multi-trade arbitrage |
| Leg risk | Risk that one leg executes and another does not |
| Snapshot and delta | Full order book versus an incremental change |
| Sequence gap | A missing update detected by a jump in sequence numbers |
| Checksum | A value used to verify a local order book matches the venue's |
| Stale data | Data older than its allowed freshness threshold |
| Depeg | A stablecoin trading away from its target value |
| Perpetual | A futures contract with no expiry, kept near spot by funding |
| Inverse contract | A contract settled in the base asset rather than the quote currency |
| Mark price | The fair price a venue uses for margin and liquidation |
| Liquidation | Forced closure of a leveraged position |
| Drawdown | Decline from a peak in equity |
| Kill switch | A control that stops all trading immediately |
| Circuit breaker | An automatic pause after repeated failures or losses |
| Idempotency | Processing the same event twice has the same effect as once |
| Reconciliation | Proving recorded balances match expected balances |
| Replay | Re-running recorded data through the system |
| Backtest | Testing a strategy on historical data |
| Correlation ID | An identifier linking every log and record for one flow |
| Venue | Any exchange, bookmaker, prediction market or data source |

---

## 12. Summary

The Arbitrage Intelligence Platform watches 10 or more venues across crypto, prediction markets, sports betting, stocks and forex. It detects cross-venue, triangular and funding arbitrage and measures every opportunity by its realistic net profit. It trades automatically with virtual money through a simulator that respects fees, depth, latency and failure. It records everything for replay, protects capital with layered risk controls, and explains every decision through a live dashboard, metrics, alerts and reports. Its credibility comes from correctness, resilience and honesty about profit, not from size alone.
