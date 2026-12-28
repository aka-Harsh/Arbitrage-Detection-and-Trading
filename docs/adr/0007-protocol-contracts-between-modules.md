# 7. Protocol contracts between modules

Status: Accepted

## Context

About ten modules are built in parallel by different workers. If modules
import each other's concrete classes, every change ripples through the code,
tests need the real implementations, and the work cannot be split cleanly.

## Decision

All interfaces between modules are `typing.Protocol` classes in
`backend/src/arbiter/contracts.py`. Examples are `BookView`,
`InstrumentDirectory`, `EventMapping`, `FeeModel`, `FxConverter`,
`VenueHealth`, `BalanceView`, `Portfolio`, `RiskEngine` and `ExecutionEngine`.
Each protocol is `runtime_checkable`.

Rules that follow from this:

* A module depends on `arbiter.contracts` and on the shared models in
  `arbiter.core`. It does not import another module's classes (AGENTS.md,
  golden rule 5).
* The concrete classes are wired together in one place, the runtime module
  (`arbiter.app`, planned T18).
* Tests use small fake objects that satisfy the protocol.
* `contracts.py` is read-only for workers. A change to a protocol is made by the
  orchestrator, because it affects several modules.

The connector base class and the strategy base class follow the same idea. The
connector receives its dependencies through `ConnectorContext`. A strategy
receives a `StrategyContext` made only of protocol objects.

## Consequences

* Modules can be developed and tested separately, and the contract is the
  agreement between them.
* A protocol is a promise about behaviour as well as method names. The
  docstrings state the rules (for example, that `Portfolio.apply_fill` is
  idempotent by fill id). Implementers must keep them.
* Protocols do not check behaviour at run time. Tests and mypy strict mode do
  the checking.
* Some interfaces are not protocols yet, such as the tracker, recorder and
  repository. They can be added to `contracts.py` if more than one module
  comes to depend on them.
