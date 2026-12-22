# T15: Manifold and Frankfurter connectors

**Worker:** OpenCode (free model). **Branch:** `task/T15-manifold-frankfurter`.

Read `AGENTS.md` and `docs/guides/adding-a-venue.md` first. Study an existing
connector pattern in `backend/src/arbiter/venues/base.py` before starting.

## 1. `backend/src/arbiter/venues/fx/frankfurter.py`
Class `FrankfurterConnector(VenueConnector)` with `venue_id = "frankfurter"`,
`asset_class = AssetClass.FX`, `requires_credentials = False`.
* `load_instruments()`: one `Instrument` per pair `USD/<ccy>` for every
  currency in the venue config `quotes` except USD, kind
  `InstrumentKind.FX_PAIR`, symbol like `USDEUR`, base `USD`, quote `EUR`.
* `stream()`: `await self.poll_forever(self._poll_once)`. Each poll GETs
  `https://api.frankfurter.app/latest?from=USD` and publishes for each pair a
  `BookUpdate` with one bid and one ask both equal to the rate (size
  `1000000`), `exchange_ts_ns` from the response date at 16:00 UTC.

## 2. `backend/src/arbiter/venues/prediction/manifold.py`
Class `ManifoldConnector(VenueConnector)` with `venue_id = "manifold"`,
`asset_class = AssetClass.PREDICTION`.
* `load_instruments()`: GET `https://api.manifold.markets/v0/search-markets`
  for open BINARY markets sorted by liquidity (limit `max_symbols`). For each
  market create two `OUTCOME` instruments, symbols `<id>:YES` and `<id>:NO`,
  base `OUTCOME`, quote `MANA`, `event_key="manifold:<id>"`, `outcome_key`
  `YES` or `NO`, `display_name` = question, tag `closes:<ISO time>`.
* `stream()`: poll each market's `probability` and publish a one-level book
  per outcome: YES ask = probability, NO ask = 1 − probability, bids 0.01 lower,
  size `100`. Use `Decimal(str(...))` for every number.

## Tests
`backend/tests/venues/test_frankfurter.py` and `test_manifold.py` with JSON
fixtures in `backend/tests/fixtures/frankfurter/` and `fixtures/manifold/`,
covering parsing and the published books. Mock the HTTP client; no network.
Run from `backend/`:
`E:/Arbitrage/backend/.venv/Scripts/python.exe -m pytest tests/venues/test_frankfurter.py tests/venues/test_manifold.py`
and `ruff check` on your files.

Write `.orchestration/reports/T15.md` and commit on your branch.
