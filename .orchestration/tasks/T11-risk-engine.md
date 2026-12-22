# T11: Risk engine

**Worker:** OpenAI Codex. **Branch:** `task/T11-risk-engine`.

## Goal
Create `backend/src/arbiter/risk/engine.py` with class `RiskManager` that
implements the `RiskEngine` protocol in `backend/src/arbiter/contracts.py`.
Read `AGENTS.md` first and follow it exactly.

Constructor: `RiskManager(config: RiskConfig, clock: Clock, health: VenueHealth, fx: FxConverter, report_ccy: str)`.
`RiskConfig` is in `arbiter/config/schema.py`.

`check(opportunity, now_ns) -> RiskDecision` runs every check below and
records each result in `RiskDecision.checks` (name to pass/fail), with a
human-readable reason for each failure:

| Check name | Rule |
|---|---|
| `kill_switch` | rejected while the kill switch is engaged |
| `data_age` | `now_ns - opportunity.data_ts_ns` must be below `max_data_age_ms` |
| `confidence` | `opportunity.confidence >= min_confidence` |
| `venue_health` | every leg's venue state must be `healthy` |
| `circuit_breaker` | no open breaker for the strategy or any leg venue |
| `max_notional` | if `notional > max_notional_per_trade`, approve with `scale = max / notional` (rounded down to 4 places) instead of rejecting |
| `venue_exposure` | current exposure per venue + this trade's notional on that venue ≤ `max_exposure_per_venue` |
| `asset_exposure` | same per base asset with `max_exposure_per_asset` |
| `open_positions` | number of in-flight plus held positions < `max_open_positions` |
| `daily_loss` | today's realised PnL (UTC day) > `-daily_loss_limit` |
| `drawdown` | peak-to-current realised PnL drawdown < `max_drawdown` |
| `depeg` | no leg quote currency is depegged per `fx.is_depegged` |

`approved` is True only when all checks pass.

`on_execution(report)` updates realised PnL (`report.realized_net`), daily
PnL, drawdown, exposures (add on open, remove when the opportunity's legs are
flat), and failure counts. A report with status `failed` or any `leg_risk_*`
counts as a failure for the strategy and each venue. `circuit_breaker_failures`
failures within `circuit_breaker_window_s` opens a breaker for
`circuit_breaker_cooldown_s`. Breaching the daily loss limit or max drawdown
engages the kill switch automatically with a reason.

`engage_kill_switch(reason)`, `release_kill_switch()`, `kill_switch_engaged`,
and `snapshot()` returning the dict shape of `GET /api/risk` in `docs/api.md`
(decimals as strings, times in milliseconds).

All times come from the injected `clock`, never from the system clock.

## Files you own
* `backend/src/arbiter/risk/engine.py`
* `backend/tests/risk/test_engine.py`
* `.orchestration/reports/T11.md`

## Done when
Every check has a passing and a failing test, plus breaker open and close,
auto kill switch and the UTC day rollover. From `backend/`:
`E:/Arbitrage/backend/.venv/Scripts/python.exe -m pytest tests/risk` passes,
and `ruff check`, `ruff format` and `mypy src/arbiter/risk` are clean.
Commit your work on your branch with a Conventional Commit message.
