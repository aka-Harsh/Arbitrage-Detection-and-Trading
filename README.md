# Arbiter

**Multi-market arbitrage detection and paper trading platform.**

Arbiter streams live order books from crypto exchanges, crypto derivatives,
prediction markets, sports books, stock and forex feeds. It detects four
families of arbitrage, prices every opportunity net of fees, depth, latency
and currency conversion, runs each one through a twelve-check risk engine and
trades it with virtual money through a realistic execution simulator. Every
event is recorded so any session can be replayed deterministically.

![CI](https://github.com/aka-Harsh/Arbitrage-Detection-and-Trading/actions/workflows/ci.yml/badge.svg)

## Highlights

| | |
|---|---|
| **29 venue connectors** | Binance, Bybit, OKX (spot and perpetuals), Kraken, Coinbase, Bitstamp, Gemini, KuCoin, Bitfinex, Gate.io, MEXC, Crypto.com, Bitget, Deribit, Hyperliquid, Polymarket, Kalshi, Manifold, The Odds API, Betfair, Alpaca, Finnhub, OANDA, ECB rates, plus two simulated venues |
| **Order book integrity** | Snapshot plus delta sync, sequence gap detection, CRC32 checksums, crossed-book rejection and automatic resync |
| **Four strategies** | Cross-venue, triangular, funding and basis, and complete-set (prediction market YES/NO pairs and sports surebets) |
| **Honest profit** | Depth walking, per-venue fee schedules (including Kalshi's formula), FX conversion with stablecoin depeg detection and a latency penalty |
| **Paper execution** | Per-leg latency, fills against the book *after* the latency, partial fills, random rejects and unwind, hedge or hold leg-risk policies |
| **Exact accounting** | Double-entry ledger with property-based tests proving it always balances; perpetual margin, funding and outcome settlement |
| **Risk engine** | Kill switch, notional and exposure limits, daily loss and drawdown limits, circuit breakers, data age, confidence and depeg checks |
| **Record and replay** | Every event recorded to compressed JSON lines; replays are deterministic and drive the full pipeline |
| **Observability** | Live React dashboard, REST and WebSocket API, Prometheus metrics and a provisioned Grafana dashboard |
| **Quality** | 694 tests, strict mypy, ruff, CI on every push |

## Quick start

Requirements: Python 3.12, Node 22. Docker is optional (Prometheus and Grafana).

```bash
cd backend
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"      # .venv/bin/python on macOS and Linux

cd ../frontend && npm install && npm run build && cd ../backend

.venv/Scripts/python -m arbiter.cli demo             # offline: two simulated venues, opens http://127.0.0.1:8000
.venv/Scripts/python -m arbiter.cli run              # live: every enabled venue
.venv/Scripts/python -m arbiter.cli run -v binance,kraken,okx --no-trading   # detection only
.venv/Scripts/python -m arbiter.cli replay --start 2026-12-02T10:00 --end 2026-12-02T11:00
.venv/Scripts/python -m arbiter.cli venues           # connector catalogue
```

The dashboard is served at the API address. For frontend development run
`npm run dev` in `frontend/` (it proxies to the API) or `VITE_MOCK=1 npm run dev`
for mock data.

Monitoring stack: `make up`, then Grafana at http://localhost:3000.

### API keys (optional)

Crypto exchanges, Polymarket, Kalshi, Manifold and ECB rates need no keys. To
enable sports, stocks and forex, put free keys in `backend/.env` and enable the
venue in `backend/config/local.yaml`:

```dotenv
THE_ODDS_API_KEY=...
ALPACA_API_KEY=...
ALPACA_API_SECRET=...
FINNHUB_API_KEY=...
OANDA_API_TOKEN=...
OANDA_ACCOUNT_ID=...
BETFAIR_APP_KEY=...
BETFAIR_SESSION_TOKEN=...
```

## Architecture

```mermaid
flowchart LR
    V[29 venue connectors] -->|validated books, funding, status| B((event bus))
    B --> MD[book store, instruments, health, FX]
    B --> S[strategies]
    MD --> S
    S --> T[opportunity tracker]
    T --> R[risk engine]
    R --> X[paper execution]
    X --> L[double-entry ledger]
    B --> REC[recorder] --> RP[replay]
    B --> DB[(SQLite or Postgres)]
    B --> API[REST + WebSocket API] --> UI[React dashboard]
    B --> M[Prometheus metrics] --> G[Grafana]
```

Read more in [docs/architecture.md](docs/architecture.md), the
[decision records](docs/adr/README.md), the [API contract](docs/api.md), the
[venue catalogue](docs/venues.md), the [runbook](docs/runbook.md) and the
[product vision](product.md).

## Repository layout

```
backend/   Python 3.12 platform (src/arbiter) and tests
frontend/  React + TypeScript dashboard
deploy/    Docker Compose for Prometheus, Grafana and TimescaleDB
docs/      Architecture, ADRs, API contract, guides, runbook
.orchestration/  Task cards, worker reports and the task board
tools/     Orchestration scripts
```

## How it was built

Arbiter was built by a coordinated team of AI agents. A Claude Opus
orchestrator designed the foundation and the contracts between modules, then
split the work into task cards. Each worker built its card on its own git
branch and worktree, and the orchestrator reviewed, tested and merged every
branch.

| Worker | Tasks |
|---|---|
| Claude Opus (orchestrator) | Foundation, contracts, runtime wiring, review, integration and live testing |
| Claude Opus | Paper execution engine, double-entry ledger, portfolio |
| Claude Sonnet (10 agents) | 27 venue connectors, market data services, strategies, event matching, storage and replay, API |
| Claude Haiku (2 agents) | Metrics and Grafana, architecture docs and ADRs |
| OpenAI Codex | Risk engine |
| Google Antigravity | React dashboard |
| OpenCode | Manifold and Frankfurter connectors |
| GitHub Copilot | CI, pre-commit and Makefile |

See [.orchestration/BOARD.md](.orchestration/BOARD.md) and the worker reports
in [.orchestration/reports](.orchestration/reports).

## Disclaimer

Arbiter trades virtual money only. It is a research and engineering project,
not financial advice. Respect each venue's terms of service and local law.
