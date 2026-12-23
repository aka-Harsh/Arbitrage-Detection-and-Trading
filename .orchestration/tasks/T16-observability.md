# T16: Metrics, Prometheus and Grafana

**Worker:** Claude Haiku sub-agent. **Branch:** `task/T16-observability`.

## Goal
* `backend/src/arbiter/observability/metrics.py` using `prometheus_client`
  with a dedicated `CollectorRegistry` (not the global one):
  * counters: `arbiter_bus_events_total{topic}`, `arbiter_book_updates_total{venue}`,
    `arbiter_opportunities_total{strategy,status}`, `arbiter_executions_total{strategy,status}`,
    `arbiter_alerts_total{severity,code}`, `arbiter_venue_state_changes_total{venue,state}`
  * histograms: `arbiter_feed_latency_ms{venue}` (exchange to receive, from
    `BookUpdate.exchange_ts_ns`), `arbiter_execution_duration_ms{strategy}`,
    `arbiter_opportunity_net_bps{strategy}`
  * gauges: `arbiter_bus_queue_depth{subscription}`, `arbiter_bus_dropped_total{subscription}`
    (custom collector reading `EventBus.subscriptions()` stats at scrape time),
    `arbiter_venue_up{venue}` (1 when healthy), `arbiter_equity`, `arbiter_realized_pnl`
  * `class MetricsService(bus, registry=None)` with `async run()` consuming the
    bus (`*` subscription) and updating metrics, `set_equity(value)`,
    `set_realized_pnl(value)`, and `asgi_app()` returning
    `prometheus_client.make_asgi_app(registry)` for mounting at `/metrics`.
* `deploy/docker-compose.yml`: services `prometheus` (scrapes
  `host.docker.internal:8000/metrics` every 5 s, with `extra_hosts:
  host.docker.internal:host-gateway`), `grafana` (anonymous viewer access,
  provisioned datasource and dashboard), and `timescaledb` (image
  `timescale/timescaledb:latest-pg16`) under a `db` profile with a named volume.
* `deploy/prometheus/prometheus.yml`, `deploy/grafana/provisioning/datasources/prometheus.yml`,
  `deploy/grafana/provisioning/dashboards/dashboards.yml`,
  `deploy/grafana/dashboards/arbiter.json`: a dashboard with panels for venue
  up status, feed latency p50/p95 per venue, book update rate, opportunities
  per minute by strategy, executions by status, equity, realised PnL, bus
  queue depth and drops.
* `backend/tests/observability/test_metrics.py`: publish events on a bus,
  run the service briefly, assert metric values via the registry.

## Files you own
The files listed above, `backend/tests/observability/__init__.py` and
`.orchestration/reports/T16.md`.

## Done when
Tests pass, `ruff`/`mypy` clean, `docker compose -f deploy/docker-compose.yml config`
validates (run it if Docker is available, otherwise say so). Commit on your branch.
