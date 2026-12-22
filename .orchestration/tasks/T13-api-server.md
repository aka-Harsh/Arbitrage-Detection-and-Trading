# T13: API server

**Worker:** Claude Sonnet sub-agent. **Branch:** given at launch.

## Goal
Implement every endpoint and the WebSocket in `docs/api.md` with FastAPI.

* `api/services.py`: an `ApiServices` dataclass of the dependencies the API
  reads from, typed with protocols: `BookView`, `InstrumentDirectory`,
  `VenueHealth` (plus its `snapshot()`), `Portfolio`, `RiskEngine`,
  `FxConverter`, `EventMapping` (plus `list`/`decide` methods), the event bus,
  the clock, the app config, and a `QueryRepository` protocol you define for
  history (recent opportunities, executions, equity points, PnL breakdowns,
  alerts). Keep in-memory ring buffers of the latest opportunities, executions
  and alerts fed from the bus, so the API works even without a database.
* `api/serialize.py`: converts models with `to_builtins`, renames every
  `*_ns` key to `*_ms` (integer division), keeps decimals as strings.
* `api/app.py`: `create_app(services) -> FastAPI` with CORS from
  `ApiConfig.cors_origins`, all REST routes under `/api`, `/ws` broadcasting
  bus events and a 2-second `overview` tick, `/metrics` reserved (do not
  implement, the orchestrator mounts Prometheus there).
* WebSocket broadcast must not block the bus: one bounded queue per client,
  slow clients are dropped.

## Files you own
* `backend/src/arbiter/api/services.py`, `serialize.py`, `app.py`, `routes/` (any modules)
* `backend/tests/api/`
* `.orchestration/reports/T13.md`

## Done when
Tests with `fastapi.testclient.TestClient` and fake services cover every
endpoint's shape against `docs/api.md`, the kill switch POST, mapping
decisions, `_ns` to `_ms` conversion and a WebSocket message. Clean
`pytest`/`ruff`/`mypy`.
