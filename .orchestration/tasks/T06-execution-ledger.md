# T06: Paper execution engine, double-entry ledger and portfolio

**Worker:** Claude Opus sub-agent. **Branch:** given at launch.

## Goal
The money side of the platform. It must be exact, idempotent and deterministic.

### `ledger/ledger.py`: double-entry ledger
* Accounts are `(venue, asset, bucket)` where bucket is `available`,
  `reserved` or `in_transit`, plus system accounts `equity:<asset>` (opening
  balances), `fees:<asset>` and `pnl:<asset>`.
* Every posting is a balanced transaction (sum of debits equals sum of credits
  per asset) with an id. Posting the same transaction id twice is a no-op.
* `trial_balance()` and `reconcile()` return any imbalance.

### `ledger/portfolio.py`: `PaperPortfolio` implementing `contracts.Portfolio`
* Seeds balances from `ExecutionConfig.starting_balances` and
  `default_balances` for each enabled venue.
* `reserve`/`release` by reservation id; reserving more than available fails.
* `apply_fill(fill, instrument)` moves base and quote for spot, applies fees in
  `fee_ccy`, handles outcome contracts (cost now, payout on settlement) and
  perpetual positions (track position size and average entry per venue and
  symbol; margin is the quote notional divided by a configurable leverage,
  default 1). Idempotent by fill id.
* `equity(ccy, fx)` values everything in the report currency.
* `settle_outcome(venue, symbol, won: bool)` and `apply_funding(venue, symbol, rate, mark_price)`
  for outcome settlement and perpetual funding payments.

### `execution/latency.py` and `execution/paper.py`: `PaperExecutionEngine`
Implements `contracts.ExecutionEngine`. For each leg:
1. Reserve the funds needed (quote to buy, base to sell). Fail the leg if not possible.
2. `await clock.sleep(latency)` with latency = venue `base_ms` + seeded random
   jitter (+ measured feed latency when `use_measured`). Legs run concurrently.
3. Read the **current** book from `BookView` and walk depth up to
   `limit_price` adjusted by `slippage_tolerance_bps`. Round qty down to
   `lot_size`. Partial fills are allowed. A stale or missing book rejects the leg.
4. Random rejection with `random_reject_probability` (seeded RNG).
5. Charge the fee via `FeeModel.trade_fee`, emit `Fill`s, apply them to the portfolio,
   release leftover reservations.
6. If legs end unbalanced, apply the `leg_risk_policy`: `unwind` trades the
   excess back at the current book (fills marked `is_unwind=True`), `hedge`
   trades the missing quantity on the best other fresh venue for the same
   base asset, `hold` keeps the position. Record the outcome in the report status.
7. Compute `realized_net` in the report currency from actual fills and fees.
Publish `Fill` and `ExecutionReport` events on the bus.

## Files you own
* `backend/src/arbiter/ledger/ledger.py`, `portfolio.py`
* `backend/src/arbiter/execution/latency.py`, `paper.py`
* `backend/tests/ledger/`, `backend/tests/execution/`
* `.orchestration/reports/T06.md`

## Done when
Property-based tests prove the ledger always balances and fills are
idempotent; execution tests cover full fill, partial fill, price moved during
latency, stale book, random reject, each leg-risk policy and deterministic
results with a fixed seed using `SimulatedClock`. Clean `pytest`/`ruff`/`mypy`.
