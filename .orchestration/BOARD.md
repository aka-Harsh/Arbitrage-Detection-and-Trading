# Task board

The orchestrator (Claude Opus) plans, writes contracts, reviews and merges.
Workers each own one task card and one branch.

| Task | Area | Worker | Status |
|---|---|---|---|
| T00 | Foundation: models, bus, clock, config, connector framework, contracts | Orchestrator | Done |
| T01 | Binance, Bybit, OKX spot and perpetual connectors | Claude Sonnet | In progress |
| T02 | Kraken, Coinbase, Bitstamp, Gemini connectors | Claude Sonnet | In progress |
| T03 | KuCoin, Bitfinex, Gate.io, MEXC, Crypto.com, Bitget connectors | Claude Sonnet | In progress |
| T04 | Deribit, Hyperliquid, Polymarket, Kalshi connectors | Claude Sonnet | In progress |
| T05 | The Odds API, Betfair, Alpaca, Finnhub, OANDA connectors | Claude Sonnet | In progress |
| T06 | Paper execution, double-entry ledger, portfolio | Claude Opus | In progress |
| T07 | Book store, instruments, venue health, FX, fee model | Claude Sonnet | In progress |
| T08 | Strategies and opportunity tracker | Claude Sonnet | In progress |
| T09 | Event matching, mapping store, simulated venues | Claude Sonnet | In progress |
| T10 | Recorder, database, replay engine | Claude Sonnet | In progress |
| T11 | Risk engine | OpenAI Codex | In progress |
| T12 | Dashboard frontend | Google Antigravity | In progress |
| T13 | API server | Claude Sonnet | In progress |
| T14 | CI, pre-commit, Makefile | GitHub Copilot | In progress |
| T15 | Manifold and Frankfurter connectors | OpenCode | In progress |
| T16 | Metrics, Docker Compose, Grafana | Claude Haiku | Queued |
| T17 | Architecture docs and ADRs | Claude Haiku | Queued |
| T18 | Runtime wiring, integration, live run | Orchestrator | Queued |

## Workflow

1. The orchestrator writes a task card in `tasks/` with exact files and acceptance criteria.
2. The worker gets its own git worktree and branch, so workers never collide.
3. The worker commits on its branch and writes a report in `reports/`.
4. The orchestrator reviews the diff, runs the full test suite and merges, or sends it back.
