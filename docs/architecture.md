# Architecture

This document explains how Arbiter is built: what each part does, how data
flows between them, and why the code is shaped the way it is. It describes
the code as it is in the repository today, and the planned design where a
module is still being built. Each section says which is which.

* Product goals and rules: [product.md](../product.md)
* Why key decisions were made: [docs/adr/](adr/README.md)
* Terms used here: [docs/glossary.md](glossary.md)
* Operating the running system: [docs/runbook.md](runbook.md)
* The venue list: [docs/venues.md](venues.md)
* Dashboard API contract: [docs/api.md](api.md)

## 1. Purpose

Arbiter watches many trading venues at once: crypto exchanges, prediction
markets, sports odds sources, stock feeds and FX rates. It looks for prices
that differ across venues or within one venue, and it prices every candidate
after real costs: fees, order book depth, latency, currency conversion and
transfer costs. It then simulates trading the candidates that survive, with
virtual money.

The platform is **paper trading only** ([ADR 0005](adr/0005-paper-trading-only.md)).
Nothing in it can send a real order.

Two rules shape almost every module:

* **Money is exact.** Prices, sizes and balances are `Decimal`
  ([ADR 0003](adr/0003-decimal-for-money.md)).
* **Time comes from a clock object.** Business logic never reads the system
  time, so a recorded session can be replayed and give the same answers
  ([ADR 0004](adr/0004-injected-clock-and-deterministic-replay.md)).

## 2. Status of each part

| Area | Path | Status in this checkout |
|---|---|---|
| Shared models, enums, events, clock, numeric helpers | `backend/src/arbiter/core/` | Built |
| Event bus and topics | `backend/src/arbiter/bus/bus.py` | Built |
| Module contracts (protocols) | `backend/src/arbiter/contracts.py` | Built |
| Configuration schema and loader | `backend/src/arbiter/config/` | Built |
| Connector framework (base, WebSocket, HTTP, rate limits, registry) | `backend/src/arbiter/venues/` | Built |
| Order book (`L2Book`) and depth walking | `backend/src/arbiter/marketdata/` | Built |
| Asset aliases (`canonical_asset`), fiat set, stablecoin pegs | `backend/src/arbiter/mapping/assets.py` | Built |
| Strategy plugin base | `backend/src/arbiter/strategies/base.py` | Built |
| Structured logging | `backend/src/arbiter/observability/logging.py` | Built |
| CLI (`check-config`, `version`) | `backend/src/arbiter/cli.py` | Built |
| Venue connectors | `backend/src/arbiter/venues/<class>/` | Planned: tasks T01 to T05, T15 |
| Book store, instrument store, venue health, FX, fee model | `marketdata/`, `fees/` | Planned: T07 |
| Event matching, mapping store, simulated venues | `mapping/`, `venues/simulated.py` | Planned: T09 |
| Strategies and opportunity tracker | `strategies/` | Planned: T08 |
| Risk engine | `risk/` | Planned: T11 |
| Paper execution, ledger, portfolio | `execution/`, `ledger/` | Planned: T06 |
| Recorder, database, replay | `storage/`, `replay/` | Planned: T10 |
| API server | `api/` | Planned: T13 |
| Metrics and monitoring stack | `observability/metrics.py`, `deploy/` | Planned: T16 |
| Dashboard | `frontend/` | Planned: T12 |
| Runtime wiring (`arbiter.app`) | `backend/src/arbiter/app.py` | Planned: T18 |

Packages that are planned exist as empty `__init__.py` files so that workers
can add modules in parallel without editing shared files.

## 3. System context

```mermaid
flowchart LR
    subgraph Sources["External sources"]
        CEX["Crypto exchanges<br/>spot and derivatives"]
        PM["Prediction markets"]
        SP["Sports odds sources"]
        ST["Stock feeds"]
        FX["FX and reference rates"]
    end

    subgraph Ingest["Ingest"]
        CON["Connectors<br/>venues/*"]
    end

    BUS{{"Event bus<br/>in-process, per-subscriber queues"}}

    subgraph Services["Read-side services"]
        MD["Book store, instrument store,<br/>venue health, FX, fees"]
        MAP["Event mapping<br/>and mapping store"]
    end

    subgraph Decide["Decide"]
        STRAT["Strategies"]
        TRK["Opportunity tracker"]
        RISK["Risk engine"]
    end

    subgraph Act["Simulated trading"]
        EXE["Paper execution"]
        LED["Ledger and portfolio"]
    end

    subgraph Side["Side consumers"]
        REC["Recorder<br/>raw and event files"]
        PERS["Persistence<br/>database"]
        API["API server<br/>REST and /ws"]
        DASH["Dashboard"]
        REP["Replay engine"]
    end

    CEX --> CON
    PM --> CON
    SP --> CON
    ST --> CON
    FX --> CON
    CON -- "publish" --> BUS
    BUS --> MD
    BUS --> MAP
    MD --> STRAT
    MAP --> STRAT
    STRAT -- "candidates" --> TRK
    TRK -- "opportunities" --> BUS
    TRK --> RISK
    RISK --> EXE
    EXE --> LED
    LED -- "balances" --> STRAT
    EXE -- "fills and reports" --> BUS
    EXE -- "execution report" --> RISK
    BUS --> REC
    BUS --> PERS
    BUS --> API
    API --> DASH
    REC -. "files" .-> REP
    REP -. "market data only" .-> BUS
```

