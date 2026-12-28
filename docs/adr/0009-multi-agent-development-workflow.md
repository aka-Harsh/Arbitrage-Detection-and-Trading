# 9. Develop with a multi-agent workflow

Status: Accepted

## Context

Arbiter is built by one orchestrator and several worker agents. Each worker can
be a different AI model or tool, and none keeps memory between tasks. Without
clear rules, two workers would edit the same file, merge conflicts would be
common, and quality would depend on who happened to pick up a task.

## Decision

* The orchestrator plans the work. It writes a **task card** for each unit of
  work in `.orchestration/tasks/`. A card lists the goal, the exact files the
  worker may touch, and the acceptance criteria.
* The board, `.orchestration/BOARD.md`, shows each task, its worker and its
  status.
* Each worker gets its own **git worktree** and branch (`task/<ID>-<name>`), so
  workers never write to the same folder.
* Shared files are read-only for workers. They include `contracts.py`, the
  `core/` models, the bus, the config schema, the connector framework and
  `default.yaml`. A worker who needs a change there reports it as a requested
  change and does not make it.
* `AGENTS.md` holds the golden rules every worker follows: `Decimal` for money,
  the clock for time, shared models, contracts instead of imports, typed and
  documented code, fail-safe behaviour, no secrets in code, and no placeholders.
* Each worker commits on its branch with Conventional Commit messages, never
  pushes, and writes a report in `.orchestration/reports/<ID>.md` with a
  summary, the files changed, the tests run, any live venue check, known
  limitations and requested changes.
* The orchestrator reviews each diff, runs the whole test suite, and merges or
  sends the work back.

## Consequences

* Work can run in parallel with few merge conflicts, because file ownership is
  explicit.
* Every decision that affects several workers goes through the orchestrator,
  which slows some changes down. The shared contracts change rarely for that
  reason.
* Reports and task cards are the record of what happened. They are kept in the
  repository, so the history of the project is visible to reviewers.
* Workers do not share memory. The rules in `AGENTS.md` and these ADRs are what
  they must read first, so they are kept up to date when a decision changes.
