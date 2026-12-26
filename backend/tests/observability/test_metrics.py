"""Tests for the Prometheus metrics service."""

from __future__ import annotations

import asyncio
import contextlib
from decimal import Decimal
from typing import Any

from prometheus_client import CollectorRegistry, generate_latest

from arbiter.bus.bus import EventBus
from arbiter.core.enums import (
    ExecutionStatus,
    LegStatus,
    OpportunityStatus,
    Severity,
    Side,
    StrategyKind,
    VenueState,
)
from arbiter.core.events import topic_for
from arbiter.core.models import (
    Alert,
    BookUpdate,
    CostBreakdown,
    ExecutionReport,
    LegResult,
    Opportunity,
    TradeTick,
    VenueStatusUpdate,
)
from arbiter.observability.metrics import MetricsService

T0 = 1_750_000_000_000_000_000
MS = 1_000_000


def _book(venue: str = "alpha", latency_ms: float | None = 5.0) -> BookUpdate:
    exchange_ts = None if latency_ms is None else T0 - int(latency_ms * MS)
    return BookUpdate(
        venue=venue,
        symbol="BTCUSDT",
        bids=((Decimal("100"), Decimal("1")),),
        asks=((Decimal("101"), Decimal("1")),),
        recv_ts_ns=T0,
        exchange_ts_ns=exchange_ts,
    )


def _opportunity(strategy: StrategyKind = StrategyKind.CROSS_VENUE, net_bps: str = "25") -> Opportunity:
    return Opportunity(
        id="op-1",
        key="k-1",
        strategy=strategy,
        status=OpportunityStatus.DETECTED,
        legs=(),
        ccy="USD",
        notional=Decimal("1000"),
        costs=CostBreakdown(gross=Decimal("3")),
        net_profit=Decimal("2.5"),
        net_profit_bps=Decimal(net_bps),
        confidence=0.9,
        detected_ns=T0,
        data_ts_ns=T0,
    )


def _execution(status: ExecutionStatus, duration_ms: int) -> ExecutionReport:
    return ExecutionReport(
        opportunity_id="op-1",
        strategy=StrategyKind.CROSS_VENUE,
        status=status,
        legs=(
            LegResult(
                leg_index=0,
                status=LegStatus.FILLED,
                requested_qty=Decimal("1"),
                filled_qty=Decimal("1"),
                avg_price=Decimal("100"),
            ),
        ),
        fills=(),
        ccy="USD",
        expected_net=Decimal("2"),
        realized_net=Decimal("1.9"),
        started_ns=T0,
        finished_ns=T0 + duration_ms * MS,
    )


def _value(registry: CollectorRegistry, name: str, labels: dict[str, str] | None = None) -> float | None:
    return registry.get_sample_value(name, labels or {})


async def _drain(service: MetricsService, expected_delivered: int) -> None:
    """Yield to the loop until the service has consumed ``expected_delivered`` items."""
    for _ in range(1000):
        if service._sub.stats.delivered >= expected_delivered:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"metrics service consumed {service._sub.stats.delivered} of {expected_delivered}")


def _feed(service: MetricsService, bus: EventBus, events: list[Any]) -> None:
    """Publish events on the bus and process them synchronously through the handler."""
    for event in events:
        bus.publish(topic_for(event), event)
    while True:
        item = service._sub.get_nowait()
        if item is None:
            break
        service.handle(item)


async def test_counts_bus_events_by_topic() -> None:
    bus = EventBus()
    service = MetricsService(bus, CollectorRegistry())
    _feed(
        service,
        bus,
        [
            _book(),
            _book("beta"),
            TradeTick(
                venue="alpha", symbol="BTCUSDT", price=Decimal("1"), size=Decimal("1"), side=Side.BUY, recv_ts_ns=T0
            ),
        ],
    )
    assert _value(service.registry, "arbiter_bus_events_total", {"topic": "book"}) == 2
    assert _value(service.registry, "arbiter_bus_events_total", {"topic": "trade"}) == 1
    assert _value(service.registry, "arbiter_book_updates_total", {"venue": "alpha"}) == 1
    assert _value(service.registry, "arbiter_book_updates_total", {"venue": "beta"}) == 1


async def test_feed_latency_histogram_per_venue() -> None:
    bus = EventBus()
    service = MetricsService(bus, CollectorRegistry())
    _feed(service, bus, [_book(latency_ms=5.0), _book(latency_ms=50.0), _book(latency_ms=None)])
    labels = {"venue": "alpha"}
    assert _value(service.registry, "arbiter_feed_latency_ms_count", labels) == 2
    assert _value(service.registry, "arbiter_feed_latency_ms_sum", labels) == 55.0
    assert _value(service.registry, "arbiter_feed_latency_ms_bucket", {"venue": "alpha", "le": "5.0"}) == 1


