# Runbook

This runbook says what each alert or failure means, how to confirm it, and
what to do. It is written for the operator of a local run.

Every entry has a **Status** line. It says whether the behaviour is in the
code today or is planned in a task card. Do not rely on a planned behaviour
until its task is merged.

## Where to look

| Question | Where | Status |
|---|---|---|
| Is the process alive? | `GET /api/health` | Planned, T13 |
| Venue state, latency, last update, reconnects | `GET /api/venues`, or the `venue_status` messages on `/ws` | Planned, T13 |
| Risk state, kill switch, circuit breakers | `GET /api/risk` | Planned, T13 |
| Recent alerts | `GET /api/alerts` | Planned, T13 |
| Recent executions and fills | `GET /api/executions` | Planned, T13 |
| Venue and bus metrics | `/metrics` on the API port, Grafana dashboard | Planned, T16 |
| Log lines | Standard output, one line per event. Set `log_json: true` for JSON. | In code |
| Raw venue messages | Files under `data/raw/<venue>/` when `storage.record_raw` is on | Planned, T10 |
| Event recordings | Files under `data/recordings/<date>/` | Planned, T10 |
| Configuration check | `python -m arbiter.cli check-config` | In code |

Log events that exist today, and what they mean:

| Log event | Meaning |
|---|---|
| `subscribing` | A connector has picked its instruments and is about to stream. Includes `count`. |
| `ws_connected` | A WebSocket connection opened. |
| `ws_disconnected` | A WebSocket connection ended. The `reason` field says why, for example `no data for 30.0s`, `handshake rejected with HTTP 429` or `connection closed (1006)`. |
| `connector_failed` | A connector hit an unexpected error. The traceback follows, with the attempt count. |
| `poll_failed` | A REST poll failed. Includes `failures`. |
| `handler_failed` | A bus handler raised an error. The event was skipped and the loop continued. |
| `ws_handler_error` | Message handling raised an error inside the WebSocket client. |

The venue `state` values are listed in the [glossary](glossary.md#part-2-platform-terms).

---

## Venue stale

**What it means.** A venue's book has not been updated for longer than its
freshness threshold (`freshness_ms` in its config block). Stale books never
produce opportunities (product rule F-MD-04). The venue state becomes `stale`.

**How to confirm.**

* `GET /api/venues`: the venue's `state` is `stale`, and `books_fresh` is lower
  than `subscribed`. `last_update_ms` is old.
* Logs: `ws_disconnected` with reason `no data for 30.0s`. The WebSocket client
  treats 30 seconds without a message as a stall (`stall_timeout_s`).
* Check the venue's own status page for an outage.

**What to do.**

1. If the venue's status page reports an incident, wait. The connector
   reconnects by itself and resyncs its books.
2. If the status page is clean, look for a local cause: the internet
   connection, the machine going to sleep, or a proxy.
3. If the venue stays stale for a long time, disable it: set `enabled: false`
   for that venue in `backend/config/local.yaml` and restart. Live enable and
   disable without a restart (F-CON-02) is a product requirement that no task
   card implements yet.

**Status.** The WebSocket stall detection and reconnect are in code
(`venues/ws.py`). The state change to `stale` and the stale alert are planned
in T07 (`HealthMonitor.check`).

---

## Venue failed

**What it means.** The connector stopped with an unexpected error. Its state
is `failed`, and the reason field holds the exception type and message. The
connector retries after a delay: 10, 20, 40, 80, 160 and then 300 seconds, and
it keeps the 300-second delay after that.

**How to confirm.**

* `GET /api/venues`: `state` is `failed`, and `reason` names the error.
* Logs: `connector_failed`, with the attempt number and the traceback.
* Look for a repeating pattern. The same error every attempt means a real
  fault, not a passing glitch.

**What to do.**

1. Read the traceback. Common causes are a changed message format, a removed
   endpoint, or a bad response from the venue.
2. If the venue changed its API, the connector needs a fix. That is a code
   change, so raise it with the orchestrator.
3. If the error is temporary, leave it. The retry loop continues on its own.
4. If it does not recover, disable the venue as described under Venue stale.

Do not confuse `failed` with `disabled`. A venue with missing credentials
goes to `disabled` with the reason `API credentials not configured`, and its
task stops. Fix the environment variable named in the venue's `api_key_env`
or `api_secret_env` (see [venues.md](venues.md)), then restart.

**Status.** The state change and retry loop are in code (`venues/base.py`).
Venue-level alerts are planned (T07, T16).

---

## Rate limited

**What it means.** The venue has told us to slow down, with HTTP 429 or 418,
or the platform's own rate limiter has run out of tokens. The state becomes
`rate_limited`. The platform never exceeds a venue's limits by design (product
F-CON-06), so this usually means a configuration problem, such as too many
symbols or too short a polling interval.

