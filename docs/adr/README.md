# Architecture decision records

This folder holds the architecture decision records (ADRs) for Arbiter. Each
file records one decision, its context, the choice made and its consequences.
The format is described in
[0001](0001-record-architecture-decisions.md). To propose a change to a
decision, write a new ADR that supersedes the old one.

| No. | Title | Status |
|---|---|---|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted |
| [0002](0002-in-process-event-bus.md) | Use an in-process event bus | Accepted |
| [0003](0003-decimal-for-money.md) | Use Decimal for money and quantities | Accepted |
| [0004](0004-injected-clock-and-deterministic-replay.md) | Inject a clock and design for deterministic replay | Accepted |
| [0005](0005-paper-trading-only.md) | Paper trading only | Accepted |
| [0006](0006-msgspec-for-events-pydantic-for-config.md) | Use msgspec for events and Pydantic for configuration | Accepted |
| [0007](0007-protocol-contracts-between-modules.md) | Protocol contracts between modules | Accepted |
| [0008](0008-outcome-contracts-as-unit-payout-prices.md) | Represent outcome contracts as unit-payout prices | Accepted |
| [0009](0009-multi-agent-development-workflow.md) | Develop with a multi-agent workflow | Accepted |

Related documents: [architecture](../architecture.md), [glossary](../glossary.md),
[product vision](../../product.md).
