# Adding a venue connector

A connector turns one venue's API into normalised events. Every connector
subclasses `arbiter.venues.base.VenueConnector` and lives in
`backend/src/arbiter/venues/<asset class>/<venue>.py`. Its class name and
module are already listed in `arbiter/venues/registry.py`.

## 1. Class attributes

```python
class KrakenConnector(VenueConnector):
    venue_id = "kraken"                  # must match the registry key and config key
    asset_class = AssetClass.CRYPTO
    display_name = "Kraken"
    docs_url = "https://docs.kraken.com/api/"
    requires_credentials = False         # True if public data needs an API key
```

## 2. `load_instruments()`

Fetch the venue's instrument list over REST with `self.http(base_url, rate=...)`
and return `Instrument` objects:

* `symbol` is the venue's own identifier, exactly as its API expects it.
* `base` and `quote` go through `canonical_asset()`, so `XBT` becomes `BTC`.
* Fill in `tick_size`, `lot_size`, `min_qty`, `min_notional` and, for
  derivatives, `contract_size`, `is_inverse`, `settle` and `expiry_ns`.
* Set `active=False` for instruments that are halted, delisted or in
  post-only/cancel-only mode.
* Override `rank_key()` with 24-hour quote volume when the venue provides it,
  so automatic selection subscribes to liquid markets first.

## 3. `stream(instruments)`

Run forever and keep one `L2Book` per instrument valid.

* Use `ResilientWebSocket` from `arbiter.venues.ws`. Subscribe in its
  `on_open` callback, because it reconnects by itself and calls `on_open`
  again every time. Clear every book in `on_open` and resync from scratch.
* Respect the venue's limits on subscriptions per connection and messages per
  second. Split across several sockets if needed (`asyncio.gather`).
* **Sequence numbers**: if the venue provides them, detect gaps. On a gap,
  stop publishing that book, call `self.set_state(VenueState.DEGRADED, ...)`,
  refetch a snapshot and resync.
* **Snapshot plus diff venues** (Binance, KuCoin, Bitget...): buffer deltas,
  fetch the REST snapshot, drop deltas older than the snapshot, then apply the
  rest in order. Follow the venue's documented procedure exactly.
* **Checksums** (Kraken, OKX, Bitfinex, Gate.io...): verify after every update.
  On mismatch, resync. Count mismatches in a log line.
* Truncate each book with `book.truncate(n)` to the depth the venue sends, so
  stale far levels do not linger.
* Publish with `self.publish_book(book, recv_ts_ns)`. It refuses empty or
  crossed books. Call `self.mark_healthy()` once data flows.
* Use the `recv_ts_ns` given by `ResilientWebSocket`, and the venue's own event
  time for `exchange_ts_ns` (converted to nanoseconds) when it exists.
* Optionally call `self.record_raw(channel, message, recv_ts_ns)` for every raw
  message so sessions can be debugged later.
* Perpetuals publish `FundingUpdate` with `rate` per interval, `interval_s`,
  `next_funding_ns`, `mark_price` and `index_price`.
* REST-only sources use `await self.poll_forever(self._poll_once)`.

## 4. Outcome markets (prediction and sports)

Outcome contracts use `kind=InstrumentKind.OUTCOME`, `base="OUTCOME"` and a
quote currency such as `USDC` or `USD`.

* The book price is the **cost of one unit of payout**, between 0 and 1. For a
  bookmaker quoting decimal odds `d`, the ask is `1/d`.
* Prediction markets publish one instrument per outcome (YES and NO
  separately). A Kalshi NO ask is `1 - best YES bid`.
* `event_key` is `"<venue>:<native event or market id>"`. `outcome_key` is the
  normalised outcome (`"YES"`, `"NO"`, team name, `"DRAW"`).
* Put the human-readable question, close time and resolution rules into
  `display_name` and `tags` (for example `("closes:2026-12-31T23:59:59Z",)`)
  so the event matcher can compare platforms.
* Sources that aggregate many bookmakers publish each bookmaker as its own
  venue id: `"<source>.<bookmaker>"`, for example `"theoddsapi.pinnacle"`.

## 5. Tests

Create `backend/tests/venues/test_<venue>.py` and fixtures in
`backend/tests/fixtures/<venue>/` captured from the real API (trim them).
Test at least:

* instrument parsing, including aliases and trading rules,
* snapshot plus delta application and the resulting `BookUpdate`,
* gap or checksum failure triggers a resync and suppresses publishing,
* funding parsing for perpetuals,
* one `@pytest.mark.live` test that runs the connector for about 15 seconds
  against the real venue and asserts at least one valid, uncrossed book.

Run the live test once and paste the result in your report.