**How to confirm.**

* `GET /api/venues`: `state` is `rate_limited`. The `reason` holds the message.
* Logs: `ws_disconnected` with `handshake rejected with HTTP 429` or `418`, or
  a `RateLimitedError` from an HTTP call.

**What to do.**

1. Do not restart the venue repeatedly. Restarts can make a ban last longer.
2. Wait for the retry time. The connector waits for the venue's `Retry-After`
   value, or 60 seconds when none is given. A WebSocket handshake that is
   refused with 418 or 429 backs off for longer, up to `max_backoff_s`
   (60 seconds by default).
3. Reduce the load on that venue. Lower `max_symbols`, raise `poll_interval_s`
   or subscribe to fewer `symbols`, then restart.
4. If the response was HTTP 418, the IP may be banned. Stop all requests to
   that venue for the time the venue gives, and disable the venue until it is
   clear. Do not work around the limit with another IP or account. The
   product rules forbid it (section 10.1).

**Status.** Rate-limit handling is in code (`venues/http.py`,
`venues/ratelimit.py`, `venues/base.py`). Quota budgets for polled sources
(F-CON-09) are not yet implemented.

---

## Reconciliation mismatch

**What it means.** The ledger does not agree with the simulated venue
balances, or the ledger does not balance. `Portfolio.reconcile()` returns a
list of descriptions of each inconsistency. An empty list means healthy.
Product rules: alert, record the difference, and pause the affected venue
(section 5.9). A ledger that does not balance is critical, and trading stops.

**How to confirm.**

* `GET /api/balances`: compare the totals with what you expect after the
  recent executions (`GET /api/executions`).
* Recent fills: a duplicate fill should never create two ledger entries. If
  two appear, that is a bug.
* The reconcile result is also reported through the alert channel (planned).

**What to do.**

1. Stop new trading. Engage the kill switch (see Kill switch engaged).
2. Note the time and the inconsistency descriptions. Do not edit balances by
   hand.
3. Check the executions around that time for partial, failed or leg-risk
   outcomes, which are the usual source of mismatch.
4. Fix the cause in code, then restart. Fills are idempotent by id, so
   replaying a fill cannot book it twice (product F-ACC-06, and the
   `Portfolio.apply_fill` contract).

**Status.** `Portfolio.reconcile()` is a protocol method, and the ledger is
planned in T06. The pause-per-venue action is not in any task card yet.

---

## Kill switch engaged

**What it means.** All new trading is stopped. Every opportunity fails the
`kill_switch` check. The switch is engaged either by an operator, or
automatically when the daily loss limit or the maximum drawdown is breached.

**How to confirm.**

* `GET /api/risk`: `kill_switch` is `true`, and `kill_switch_reason` says why.
  An automatic engagement gives a reason that names the limit.
* `GET /api/overview`: `kill_switch` is `true`.

**What to do.**

1. Read the reason. For a manual engagement, the reason is what the operator
   wrote.
2. For an automatic engagement, review the day's executions and the P&L by
   strategy and venue (`GET /api/pnl`) before releasing the switch.
3. Releasing the switch does not reset the loss figures. Daily loss uses the
   UTC day, so the `daily_loss` check keeps rejecting trades until the day
   rolls over. A drawdown breach stays until the peak changes.
4. Release with `POST /api/risk/kill-switch` and `engaged` set to `false`, or
   leave it engaged.

**Status.** The kill switch and automatic engagement are planned in T11. The
endpoint is planned in T13.

---

## Circuit breaker open

**What it means.** A breaker has tripped for a venue or a strategy because of
repeated failures. The breaker has a scope (`venue` or `strategy`), a name, an
`until` time and a reason. Opportunities that touch an open breaker fail the
`circuit_breaker` check. Failures are executions with status `failed` or any
`leg_risk_*` status. The default is 3 failures within 300 seconds, which opens
the breaker for 600 seconds.