Arrows point in the direction data travels. The dashed arrows show the
replay path: a replay reads recorded files and feeds market data back onto
the bus, so the rest of the system runs unchanged.

## 4. Event types and topics

Every event is one of the message types in `arbiter.core.models`. Each class
is tied to exactly one bus topic (`arbiter.bus.bus.Topic`, mapping in
`TOPIC_OF`). When an event is encoded for recording, its class becomes a
`type` tag (the tag value is listed below).

| Event class | Tag | Topic | Timestamp used for ordering | Published by |
|---|---|---|---|---|
| `InstrumentUpdate` | `instruments` | `instruments` | `ts_ns` | Connector (`publish_instruments`) |
| `BookUpdate` | `book` | `book` | `recv_ts_ns` | Connector (`publish_book`, `publish_book_update`) |
| `TradeTick` | `trade` | `trade` | `recv_ts_ns` | Connector (`publish_trade`) |
| `FundingUpdate` | `funding` | `funding` | `recv_ts_ns` | Connector (`publish_funding`) |
| `VenueStatusUpdate` | `venue_status` | `venue_status` | `ts_ns` | Connector base class (`set_state`) |
| `Opportunity` | `opportunity` | `opportunity` | `updated_ns`, or `detected_ns` if not updated | Tracker (planned, T08) |
| `Fill` | `fill` | `fill` | `ts_ns` | Paper execution (planned, T06) |
| `ExecutionReport` | `execution` | `execution` | `finished_ns` | Paper execution (planned, T06) |
| `Alert` | `alert` | `alert` | `ts_ns` | Any component (for example the health monitor, planned T07) |

The first five topics are **market data** (`MARKET_DATA_TOPICS` in
`core/events.py`). They come from venues. The last four are produced inside
the platform. Replay re-publishes only the market data topics, so that the
strategies, tracker, risk and execution produce their own output again.

Timestamps are Unix nanoseconds, UTC. The API converts them to milliseconds
(see [docs/api.md](api.md)).

## 5. Opportunity lifecycle

An `Opportunity` moves through the states of `OpportunityStatus`. The enum
values exist in `core/enums.py`. The transitions below are the rules set in
the task cards (T08 tracker, T11 risk, T06 execution). The transition checks
are not yet enforced in code.

```mermaid
stateDiagram-v2
    [*] --> detected: strategy emits candidate
    detected --> rejected: tracker rule fails<br/>(anomaly, cooldown) or risk check fails
    detected --> approved: risk engine approves
    detected --> expired: books changed or expires_ns passed
    approved --> executing: paper execution starts
    approved --> expired: books changed before execution
    executing --> executed: every leg finished (see ExecutionReport status)
    executing --> missed: no edge left when fills were simulated
    rejected --> [*]
    executed --> [*]
    missed --> [*]
    expired --> [*]
```

Notes:

* `Opportunity.key` identifies the same opportunity across updates. A new
  detection with the same key updates the existing record instead of creating
  a second one (F-DET-07).
* An executed opportunity can still end with a partial or failed
  `ExecutionReport`, or with a leg-risk status. Those outcomes are recorded in
  the report, not as separate opportunity states.
* Every rejection carries a reason string, so a human can see why each
  candidate was dropped.

## 6. Threading and async model

**One process, one event loop.** Arbiter runs as a single Python process
with one `asyncio` event loop. Each venue connector is a long-running task.
Strategies, the tracker, risk and the bus run on the same loop, so no
locks are needed between them.

**Arbiter's own code does not start threads.** The WebSocket and HTTP clients
use the `websockets` and `aiohttp` libraries, which do their I/O on the event
loop. The recorder is planned to flush to disk from a background thread or in
batches (T10). The bus is **not** thread-safe. `Subscription` uses `asyncio.Event`, so
`publish` and `consume` must both run on the event loop thread.

