# T07: Market data services, fee model and currency conversion

**Worker:** Claude Sonnet sub-agent. **Branch:** given at launch.

## Goal
Implement the read-side services every strategy depends on.

* `marketdata/bookstore.py`: `BookStore` implementing `contracts.BookView`.
  Subscribes to `Topic.BOOK`, keeps the latest book per instrument, freshness
  from each venue's `freshness_ms`. Drops a venue's books when it reports
  `disconnected`, `failed` or `stale`.
* `marketdata/instruments.py`: `InstrumentStore` implementing
  `contracts.InstrumentDirectory` from `InstrumentUpdate` events (a new update
  replaces the venue's previous list). `by_event` groups outcome instruments
  by `event_key`.
* `marketdata/health.py`: `HealthMonitor` implementing `contracts.VenueHealth`.
  Tracks venue state from `VenueStatusUpdate`, rolling median latency
  (exchange to receive), message rate, a 0–1 quality score from gaps, resyncs,
  staleness and disconnects. A periodic `check(now_ns)` marks venues whose
  books all went stale as `stale` and publishes `VenueStatusUpdate` and an `Alert`.
  Also expose a `snapshot()` dict per venue with the fields in `docs/api.md` `GET /api/venues`.
* `marketdata/fx.py`: `FxService` implementing `contracts.FxConverter`.
  Rates from live books of stablecoin and fiat pairs (USDT/USD, USDC/USD,
  EUR/USD, BTC/USD...), from `fx_pair` instruments, and inverse and two-hop
  conversions through USD. Same currency returns 1. A stablecoin with no live
  rate falls back to its peg only if config allows (`assume_pegs`, default
  True, with a confidence flag). `is_depegged` compares live rates to the peg
  with the risk `depeg_threshold_bps`.
* `fees/model.py`: `ConfiguredFeeModel` implementing `contracts.FeeModel` from
  each venue's `FeeConfig`, including Kalshi's formula when
  `options.fee_formula == "kalshi"`: fee = ceil to the cent of
  `0.07 × contracts × price × (1 − price)`, and settlement fees on winnings
  (Betfair commission).

## Files you own
* `backend/src/arbiter/marketdata/bookstore.py`, `instruments.py`, `health.py`, `fx.py`
* `backend/src/arbiter/fees/model.py`
* `backend/tests/marketdata/test_bookstore.py`, `test_instruments.py`, `test_health.py`, `test_fx.py`, `backend/tests/fees/`
* `.orchestration/reports/T07.md`

## Done when
All behaviours unit tested with the bus and `SimulatedClock`, clean
`pytest`/`ruff`/`mypy`, report committed.
