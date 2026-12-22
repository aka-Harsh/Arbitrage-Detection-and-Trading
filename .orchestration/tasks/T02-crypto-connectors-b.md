# T02: Crypto connectors B (Kraken, Coinbase, Bitstamp, Gemini)

**Worker:** Claude Sonnet sub-agent. **Branch:** given at launch.

## Goal
Connectors for USD and EUR focused venues, following `docs/guides/adding-a-venue.md`.

| Registry key | Class | Notes |
|---|---|---|
| `kraken` | `KrakenConnector` | WebSocket v2 `book` channel with CRC32 checksum; map `XBT`→`BTC` via `canonical_asset`; instruments from REST `AssetPairs` or v2 `instrument` channel |
| `coinbase` | `CoinbaseConnector` | Advanced Trade public market data WebSocket (`level2` channel, `sequence_num` gap detection). If level2 needs auth, fall back to the public Exchange feed and document what you chose |
| `bitstamp` | `BitstampConnector` | `diff_order_book` with REST snapshot, or full `order_book` channel if simpler and correct |
| `gemini` | `GeminiConnector` | market data v2 `l2` subscription |

Coinbase and Gemini quote in USD: keep `quote="USD"` (and `USDC` where listed).

## Files you own
* `backend/src/arbiter/venues/crypto/kraken.py`, `coinbase.py`, `bitstamp.py`, `gemini.py`
* `backend/tests/venues/test_kraken.py`, `test_coinbase.py`, `test_bitstamp.py`, `test_gemini.py`
* `backend/tests/fixtures/kraken/`, `coinbase/`, `bitstamp/`, `gemini/`
* `.orchestration/reports/T02.md`

## Done when
Same bar as every connector task: unit tests for parsing, sync and resync, a
passing live test per venue (or a clear explanation if a venue is unreachable
from this network), clean `pytest`/`ruff`/`mypy`, report committed.
