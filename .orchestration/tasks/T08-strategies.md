# T08: Strategies and the opportunity tracker

**Worker:** Claude Sonnet sub-agent. **Branch:** given at launch.

## Goal
Implement the four strategy families against `arbiter.strategies.base` and
`arbiter.contracts`, plus the tracker that turns candidates into a clean
opportunity lifecycle. Test with small fakes of the protocols.

* `strategies/pricing.py`: shared helpers: walk depth for a target size,
  round to lot size, apply fees, convert to the report currency, latency
  penalty (`notional × recent volatility over the venues' latency`, use the
  spread as a volatility proxy when no history exists), confidence score from
  data age, venue quality, depth coverage and mapping confidence.
* `strategies/cross_venue.py`: `CrossVenueStrategy`. For a book update, find
  every other fresh venue with the same base asset and instrument kind. Convert
  both books to the report currency (`FxConverter`; skip when no rate). For buy
  on A and sell on B, find the size that maximises net profit within
  `max_notional`, depth, and `BalanceView` balances (quote on A, base on B),
  after taker fees on both legs and conversion. Emit when net profit and bps
  pass the thresholds.
* `strategies/triangular.py`: `TriangularStrategy`. Per venue, precompute every
  3-asset cycle from spot instruments (`max_cycle_len` param, 3 required, 4
  optional). On a book update, re-evaluate only cycles containing that
  instrument. Use the correct side per leg, depth, fees on every leg, and lot
  sizes and minimum notional on every leg.
* `strategies/funding.py`: `FundingStrategy`. From `FundingUpdate`s, find
  spot-perp and perp-perp pairs where annualised funding net of round-trip
  fees over `hold_hours` beats `min_annualised_pct`. Emit a two-leg
  opportunity with `meta` holding the expected funding and holding period.
* `strategies/complete_set.py`: `CompleteSetStrategy`. Groups outcome
  instruments by identical `event_key` (one aggregator, many bookmakers) and
  by approved `EventGroup`s from `ctx.events`. If the cheapest ask for every
  canonical outcome sums below 1 after fees (including settlement fees on the
  winning leg), stake so each outcome pays the same amount and emit. Never
  combine groups whose outcomes are not exhaustive.
* `strategies/tracker.py`: `OpportunityTracker`. Assigns ids, deduplicates by
  `key` (updates in place and keeps the best seen), applies `cooldown_s`
  after an execution or failure, rejects anomalies above `max_anomaly_bps`,
  expires opportunities whose books changed so they no longer qualify, and
  records duration and peak profit in `meta`. Every state change publishes an
  `Opportunity` event on the bus.

## Files you own
* `backend/src/arbiter/strategies/pricing.py`, `cross_venue.py`, `triangular.py`, `funding.py`, `complete_set.py`, `tracker.py`
* `backend/tests/strategies/`
* `.orchestration/reports/T08.md`

## Done when
Tests cover profitable and unprofitable cases, stale data rejection, fee and
rounding edge cases, quote-currency conversion, depth-limited sizing,
insufficient balance, non-exhaustive outcome sets, tracker dedupe, cooldown,
anomaly and expiry. Clean `pytest`/`ruff`/`mypy`.
