# Task board

The orchestrator (Claude Opus) plans, writes contracts, reviews and merges.
Workers each own one task card and one branch.

| Task | Area | Worker | Status |
|---|---|---|---|
| T00 | Foundation: models, bus, clock, config, connector framework, contracts | Orchestrator | Done |
| T01 | Binance, Bybit, OKX spot and perpetual connectors | Claude Sonnet | Merged |
| T02 | Kraken, Coinbase, Bitstamp, Gemini connectors | Claude Sonnet | Merged |
| T03 | KuCoin, Bitfinex, Gate.io, MEXC, Crypto.com, Bitget connectors | Claude Sonnet | Merged |
| T04 | Deribit, Hyperliquid, Polymarket, Kalshi connectors | Claude Sonnet | Merged |
| T05 | The Odds API, Betfair, Alpaca, Finnhub, OANDA connectors | Claude Sonnet | Merged |
| T06 | Paper execution, double-entry ledger, portfolio | Claude Opus | Merged |
| T07 | Book store, instruments, venue health, FX, fee model | Claude Sonnet | Merged |
| T08 | Strategies and opportunity tracker | Claude Sonnet | Merged |
| T09 | Event matching, mapping store, simulated venues | Claude Sonnet | Merged |
| T10 | Recorder, database, replay engine | Claude Sonnet | Merged |
| T11 | Risk engine | OpenAI Codex | Merged |
| T12 | Dashboard frontend | Google Antigravity | Merged |
| T13 | API server | Claude Sonnet | Merged |
| T14 | CI, pre-commit, Makefile | GitHub Copilot | Merged |
| T15 | Manifold and Frankfurter connectors | OpenCode | Merged |
| T16 | Metrics, Docker Compose, Grafana | Claude Haiku | Merged |
| T17 | Architecture docs and ADRs | Claude Haiku | Merged |
| T18 | Runtime wiring, integration, live run | Orchestrator | Done |

## Workflow

1. The orchestrator writes a task card in `tasks/` with exact files and acceptance criteria.
2. The worker gets its own git worktree and branch, so workers never collide.
3. The worker commits on its branch and writes a report in `reports/`.
4. The orchestrator reviews the diff, runs the full test suite and merges, or sends it back.
