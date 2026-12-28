# 8. Represent outcome contracts as unit-payout prices

Status: Accepted

## Context

Prediction market shares and sports bets are both "pay 1 if this outcome
happens, otherwise 0". Their prices are quoted differently:

* A prediction market lists a YES price between 0 and 1 (or cents from 0 to 100).
* A bookmaker lists decimal odds, for example 2.5, or American or fractional
  odds.
* A betting exchange lists back and lay prices.

To compare them, one representation is needed. Without one, a YES price cannot
be checked against decimal odds on the same outcome.

## Decision

Every outcome contract is an `Instrument` with `kind = InstrumentKind.OUTCOME`
and `base = "OUTCOME"`. Its book price is **the cost of one unit of payout**:
a number between 0 and 1 that is the price to pay 1 unit of quote currency
for a payout of 1 if the outcome happens.

* A bookmaker's decimal odds `d` become a price of `1 / d`. Odds 2.5 give a
  price of 0.4 (`InstrumentKind.OUTCOME` docstring).
* A prediction market's YES price is used as is. Its NO price is `1 - YES`.
  Kalshi publishes NO asks as `1 - best YES bid` (docs/guides/adding-a-venue.md).
* Cents are divided by 100 when a connector parses them.
* A set of outcomes for one real-world event is an `EventGroup`. Its
  `outcomes` must be complete and mutually exclusive. Buying every outcome once
  guarantees one payout, so the sum of the cheapest asks is the cost of a
  guaranteed payout. The complete-set strategy checks that sum (T08).
* `event_key` identifies the event on a venue, and `outcome_key` the normalised
  outcome (`YES`, `NO`, a team name, or `DRAW`).

Fees on winnings are kept apart from trading fees. `FeeModel.settlement_fee`
charges on the payout, for example Betfair's commission.

## Consequences

* One strategy, the complete-set strategy, covers prediction market pairs and
  sports surebets.
* Connectors must convert the venue's price format to the unit-payout form
  before publishing. Mistakes here would produce false opportunities, so each
  connector's tests check its conversion.
* Groups whose outcomes are not exhaustive must never be combined. The matcher
  and the strategy both need to enforce that.
* Outcomes with a very low implied probability have prices close to zero. One
  tick is then a large percentage of the price, so tick size and minimum order
  rules must be applied per instrument. Very large net edges are also treated
  as probable data errors by the anomaly limit (`max_anomaly_bps`).
