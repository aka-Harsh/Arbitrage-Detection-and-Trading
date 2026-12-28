# 4. Inject a clock and design for deterministic replay

Status: Accepted

## Context

The product requires that any recorded day can be replayed and gives identical
decisions (product.md F-REC-02 and section 7.3). Code that reads the system
time directly gives different answers each run. So does code that sleeps for
real seconds.

## Decision

* `core/clock.py` defines a `Clock` protocol with `now_ns()` and
  `async sleep(seconds)`.
* `LiveClock` uses the wall clock and `asyncio.sleep`. `SimulatedClock` moves
  only when `advance_to(ts_ns)` is called. Its sleepers wake in deadline order,
  with ties broken by the order in which they started sleeping. Time never
  moves backwards.
* Business logic takes a clock and never calls `time.time()`, `datetime.now()`
  or `asyncio.sleep` with a delay.
* `IdGenerator` takes its time from the caller and can be seeded, so that ids
  are reproducible in a replay.
* Random behaviour (latency jitter, simulated rejects) uses a seeded generator,
  with the seed set in `ExecutionConfig` (default 42).
* The replay engine (planned, T10) reads recorded events in timestamp order,
  advances the `SimulatedClock` to each event, and re-publishes only market data
  topics.
* Network code (`venues/ws.py`, `venues/http.py`) is the one allowed place to
  read real time, because it talks to the outside world.

## Consequences

* Replay tests can run as fast as the CPU allows, with no real waiting.
* Every component needs a clock argument. This is a small cost in every
  constructor.
* Anything that reads wall-clock time in business logic breaks replay. Code
  review and the golden rules in AGENTS.md guard against it.
* `venues/ratelimit.py` reads `time.monotonic()` and sleeps directly. It is on
  the live HTTP path only, but it is not listed as an exception in AGENTS.md.
  This is an open question and is recorded in
  [docs/architecture.md](../architecture.md#7-determinism-and-replay).
* Recording the timestamp of every event (`recv_ts_ns`, `ts_ns`, and so on)
  makes the recorded files large, but they are what makes replay exact.
