# T01: Crypto connectors A (Binance, Bybit, OKX)

**Worker:** Claude Sonnet sub-agent. **Branch:** given at launch.

## Goal
Production-quality connectors for Binance, Bybit and OKX spot plus their USDT
perpetuals, following `docs/guides/adding-a-venue.md`.

| Registry key | Class | Products |
|---|---|---|
| `binance` | `BinanceSpotConnector` | spot, diff-depth book with REST snapshot sync (official "manage a local order book" procedure), 24h volume ranking |
| `binance_usdm` | `BinanceUsdmConnector` | USDⓈ-M perpetuals, depth book, funding via `markPrice` stream |
| `bybit` | `BybitSpotConnector` | spot v5 orderbook (snapshot + delta, `u` sequence) |
| `bybit_linear` | `BybitLinearConnector` | linear perps, orderbook + `tickers` funding |
| `okx` | `OkxSpotConnector` | spot `books` channel with CRC32 checksum |
| `okx_swap` | `OkxSwapConnector` | USDT swaps, books + `funding-rate` channel |

Share code inside each file (one module per exchange). Binance connections are
dropped after 24h: set `max_session_s` to about 23h. Respect per-connection
stream limits. Spot and perp instruments must use canonical assets so
`BTCUSDT` spot and the `BTCUSDT` perpetual both have base `BTC`, quote `USDT`.

## Files you own
* `backend/src/arbiter/venues/crypto/binance.py`, `bybit.py`, `okx.py`
* `backend/tests/venues/test_binance.py`, `test_bybit.py`, `test_okx.py`
* `backend/tests/fixtures/binance/`, `bybit/`, `okx/`
* `.orchestration/reports/T01.md`

## Done when
* Unit tests cover parsing, sync, gap or checksum resync and funding.
* A live test per registry key passes: at least one valid book within 15 s.
* `pytest`, `ruff` and `mypy` are clean. Report written and committed.
