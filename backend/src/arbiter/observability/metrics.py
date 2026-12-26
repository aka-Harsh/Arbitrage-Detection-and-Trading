"""Prometheus metrics for the platform.

All metrics live in a dedicated ``CollectorRegistry`` so that tests and
several services never share global state. ``MetricsService`` subscribes to
every bus topic and turns events into counters, histograms and gauges. Bus
queue statistics are read at scrape time by a custom collector.

Prometheus values are floats. Decimal money and bps values are converted at
this boundary only, for observation; they never flow back into trading logic.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from decimal import Decimal
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, make_asgi_app
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.metrics_core import Metric
from prometheus_client.registry import Collector

from arbiter.bus.bus import EventBus, Subscription, consume
from arbiter.core.enums import VenueState
from arbiter.core.models import Alert, BookUpdate, ExecutionReport, Opportunity, VenueStatusUpdate

FEED_LATENCY_BUCKETS_MS: tuple[float, ...] = (1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000)
EXECUTION_BUCKETS_MS: tuple[float, ...] = (1, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000)
NET_BPS_BUCKETS: tuple[float, ...] = (-100, -50, -20, -10, -5, 0, 5, 10, 20, 50, 100, 200, 500, 1000)

_NS_PER_MS = 1_000_000
_WILDCARD = "*"


def _ms_between(start_ns: int, end_ns: int) -> float | None:
    """Milliseconds from ``start_ns`` to ``end_ns``, or ``None`` if the clocks disagree."""
    delta = end_ns - start_ns
    if delta < 0:
        return None
    return delta / _NS_PER_MS


def _subscription_labels(subs: Iterable[Subscription]) -> Iterator[tuple[str, Subscription]]:
    """Yield a unique label for each subscription, suffixing repeated names with ``#n``."""
    seen: dict[str, int] = {}
    for sub in subs:
        count = seen.get(sub.name, 0) + 1
        seen[sub.name] = count
        yield (sub.name if count == 1 else f"{sub.name}#{count}"), sub


class _BusCollector(Collector):
    """Reports queue depth and drop counts of every bus subscription at scrape time."""

    def __init__(self, bus: EventBus) -> None:
        self._bus = bus

    def collect(self) -> Iterable[Metric]:
        """Build the bus queue gauge and drop counter from current subscription state."""
        depth = GaugeMetricFamily(
            "arbiter_bus_queue_depth",
            "Events waiting in each bus subscription queue.",
            labels=["subscription"],
        )
        dropped = CounterMetricFamily(
            "arbiter_bus_dropped",
            "Events dropped from a bus subscription queue because it was full.",
            labels=["subscription"],
        )
        for label, sub in _subscription_labels(self._bus.subscriptions()):
            depth.add_metric([label], float(len(sub)))
            dropped.add_metric([label], float(sub.stats.dropped))
        return [depth, dropped]


