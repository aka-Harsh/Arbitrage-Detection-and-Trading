# T09: Event matching and simulated venues

**Worker:** Claude Sonnet sub-agent. **Branch:** given at launch.

## Goal
### `mapping/events.py`: `EventMatcher`
Proposes `EventGroup`s matching outcome events across venues (Polymarket,
Kalshi, Manifold, bookmakers from different sources). Uses `rapidfuzz` title
similarity, close-time proximity, outcome compatibility (binary vs binary,
same team names), and keyword guards (numbers and dates in titles must match,
"before"/"by" deadlines must agree). Produces a confidence score and
`warnings` such as differing close times or resolution sources. Never
auto-approves below the configured confidence; even above it, groups with
warnings stay `pending`.

### `mapping/store.py`: `MappingStore` implementing `contracts.EventMapping`
Holds groups with status `pending`/`approved`/`rejected`, persisted as JSON at
`<data_dir>/mappings.json` (atomic write via temp file and rename). Remembers
rejections so the matcher never proposes them again. Methods for the API:
`list(status)`, `decide(id, approve: bool)`, and `upsert_proposals(groups)`.

### `venues/simulated.py`: synthetic venues for demos and tests
`SimAlphaConnector` (`sim_alpha`) and `SimBetaConnector` (`sim_beta`) produce
realistic random-walk books for their configured symbols (BTCUSDT, ETHUSDT)
with a shared seeded mid price so the two venues stay close, plus occasional
injected dislocations large enough to be a real arbitrage after fees. Use the
connector `Clock` for timing so they also work under replay. Fully offline.

## Files you own
* `backend/src/arbiter/mapping/events.py`, `store.py`
* `backend/src/arbiter/venues/simulated.py`
* `backend/tests/mapping/`, `backend/tests/venues/test_simulated.py`
* `.orchestration/reports/T09.md`

## Done when
Matcher tests with realistic Polymarket/Kalshi style titles (true matches,
near-misses with different dates or thresholds), store persistence and
decisions, simulated venue determinism with a seed. Clean `pytest`/`ruff`/`mypy`.
