# Dashboard API contract

The backend serves this API at `http://127.0.0.1:8000`. The frontend and the
backend are built against this document; change it only through the
orchestrator.

## Conventions

* JSON everywhere. Decimal values are **strings** (`"64250.12"`) so no
  precision is lost. Floats are only used for scores, latency and confidence.
* Timestamps are **integer milliseconds** since the Unix epoch and end in
  `_ms`. Internally the backend uses nanoseconds (`_ns`); the API converts
  every `*_ns` key to `*_ms`.
* Lists are newest first unless stated otherwise.
* Errors use FastAPI's default shape: `{"detail": "message"}`.

## REST endpoints

### `GET /api/health`
```json
{"status": "ok", "version": "0.1.0", "uptime_s": 1234.5, "kill_switch": false, "mode": "live", "started_at_ms": 1764650000000}
```
`mode` is `"live"` or `"replay"`.

### `GET /api/overview`
```json
{
  "ccy": "USD",
  "equity": "100523.11",
  "starting_equity": "100000.00",
  "pnl_today": "23.11",
  "pnl_total": "523.11",
  "opportunities_active": 4,
  "opportunities_today": 812,
  "executions_today": 37,
  "win_rate": 0.81,
  "venues_healthy": 12,
  "venues_total": 14,
  "kill_switch": false
}
```

### `GET /api/venues`
```json
[{
  "venue": "kraken", "display_name": "Kraken", "asset_class": "crypto",
  "state": "healthy", "reason": null,
  "latency_ms": 84.2, "quality": 0.98, "msg_rate": 41.5,
  "instruments": 712, "subscribed": 30, "books_fresh": 29,
  "last_update_ms": 1764650001234, "reconnects": 1
}]
```
`state` is a `VenueState` value: `disabled`, `starting`, `connecting`,
`syncing`, `healthy`, `degraded`, `stale`, `rate_limited`, `maintenance`,
`disconnected`, `failed`.

### `GET /api/opportunities?status=&strategy=&limit=100`
List of opportunities:
```json
[{
  "id": "opp_mk2x9a_k3j2ds", "key": "cross_venue:BTC:binance>kraken",
  "strategy": "cross_venue", "status": "executed",
  "legs": [
    {"venue": "binance", "symbol": "BTCUSDT", "side": "buy", "qty": "0.0150", "price": "64250.10",
     "limit_price": "64251.00", "quote": "USDT", "fee_rate": "0.001"}
  ],
  "ccy": "USD", "notional": "963.75",
  "costs": {"gross": "4.10", "fees": "2.41", "conversion": "0.05", "latency_penalty": "0.30",
            "transfer": "0", "funding": "0", "other": "0"},
  "net_profit": "1.34", "net_profit_bps": "13.9", "confidence": 0.82,
  "detected_ms": 1764650001234, "data_ts_ms": 1764650001100, "updated_ms": 1764650001300,
  "expires_ms": null, "reason": null, "meta": {"pair": "BTC/USD"}
}]
```
`status` is one of `detected`, `rejected`, `approved`, `executing`,
`executed`, `missed`, `expired`. `strategy` is one of `cross_venue`,
`triangular`, `funding`, `complete_set`.

### `GET /api/opportunities/{id}`
```json
{"opportunity": { ... as above ... },
 "execution": { ... ExecutionReport or null ... },
 "risk": {"approved": true, "checks": {"kill_switch": true, "max_notional": true}, "reasons": [], "scale": "1"}}
```

### `GET /api/executions?limit=100`
```json
[{
  "opportunity_id": "opp_...", "strategy": "cross_venue", "status": "completed",
  "legs": [{"leg_index": 0, "status": "filled", "requested_qty": "0.015", "filled_qty": "0.015",
            "avg_price": "64250.40", "reason": null}],
  "fills": [{"id": "fill_...", "opportunity_id": "opp_...", "leg_index": 0, "venue": "binance",
             "symbol": "BTCUSDT", "side": "buy", "qty": "0.015", "price": "64250.40", "fee": "0.96",
             "fee_ccy": "USDT", "liquidity": "taker", "ts_ms": 1764650001500, "is_unwind": false}],
  "ccy": "USD", "expected_net": "1.34", "realized_net": "1.02",
  "started_ms": 1764650001300, "finished_ms": 1764650001520, "notes": []
}]
```
`status` is one of `completed`, `partial`, `failed`, `leg_risk_unwound`,
`leg_risk_hedged`, `leg_risk_held`.

