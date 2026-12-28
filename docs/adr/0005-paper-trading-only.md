# 5. Paper trading only

Status: Accepted

## Context

The product vision is a locally run research and portfolio platform
(product.md, section 1.3). It is not a trading service for anyone else's money.
The product also states that defaults are conservative and that risky behaviour
must be switched on on purpose (section 1.5). Live trading would bring legal,
licensing and safety obligations that are out of scope.

## Decision

* Execution is simulated. The only execution mode in the configuration schema
  is `paper`: `ExecutionConfig.mode` is `Literal["paper"]`, so any other value
  fails validation.
* The connector framework only reads public or read-only data. The connectors
  in the task cards have no order placement path. Keyed sources are read-only
  as well (for example a Betfair session is used for market data).
* Simulated fills use the book as it looks after the simulated latency, with
  fees, partial fills and random rejects (product F-EXE-02 to F-EXE-09), so the
  paper results are as honest as the model allows.

## Consequences

* Reviewers can run the full system with no money and no exchange accounts.
* Adding live trading later is a new decision. It would need its own ADR, a
  new execution engine behind the existing `ExecutionEngine` protocol, and a
  separate review of safety controls.
* Paper results can overstate real results. The product lists conservative
  latency and fill models as the response (product.md, section 10), and the
  execution quality report (F-EXE-14) compares expected and realised profit.