**Publishing never blocks.** `EventBus.publish` puts the event into each
subscriber's queue and returns at once. A slow subscriber cannot slow down a
venue.

**Bounded queues.** Each subscription has a maximum size (default 100,000
events). When a plain queue is full, the oldest event is dropped and the drop
is counted in `SubscriptionStats.dropped`. Old data is worse than missing
data here, so dropping the oldest is the right rule.

**Conflation for market data.** A subscriber can pass a `conflate` function
that maps each event to a key (for example `venue:symbol` for books). Such a
subscription keeps only the newest event per key. A slow consumer therefore
always works on the latest state of each book, and it never builds up a
backlog of stale ones. Conflated subscriptions count replaced events in
`SubscriptionStats.conflated`.

**Wildcard subscribers.** A subscriber to topic `*` receives every event as a
tuple `(topic, event)`. The recorder uses this to write one mixed stream.

**Handler failures.** `bus.consume` runs a handler for each event. If the
handler raises, the error is logged with the subscription name and the loop
continues, so one bad event cannot stop a component.

**Connector lifecycle.** `VenueConnector.run()` loads instruments, publishes
them, picks the instruments to subscribe to, and calls `stream()`. If the
stream fails with an unexpected error, the state becomes `failed` and the
connector retries with a delay of 10, 20, 40, 80, 160 and then 300 seconds.
A `RateLimitedError` sets the state to `rate_limited` and waits the venue's
retry-after time (60 seconds when none is given). Missing credentials set the
state to `disabled` and the task stops.

**WebSocket resilience.** `ResilientWebSocket` closes and reconnects with
exponential backoff and full jitter. It reconnects when a socket stalls (no
message for `stall_timeout_s`, 30 seconds by default), and it reconnects
proactively when `max_session_s` is set. Each reconnect calls the connector's
`on_open`, which must clear and resync its books.

## 7. Determinism and replay

The goal is that a recorded period, run through the same code, gives the
same decisions (product requirement F-REC-02). Four parts make that possible.

1. **Injected clock.** Every component takes a `Clock`. `LiveClock` uses the
   wall clock. `SimulatedClock` moves only when `advance_to(ts)` is called,
   and its sleepers wake in deadline order, with ties broken by the order in
   which they started sleeping. Components never call `time.time()` or
   `datetime.now()` in business logic.
2. **Seeded randomness.** Identifiers come from `IdGenerator(seed)`, which
   takes the time from the clock. Random choices (simulated latency jitter,
   random rejects, planned in T06) use a seeded generator. `ExecutionConfig`
   sets the default seed to 42.
3. **Recording.** The recorder (planned, T10) writes every event as one JSON
   line through `encode_event`. Decimals are written as strings, so no
   precision is lost. Raw venue messages can also be recorded, but only when
   `storage.record_raw` is on (default off).
4. **Replay.** The replay engine (planned, T10) reads the files for a time
   range, merges them by `event_ts_ns`, moves the `SimulatedClock` to each
   event's time, lets due sleepers run, and re-publishes only the market data
   topics. Speed can be set; `0` means as fast as possible.

**Known exceptions.** Network code (`venues/ws.py`, `venues/http.py`) reads
real time, as AGENTS.md allows. `venues/ratelimit.py` also calls
`time.monotonic()` and `asyncio.sleep()` directly. It is only used on the
live HTTP path, but AGENTS.md does not list it as an exception. This should
be settled before replay is used on HTTP-based venues.

## 8. Module boundaries and `contracts.py`

Modules depend on one another only through the protocols in
`arbiter/contracts.py`. A module that needs a book reads a `BookView`, and it
does not import the book store class. This rule has three effects:

* A module can be tested with a small fake that satisfies the protocol.
* Modules can be built in parallel. The contract is written first.
* The concrete wiring happens in one place (`arbiter.app`, planned T18).

