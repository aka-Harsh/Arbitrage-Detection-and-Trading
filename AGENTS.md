# Rules for every agent working in this repository

You are one worker on a team building **Arbiter**, a multi-market arbitrage
detection and paper-trading platform. An orchestrator assigned you one task
card in `.orchestration/tasks/`. Read your card, this file and the product
vision in `product.md` before writing code.

## Repository layout

| Path | What lives there |
|---|---|
| `backend/src/arbiter/core/` | Shared models, enums, events, clock, numeric helpers. **Read-only for workers.** |
| `backend/src/arbiter/contracts.py` | Interfaces between modules. **Read-only for workers.** |
| `backend/src/arbiter/bus/` | In-process event bus. **Read-only for workers.** |
| `backend/src/arbiter/config/` | Typed config schema and loader. **Read-only for workers.** |
| `backend/src/arbiter/venues/base.py`, `ws.py`, `http.py`, `ratelimit.py`, `registry.py` | Connector framework. **Read-only for workers.** |
| `backend/src/arbiter/venues/<class>/<venue>.py` | One connector per venue. |
| `backend/src/arbiter/marketdata/` | Order book engine, book store, venue health, FX. |
| `backend/src/arbiter/strategies/` | Arbitrage strategies and the opportunity tracker. |
| `backend/src/arbiter/execution/`, `ledger/`, `risk/` | Paper execution, double-entry ledger, risk engine. |
| `backend/src/arbiter/storage/`, `replay/` | Recording, database persistence, deterministic replay. |
| `backend/src/arbiter/api/` | FastAPI server for the dashboard. |
| `backend/config/default.yaml` | Default configuration. **Read-only for workers.** |
| `backend/tests/` | Tests mirror the source tree. |
| `frontend/` | React + TypeScript dashboard. |
| `docs/` | Architecture decisions, guides, API contract. |

## Golden rules

1. **Only touch the files your task card lists.** If you need a change anywhere
   else, including a new dependency or a change to a read-only file, do not
   make it. Describe it under "Requested changes" in your report.
2. **Money and quantities are `Decimal`.** Never use `float` for prices, sizes,
   fees or balances. Parse venue numbers from their string form:
   `Decimal(str(x))`. Use helpers from `arbiter.core.numeric`.
3. **Time comes from the `Clock`.** Never call `time.time()`, `datetime.now()`
   or `asyncio.sleep(n)` with `n > 0` in business logic. Use `clock.now_ns()`
   and `await clock.sleep(s)` so replays are deterministic. Network code in
   `venues/ws.py` and `venues/http.py` is the only exception.
4. **Use the shared models.** Events and domain objects come from
   `arbiter.core.models`. Asset codes go through
   `arbiter.mapping.assets.canonical_asset`. Do not invent parallel types.
5. **Depend on `arbiter.contracts`, not on other modules' classes.** Test with
   small fakes that satisfy the protocols.
6. **No network access in unit tests.** Use recorded or hand-written fixtures in
   `backend/tests/fixtures/<area>/`. Tests that touch real endpoints must be
   marked `@pytest.mark.live`; they are skipped by default.
7. **Every public function and class has type hints and a short docstring.**
   Code must pass `ruff check`, `ruff format --check` and `mypy` (strict).
8. **Fail safe.** Bad or stale data must never produce an opportunity. When in
   doubt, reject and log a reason.
9. **No secrets in code, config or logs.** Credentials come from environment
   variables named in config.
10. **Keep it real.** No placeholder functions, fake data presented as real, or
    `TODO` stubs. If something cannot be done, say so in your report.

## Commands

Run everything from the `backend/` directory of **your own worktree**. The
shared virtual environment lives in the main checkout; pytest is configured to
import code from your worktree's `src/`, not the main checkout.

```bash
PY=/e/Arbitrage/backend/.venv/Scripts/python.exe     # Git Bash
# PowerShell: $PY = "E:\Arbitrage\backend\.venv\Scripts\python.exe"

$PY -m pytest tests/<your area>            # your tests
$PY -m pytest                              # whole suite, must stay green
$PY -m ruff check src tests && $PY -m ruff format src tests
$PY -m mypy src/arbiter/<your package>     # strict type check
$PY -m pytest -m live tests/venues/test_<venue>.py   # live venue check, needs internet
```

## Git

* Work only on the branch you were given. Commit early, with
  [Conventional Commits](https://www.conventionalcommits.org) such as
  `feat(venues): add Kraken connector with checksum validation`.
* Never push, merge, rebase or touch `main`. The orchestrator reviews and merges.

## Finishing a task

Write `.orchestration/reports/<TASK-ID>.md` containing:

* **Summary**: what you built, in a few sentences.
* **Files**: every file you created or changed.
* **Tests**: what you tested and the final `pytest` result line.
* **Live check**: for connectors, what happened against the real venue.
* **Known limitations**: anything unfinished or uncertain.
* **Requested changes**: edits you need outside your files.

Then commit the report on your branch.
