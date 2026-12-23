# T17: Architecture documentation and decision records

**Worker:** Claude Haiku sub-agent. **Branch:** `task/T17-docs`.

## Goal
Write clear, accurate documentation for engineers joining the project. Read
the actual code in `backend/src/arbiter/` (core, bus, contracts, config,
venues framework, strategies/base) so every statement matches reality. Use
Mermaid diagrams (GitHub renders them).

1. `docs/architecture.md`: purpose, system context diagram (venues to
   connectors to bus to services to strategies to tracker to risk to execution
   to ledger, plus recorder, persistence, API, dashboard), the event types and
   topics table, the opportunity lifecycle as a state diagram, threading and
   async model (single asyncio process, bounded queues, conflation), how
   determinism and replay work, module boundaries via `contracts.py`, and the
   configuration model.
2. Architecture decision records in `docs/adr/` using the Michael Nygard
   format (Title, Status: Accepted, Context, Decision, Consequences):
   `0001-record-architecture-decisions.md`, `0002-in-process-event-bus.md`,
   `0003-decimal-for-money.md`, `0004-injected-clock-and-deterministic-replay.md`,
   `0005-paper-trading-only.md`, `0006-msgspec-for-events-pydantic-for-config.md`,
   `0007-protocol-contracts-between-modules.md`, `0008-outcome-contracts-as-unit-payout-prices.md`,
   `0009-multi-agent-development-workflow.md`, and `docs/adr/README.md` indexing them.
3. `docs/glossary.md`: the glossary from `product.md` section 11, extended
   with platform terms (conflation, worktree, contract, tracker, complete set).
4. `docs/runbook.md`: for each alert and failure (venue stale, venue failed,
   rate limited, reconciliation mismatch, kill switch engaged, circuit breaker
   open, stablecoin depeg, disk filling, database unavailable) what it means,
   how to confirm it and what to do.
5. `docs/venues.md`: catalogue of every venue in `backend/src/arbiter/venues/registry.py`
   with asset class, default enabled state and fees from `backend/config/default.yaml`,
   and whether an API key is needed.

## Files you own
Only the documentation files listed above and `.orchestration/reports/T17.md`.

## Done when
All files written, factually consistent with the code, links between docs
work. Commit on your branch.