| Protocol | Purpose | Implemented by (planned) | Used by |
|---|---|---|---|
| `BookView` | Latest valid book per instrument, with age and freshness | Book store (T07) | Strategies, execution, API |
| `InstrumentDirectory` | Instruments by venue, base asset or event | Instrument store (T07) | Strategies, API |
| `EventMapping` | Approved cross-venue event groups | Mapping store (T09) | Complete-set strategy |
| `FeeModel` | Trade fees, settlement fees, withdrawal fees | Fee model (T07) | Strategies, execution |
| `FxConverter` | Conversion rates, conversion, depeg check | FX service (T07) | Strategies, risk, API |
| `VenueHealth` | Venue state, latency, quality score | Health monitor (T07) | Strategies, risk, API |
| `BalanceView` | Free balance per venue and asset | Portfolio (T06) | Strategies |
| `Portfolio` | Reserve, release, apply fill, equity, reconcile | Paper portfolio (T06) | Execution, API |
| `RiskEngine` | Pre-trade check, post-trade update, kill switch | Risk manager (T11) | Engine, API |
| `ExecutionEngine` | Execute every leg of an opportunity | Paper execution engine (T06) | Engine |

`Clock` (in `core/clock.py`) is also a protocol and is used the same way.

The strategy plugin base (`strategies/base.py`) follows the same rule. A
`Strategy` gets one `StrategyContext` that holds protocol objects, the clock,
an `IdGenerator`, its own `StrategyConfig` and the report currency. Its hooks are `on_instruments`,
`on_book`, `on_funding` and `on_timer`. Each returns candidate
`Opportunity` objects. A strategy does not deduplicate, check risk or
execute. The tracker, risk and execution do those things.

The venue connector base class (`venues/base.py`) is the second plugin point.
A connector implements `load_instruments()` and `stream()`. It touches the
rest of the platform only through its `ConnectorContext` (bus, clock, venue
config, raw sink).

## 9. Core models

`arbiter/core/models.py` defines every shared data type.

* **Reference data:** `Instrument` (one tradable thing on one venue),
  `EventLink`, `EventGroup` (the same real-world event across venues, with
  its complete set of outcomes and a status of `pending`, `approved` or
  `rejected`).
* **Market data:** `BookUpdate`, `TradeTick`, `FundingUpdate`,
  `VenueStatusUpdate`, `InstrumentUpdate` (described above).
* **Opportunities:** `Leg`, `CostBreakdown` (gross, fees, conversion, latency
  penalty, transfer, funding, other, and the derived `net`), `Opportunity`.
* **Risk and execution:** `RiskDecision`, `Fill`, `LegResult`,
  `ExecutionReport`.
* **Other:** `Alert`.

Models are immutable `msgspec.Struct` values. Their decimal fields are
`Decimal`, and their timestamps are integer nanoseconds ending in `_ns`
([ADR 0006](adr/0006-msgspec-for-events-pydantic-for-config.md)).

## 10. Configuration model

Configuration is read in this order, and later layers win:

1. `backend/config/default.yaml`, which is checked in.
2. `backend/config/local.yaml`, which is git-ignored. An explicit path passed
   to the loader is used in its place.
3. Overrides passed in code (for example from tests or the CLI).

Lists are replaced, not merged. Dictionaries are merged key by key.

Secrets never go in YAML. A venue names the environment variables that hold
its key, such as `api_key_env: THE_ODDS_API_KEY`. The loader reads
`backend/.env` with `override=False`, so a variable already set in the
shell wins over the file. `arbiter.config.loader.secret()` returns `None` for
unset or blank variables.

Validation uses Pydantic models with `extra="forbid"`, so a misspelt key is an
error, not silently ignored. Models are frozen. A validation failure raises
`ConfigError` with the full message. The start-up code (planned, T18) must let
that error stop the process, so a bad configuration never runs.

The top-level sections are:

| Section | Holds |
|---|---|
| `report_ccy`, `log_level`, `log_json` | Reporting currency and logging |
| `venues` | One block per venue: enabled, symbols or selection rules, latency model, fees, key names, venue options |
| `strategies` | One block per strategy: enabled, minimum profit, size cap, cooldown, anomaly limit, strategy parameters |
| `risk` | Limits and breaker settings |
| `execution` | Mode (only `paper`), leg-risk policy, slippage tolerance, reject probability, seed, starting balances |
| `storage` | Data directory, database URL, recording switches, retention |
| `api` | Host, port, allowed CORS origins |
| `alerts` | Minimum severity, throttle, channel secret names |

`python -m arbiter.cli check-config` loads and validates the configuration
and prints the enabled venues, strategies and report currency.

## 11. Logging and correlation

`observability/logging.py` configures `structlog` once at start-up. Logs are
key-value events, and can be written as JSON (`log_json: true`).

The module documents a convention (product requirement F-OPS-02): every log
line about an opportunity passes its id as `correlation_id`, so one search
follows the opportunity from the market event through to the ledger entry.
The logging module states the convention but does not enforce it. The
opportunity code that follows it is planned (T08, T06).