class MetricsService:
    """Consume the bus and keep the platform's Prometheus metrics up to date.

    The wildcard subscription is created at construction, so events published
    before ``run()`` starts are queued rather than lost. Mount ``asgi_app()``
    at ``/metrics`` in the API server.
    """

    def __init__(self, bus: EventBus, registry: CollectorRegistry | None = None) -> None:
        """Create all metrics on ``registry`` (a new registry when omitted)."""
        self.bus = bus
        self.registry = registry if registry is not None else CollectorRegistry()
        self._sub = bus.subscribe(_WILDCARD, "metrics")

        self.bus_events = Counter(
            "arbiter_bus_events_total",
            "Events published on the bus, by topic.",
            ["topic"],
            registry=self.registry,
        )
        self.book_updates = Counter(
            "arbiter_book_updates_total",
            "Order book updates received, by venue.",
            ["venue"],
            registry=self.registry,
        )
        self.opportunities = Counter(
            "arbiter_opportunities_total",
            "Opportunity events published (each update counts), by strategy and status.",
            ["strategy", "status"],
            registry=self.registry,
        )
        self.executions = Counter(
            "arbiter_executions_total",
            "Execution reports, by strategy and status.",
            ["strategy", "status"],
            registry=self.registry,
        )
        self.alerts = Counter(
            "arbiter_alerts_total",
            "Alerts raised, by severity and code.",
            ["severity", "code"],
            registry=self.registry,
        )
        self.venue_state_changes = Counter(
            "arbiter_venue_state_changes_total",
            "Venue status updates, by venue and state.",
            ["venue", "state"],
            registry=self.registry,
        )
        self.feed_latency = Histogram(
            "arbiter_feed_latency_ms",
            "Milliseconds from exchange timestamp to local receive, by venue.",
            ["venue"],
            buckets=FEED_LATENCY_BUCKETS_MS,
            registry=self.registry,
        )
        self.execution_duration = Histogram(
            "arbiter_execution_duration_ms",
            "Milliseconds from execution start to finish, by strategy.",
            ["strategy"],
            buckets=EXECUTION_BUCKETS_MS,
            registry=self.registry,
        )
        self.opportunity_net_bps = Histogram(
            "arbiter_opportunity_net_bps",
            "Net profit of opportunity events in basis points, by strategy.",
            ["strategy"],
            buckets=NET_BPS_BUCKETS,
            registry=self.registry,
        )
        self.venue_up = Gauge(
            "arbiter_venue_up",
            "1 when the venue is healthy, 0 otherwise.",
            ["venue"],
            registry=self.registry,
        )
        self.equity = Gauge(
            "arbiter_equity", "Latest paper account equity in the report currency.", registry=self.registry
        )
        self.realized_pnl = Gauge(
            "arbiter_realized_pnl",
            "Latest realised PnL in the report currency.",
            registry=self.registry,
        )
        self.registry.register(_BusCollector(bus))

    def handle(self, item: Any) -> None:
        """Update metrics for one ``(topic, event)`` pair delivered by the wildcard subscription."""
        topic, event = item
        self.bus_events.labels(topic=str(topic)).inc()
        match event:
            case BookUpdate():
                self.book_updates.labels(venue=event.venue).inc()
                if event.exchange_ts_ns is not None:
                    latency = _ms_between(event.exchange_ts_ns, event.recv_ts_ns)
                    if latency is not None:
                        self.feed_latency.labels(venue=event.venue).observe(latency)
            case Opportunity():
                self.opportunities.labels(strategy=str(event.strategy), status=str(event.status)).inc()
                self.opportunity_net_bps.labels(strategy=str(event.strategy)).observe(float(event.net_profit_bps))
            case ExecutionReport():
                self.executions.labels(strategy=str(event.strategy), status=str(event.status)).inc()
                duration = _ms_between(event.started_ns, event.finished_ns)
                if duration is not None:
                    self.execution_duration.labels(strategy=str(event.strategy)).observe(duration)
            case Alert():
                self.alerts.labels(severity=str(event.severity), code=event.code).inc()
            case VenueStatusUpdate():
                self.venue_state_changes.labels(venue=event.venue, state=str(event.state)).inc()
                self.venue_up.labels(venue=event.venue).set(1 if event.state is VenueState.HEALTHY else 0)
            case _:
                pass

    async def run(self) -> None:
        """Consume the wildcard subscription until cancelled, then release it."""
        try:
            await consume(self._sub, self.handle)
        finally:
            self.bus.unsubscribe(self._sub)

    def set_equity(self, value: Decimal | float) -> None:
        """Record the latest paper account equity."""
        self.equity.set(float(value))

    def set_realized_pnl(self, value: Decimal | float) -> None:
        """Record the latest realised PnL."""
        self.realized_pnl.set(float(value))

    def asgi_app(self) -> Any:
        """Return an ASGI app that serves this service's registry in Prometheus text format."""
        return make_asgi_app(self.registry)
