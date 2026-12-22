# T03: Crypto connectors C (KuCoin, Bitfinex, Gate.io, MEXC, Crypto.com, Bitget)

**Worker:** Claude Sonnet sub-agent. **Branch:** given at launch.

## Goal
Connectors for six more spot venues, following `docs/guides/adding-a-venue.md`.

| Registry key | Class | Notes |
|---|---|---|
| `kucoin` | `KucoinConnector` | fetch the public WS token via REST `bullet-public` before connecting (use a URL factory), app-level ping, level2 with sequence sync |
| `bitfinex` | `BitfinexConnector` | `book` channel with checksum (`conf` flag), `tUST` style symbols, `UST`→`USDT` alias |
| `gateio` | `GateioConnector` | spot v4 `order_book_update` with snapshot sync, or `order_book` snapshots |
| `mexc` | `MexcConnector` | MEXC spot WebSocket now uses protobuf for market data. If protobuf decoding would need a new dependency, implement REST polling of depth for the top symbols with `poll_forever` instead, and explain in the report |
| `cryptocom` | `CryptocomConnector` | exchange v1 `book` channel |
| `bitget` | `BitgetConnector` | spot v2 `books` channel with checksum |

## Files you own
* `backend/src/arbiter/venues/crypto/kucoin.py`, `bitfinex.py`, `gateio.py`, `mexc.py`, `cryptocom.py`, `bitget.py`
* matching `backend/tests/venues/test_<venue>.py` and `backend/tests/fixtures/<venue>/`
* `.orchestration/reports/T03.md`

## Done when
Unit tests for parsing, sync and resync, a live test per venue (or a clear
explanation if unreachable), clean `pytest`/`ruff`/`mypy`, report committed.