### `GET /api/balances`
```json
{"ccy": "USD", "equity": "100523.11",
 "venues": {"binance": {"USDT": {"total": "10012.4", "available": "9012.4", "reserved": "1000", "value": "10011.9"}}}}
```

### `GET /api/pnl`
```json
{"ccy": "USD",
 "points": [{"ts_ms": 1764650000000, "equity": "100000", "realized": "0"}],
 "by_strategy": {"cross_venue": "412.10", "triangular": "55.00"},
 "by_venue": {"binance": "120.00"},
 "costs": {"fees": "812.10", "latency_penalty": "40.11", "failed_legs": "12.00"}}
```
`points` is oldest first, at most 500 points.

### `GET /api/risk`
```json
{"kill_switch": false, "kill_switch_reason": null,
 "limits": {"max_notional_per_trade": "1000", "daily_loss_limit": "250", "max_drawdown": "1000"},
 "usage": {"daily_pnl": "23.11", "drawdown": "0", "open_positions": 2,
           "exposure_by_venue": {"binance": "1500"}, "exposure_by_asset": {"BTC": "963"}},
 "breakers": [{"scope": "venue", "name": "gateio", "open": true, "until_ms": 1764650601234, "reason": "3 failures in 300s"}]}
```

### `POST /api/risk/kill-switch`
Body `{"engaged": true, "reason": "manual"}`. Returns the same shape as `GET /api/risk`.

### `GET /api/funding`
```json
[{"venue": "bybit_linear", "symbol": "BTCUSDT", "base": "BTC", "rate": "0.0001", "interval_s": 28800,
  "annualised_pct": "10.95", "next_funding_ms": 1764662400000, "mark_price": "64251.2"}]
```

### `GET /api/prices/{base}?kind=spot`
Cross-venue price matrix for one canonical base asset, such as `BTC`:
```json
{"base": "BTC", "ccy": "USD",
 "rows": [{"venue": "kraken", "symbol": "XBT/USD", "quote": "USD", "bid": "64240.1", "ask": "64241.0",
           "bid_ccy": "64240.1", "ask_ccy": "64241.0", "age_ms": 120, "fresh": true}]}
```
`bid_ccy` and `ask_ccy` are converted to the report currency, or `null` when no rate is known.

### `GET /api/books/{venue}/{symbol}`
Latest `BookUpdate`: `{"venue", "symbol", "bids": [["price","size"], ...], "asks": [...], "recv_ts_ms", "exchange_ts_ms", "seq"}`.

### `GET /api/mappings?status=pending`
```json
[{"id": "map_...", "canonical_event": "evt:fed-cut-dec-2026", "status": "pending", "confidence": 0.86,
  "legs": [{"venue": "polymarket", "event_key": "polymarket:0xabc", "title": "Fed cuts rates in December?",
            "outcomes": ["YES", "NO"], "close_ms": 1766000000000, "rules": "Resolves YES if ..."}],
  "warnings": ["close times differ by 6h"]}]
```
`status` is `pending`, `approved` or `rejected`.

### `POST /api/mappings/{id}`
Body `{"decision": "approve"}` or `{"decision": "reject"}`. Returns the updated mapping.

### `GET /api/alerts?limit=100`
```json
[{"severity": "warning", "code": "venue_stale", "message": "gateio book BTC_USDT stale for 12s",
  "ts_ms": 1764650001234, "venue": "gateio", "context": {}}]
```

### `GET /api/config`
The effective configuration with every value whose key ends in `_env` removed.

## WebSocket `GET /ws`

Server pushes JSON messages shaped `{"type": "...", "data": {...}}`:

| type | data | when |
|---|---|---|
| `opportunity` | an opportunity | created or status changed |
| `execution` | an execution report | trade finished |
| `venue_status` | `{"venue", "state", "reason", "ts_ms"}` | venue health changed |
| `alert` | an alert | alert raised |
| `overview` | same as `GET /api/overview` | every 2 seconds |

The client sends nothing. It reconnects with backoff if the socket drops.