**How to confirm.**

* `GET /api/risk`: the `breakers` list shows `open: true`, `until_ms` and the
  reason, for example `3 failures in 300s`.
* `GET /api/executions`: the failed or leg-risk reports before the breaker
  opened.

**What to do.**

1. Find the cause in the executions listed. A failing venue usually shows
   rejected legs or a stale book. A failing strategy often has a bad
   parameter.
2. Let the breaker close at `until_ms`. It closes by itself.
3. If the cause is clear and fixed, you may still need to wait. No manual
   reset is in the T11 card. A reset is a request to the orchestrator.

**Status.** Planned in T11. The breaker list is in the `GET /api/risk`
response (planned, T13).

---

## Stablecoin depeg

**What it means.** A stablecoin such as USDT or USDC trades away from its peg
by more than `depeg_threshold_bps` (50 basis points, or 0.5%, by default). The
risk engine's `depeg` check fails for any opportunity whose legs use that
quote currency. Product rule F-RSK-07 says affected strategies are paused and
an alert is sent.

**How to confirm.**

* Check the stablecoin's live price on the venues that quote it. A sustained
  gap of more than 0.5% from $1 is a real depeg.
* In an opportunity's detail (`GET /api/opportunities/{id}`), the `risk.checks`
  block shows `depeg: false` with the reason.

**What to do.**

1. Do nothing to the system. The check clears on its own when the rate comes
   back within the threshold.
2. Read the news for the stablecoin. Depegs can last hours or stay for good.
3. If a depeg persists, consider disabling strategies that depend on that
   quote, by config.

**Important.** The FX service can fall back to the peg when a stablecoin has
no live rate (`assume_pegs`, default `true`). A stablecoin with no live rate
is therefore not reported as depegged. Check that live rates are present for
the stablecoins you trade (`GET /api/prices/{base}`).

**Status.** The `depeg` risk check is planned in T11, and the FX service and
`is_depegged` are planned in T07. The threshold is in `default.yaml`
(`risk.depeg_threshold_bps`) and in code (`config/schema.py`).

---

## Disk filling

**What it means.** The recordings, raw message files or database are using up
the free space on the drive that holds `storage.data_dir` (default `data/`
under `backend/`). A full disk stops the recorder, and then replay data is
lost. Product rule (section 5.10): monitor space, compress, archive, and warn
before the disk is full.

**How to confirm.**

* Check free space on the drive that holds `backend/data`.
* Check the size of `data/recordings/` and `data/raw/`. The recordings
  rotate hourly or at `rotate_mb` (128 MB by default). Raw recordings are
  only written when `record_raw` is on.
* Check whether the old days are being deleted. Retention removes days older
  than `retention_days` (14 by default).

**What to do.**

1. Free space by lowering `storage.retention_days` and restarting. Retention
   then deletes the older days.
2. If raw recordings are on, turn `record_raw` off. It is off by default and
   uses much more space than event recordings.
3. Move old recordings to another drive by hand. Do not delete the newest
   files, because they may be needed for replay.
4. Do not delete the database file to free space while the platform runs.

**Status.** Retention and rotation are planned in T10. Disk-space monitoring
and warnings are required by the product but no task card implements them
yet.

---

## Database unavailable

**What it means.** The database cannot be reached. The default is SQLite at
`data/arbiter.db`, and the other option is PostgreSQL. Product rule (section
5.10): buffer briefly, then pause trading rather than trade without recording.

**How to confirm.**

* The logs show database errors from the persistence service.
* For SQLite, check that `data/arbiter.db` exists, is not locked by another
  process, and that the folder is writable.
* For PostgreSQL, check that the server is running and that `storage.database_url`
  is right.

**What to do.**

1. Fix the cause: restart the database server, free the lock, or correct the
   URL. Restart the platform after the database is back.
2. Recordings are plain files and do not depend on the database. The T10
   design keeps recording while the database is down, so the market data for
   the outage is still kept for replay.

**Status.** The SQLite default is in `config/schema.py`. The persistence
service with batching and the recorder are planned in T10. The rule that trading
pauses when the database is down is a product requirement that no task card
implements yet.
