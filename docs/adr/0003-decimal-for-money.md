# 3. Use Decimal for money and quantities

Status: Accepted

## Context

Binary floating point cannot represent most decimal values exactly. `0.1 + 0.2`
is not `0.3`. In an arbitrage system, small rounding errors decide whether a
trade is profitable, and they add up across thousands of fills. Product
requirements say the same: "Never use binary floating point for money" (section
5.1) and "Every number has a unit, a currency and a timestamp" (section 1.5).

## Decision

* Prices, sizes, fees, balances, notional values and profit use
  `decimal.Decimal`. The types are declared that way in `core/models.py` and
  `config/schema.py`.
* Venue numbers are parsed from their string form: `Decimal(str(x))`.
  `core/numeric.py` provides `D()`, which converts floats through `repr` so that
  `D(0.1)` is exactly `Decimal("0.1")`, and rejects NaN and infinity.
* Rounding to a venue's tick or lot size uses explicit helpers
  (`floor_to_step`, `ceil_to_step`, `round_to_step`), each with a named rounding
  mode. The product rule is to keep full precision while normalising data and
  to round only when an order is placed (product.md, section 5.1).
* JSON encoding writes decimals as strings (`msgspec` with
  `decimal_format="string"`), and the API keeps them as strings too.
* Floats are used only for scores, confidence and latency, where exactness does
  not matter.

## Consequences

* Arithmetic is exact and results can be compared in tests.
* Code is a little more verbose, and developers must remember to convert
  venue values with `str()` or `D()` first. Nothing stops a float from
  reaching a model field at run time, so the rule is enforced by review and by
  type checks, not by the runtime.
* Decimal arithmetic is slower than floats. At the scale of this platform that
  is not a problem.
* Recorded files and API responses keep full precision.
