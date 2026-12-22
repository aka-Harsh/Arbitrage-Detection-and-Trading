# Arbiter

**Multi-market arbitrage detection and paper trading platform.**

Arbiter watches crypto exchanges, prediction markets, sports books, stock and
forex feeds in real time, finds arbitrage opportunities, prices every one of
them net of fees, depth, latency and currency conversion, and trades them with
virtual money through a realistic execution simulator.

> Status: under active development. See [`.orchestration/BOARD.md`](.orchestration/BOARD.md).

* Product vision: [product.md](product.md)
* Dashboard API contract: [docs/api.md](docs/api.md)
* Adding a venue: [docs/guides/adding-a-venue.md](docs/guides/adding-a-venue.md)
* Contributor and agent rules: [AGENTS.md](AGENTS.md)

## Quick start

```bash
cd backend
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"   # Windows; use .venv/bin/python elsewhere
.venv/Scripts/python -m pytest
.venv/Scripts/python -m arbiter.cli check-config
```