async def test_opportunities_and_net_bps() -> None:
    bus = EventBus()
    service = MetricsService(bus, CollectorRegistry())
    _feed(service, bus, [_opportunity(net_bps="25"), _opportunity(net_bps="-12")])
    labels = {"strategy": "cross_venue", "status": "detected"}
    assert _value(service.registry, "arbiter_opportunities_total", labels) == 2
    assert _value(service.registry, "arbiter_opportunity_net_bps_count", {"strategy": "cross_venue"}) == 2
    # prometheus_client omits _sum when bucket bounds are negative, so check a bucket instead.
    assert _value(service.registry, "arbiter_opportunity_net_bps_bucket", {"strategy": "cross_venue", "le": "0.0"}) == 1
    assert (
        _value(service.registry, "arbiter_opportunity_net_bps_bucket", {"strategy": "cross_venue", "le": "50.0"}) == 2
    )


async def test_executions_and_duration() -> None:
    bus = EventBus()
    service = MetricsService(bus, CollectorRegistry())
    _feed(service, bus, [_execution(ExecutionStatus.COMPLETED, 40), _execution(ExecutionStatus.PARTIAL, 120)])
    assert _value(service.registry, "arbiter_executions_total", {"strategy": "cross_venue", "status": "completed"}) == 1
    assert _value(service.registry, "arbiter_executions_total", {"strategy": "cross_venue", "status": "partial"}) == 1
    assert _value(service.registry, "arbiter_execution_duration_ms_sum", {"strategy": "cross_venue"}) == 160.0


async def test_alerts_and_venue_state() -> None:
    bus = EventBus()
    service = MetricsService(bus, CollectorRegistry())
    alert = Alert(severity=Severity.WARNING, code="stale_book", message="old", ts_ns=T0)
    healthy = VenueStatusUpdate(venue="alpha", state=VenueState.HEALTHY, ts_ns=T0)
    stale = VenueStatusUpdate(venue="alpha", state=VenueState.STALE, ts_ns=T0)
    _feed(service, bus, [alert, healthy])
    assert _value(service.registry, "arbiter_alerts_total", {"severity": "warning", "code": "stale_book"}) == 1
    assert _value(service.registry, "arbiter_venue_up", {"venue": "alpha"}) == 1
    assert _value(service.registry, "arbiter_venue_state_changes_total", {"venue": "alpha", "state": "healthy"}) == 1

    _feed(service, bus, [stale])
    assert _value(service.registry, "arbiter_venue_up", {"venue": "alpha"}) == 0
    assert _value(service.registry, "arbiter_venue_state_changes_total", {"venue": "alpha", "state": "stale"}) == 1


async def test_equity_and_pnl_gauges() -> None:
    service = MetricsService(EventBus(), CollectorRegistry())
    service.set_equity(Decimal("10250.5"))
    service.set_realized_pnl(-12.25)
    assert _value(service.registry, "arbiter_equity") == 10250.5
    assert _value(service.registry, "arbiter_realized_pnl") == -12.25


async def test_bus_queue_depth_and_drops_read_at_scrape_time() -> None:
    bus = EventBus()
    service = MetricsService(bus, CollectorRegistry())
    slow = bus.subscribe("book", "slow_consumer", maxsize=2)
    for i in range(5):
        bus.publish("book", _book(latency_ms=float(i)))
    assert _value(service.registry, "arbiter_bus_queue_depth", {"subscription": "slow_consumer"}) == 2
    assert _value(service.registry, "arbiter_bus_dropped_total", {"subscription": "slow_consumer"}) == 3
    assert _value(service.registry, "arbiter_bus_queue_depth", {"subscription": "metrics"}) == 5
    bus.unsubscribe(slow)
    assert _value(service.registry, "arbiter_bus_queue_depth", {"subscription": "slow_consumer"}) is None


async def test_run_consumes_bus_until_cancelled() -> None:
    bus = EventBus()
    service = MetricsService(bus, CollectorRegistry())
    task = asyncio.create_task(service.run())
    bus.publish("book", _book("alpha"))
    bus.publish("venue_status", VenueStatusUpdate(venue="alpha", state=VenueState.HEALTHY, ts_ns=T0))
    await _drain(service, 2)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert _value(service.registry, "arbiter_book_updates_total", {"venue": "alpha"}) == 1
    assert _value(service.registry, "arbiter_venue_up", {"venue": "alpha"}) == 1
    assert service._sub not in bus.subscriptions()


async def test_events_published_before_run_are_not_lost() -> None:
    bus = EventBus()
    service = MetricsService(bus, CollectorRegistry())
    bus.publish("book", _book("gamma"))
    task = asyncio.create_task(service.run())
    await _drain(service, 1)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert _value(service.registry, "arbiter_book_updates_total", {"venue": "gamma"}) == 1


async def test_asgi_app_serves_exposition_text() -> None:
    bus = EventBus()
    service = MetricsService(bus, CollectorRegistry())
    _feed(service, bus, [_book("alpha")])
    app = service.asgi_app()
    messages: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    scope = {"type": "http", "method": "GET", "path": "/metrics", "headers": [], "query_string": b""}
    await app(scope, receive, send)
    assert messages[0]["status"] == 200
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body").decode()
    assert 'arbiter_book_updates_total{venue="alpha"} 1.0' in body
    assert "arbiter_bus_queue_depth" in body


async def test_default_registry_is_private() -> None:
    service = MetricsService(EventBus())
    _feed(service, service.bus, [_book()])
    text = generate_latest(service.registry).decode()
    assert "arbiter_book_updates_total" in text
