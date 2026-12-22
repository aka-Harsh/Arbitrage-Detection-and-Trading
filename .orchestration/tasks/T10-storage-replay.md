# T10: Recording, persistence and deterministic replay

**Worker:** Claude Sonnet sub-agent. **Branch:** given at launch.

## Goal
* `storage/recorder.py`: `EventRecorder` subscribes to `*` on the bus and
  writes every event with `encode_event` as gzip JSON lines to
  `<data_dir>/recordings/<YYYY-MM-DD>/events-<HH>.jsonl.gz`, rotating hourly or at
  `rotate_mb`. Flushes on a timer and on shutdown, never blocks the event loop
  (write from a background thread or in batches). `RawRecorder` provides the
  connector `RawSink` writing raw venue messages to
  `<data_dir>/raw/<venue>/<date>.jsonl.gz` when `record_raw` is on.
  Retention: delete days older than `retention_days`.
* `storage/db.py` and `storage/repository.py`: SQLAlchemy 2.0 async models
  and a `Repository` for opportunities (upsert by id, keep latest state),
  execution reports, fills, alerts and periodic equity snapshots. Works with
  the default SQLite URL and with PostgreSQL. Creates tables at start. Query
  methods for the API: recent opportunities with filters, executions, fills,
  equity points, PnL by strategy and venue.
  A `PersistenceService` subscribes to the bus and writes asynchronously in batches.
* `replay/engine.py`: `ReplayEngine` reads recordings for a time range, merges
  files in timestamp order (`event_ts_ns`), advances a `SimulatedClock` to each
  event's time, lets due sleepers run (`await asyncio.sleep(0)` until settled),
  then re-publishes **only market data topics** (`MARKET_DATA_TOPICS`) on the
  bus. Supports speed factor (`0` = as fast as possible) and returns stats.
  Replaying the same input twice must give identical downstream events.
* `replay/backtest.py`: helper that builds a fresh bus and clock for a replay
  run and collects opportunities and execution reports for comparison. The
  orchestrator wires real components in later; test with a stub strategy.

## Files you own
* `backend/src/arbiter/storage/recorder.py`, `db.py`, `repository.py`
* `backend/src/arbiter/replay/engine.py`, `backtest.py`
* `backend/tests/storage/`, `backend/tests/replay/`
* `.orchestration/reports/T10.md`

## Done when
Tests for round-trip recording, rotation, retention, repository queries on
SQLite, replay ordering, determinism and speed handling. Clean `pytest`/`ruff`/`mypy`.
