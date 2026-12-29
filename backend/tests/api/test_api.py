"""Endpoint shape tests against docs/api.md, using fake services."""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from arbiter.api.app import create_app
from arbiter.api.routes.state import ApiState, Hub, mapping_id
from arbiter.api.serialize import serialize
from arbiter.core.enums import OpportunityStatus, Severity, VenueState
from arbiter.core.events import Topic
from arbiter.core.models import Alert, BookUpdate, FundingUpdate, VenueStatusUpdate
from tests.api.conftest import Env, build_env
from tests.api.fakes import FakeRepo, make_opp, make_report
from tests.conftest import T0


def state_of(client: TestClient) -> ApiState:
    st: ApiState = client.app.state.api_state  # type: ignore[attr-defined]
    return st


def test_health(client: TestClient) -> None:
    body = client.get("/api/health").json()
    assert body == {
        "status": "ok",
        "version": "0.1.0",
        "uptime_s": 10.0,
        "kill_switch": False,
        "mode": "live",
        "started_at_ms": (T0 - 10_000_000_000) // 1_000_000,
    }


def test_overview(client: TestClient) -> None:
    st = state_of(client)
    st.ingest(Topic.OPPORTUNITY, make_opp("a"))
    st.ingest(Topic.OPPORTUNITY, make_opp("b", OpportunityStatus.REJECTED))
    st.ingest(Topic.EXECUTION, make_report("a", "1.02"))
    st.ingest(Topic.EXECUTION, make_report("c", "-0.50"))
    body = client.get("/api/overview").json()
    assert body == {
        "ccy": "USD",
        "equity": "100523.11",
        "starting_equity": "100000",
        "pnl_today": "0.52",
        "pnl_total": "523.11",
        "opportunities_active": 1,
        "opportunities_today": 2,
        "executions_today": 2,
        "win_rate": 0.5,
        "venues_healthy": 1,
        "venues_total": 2,
        "kill_switch": False,
    }


def test_venues(client: TestClient) -> None:
    rows = {r["venue"]: r for r in client.get("/api/venues").json()}
    assert set(rows) == {"alpha", "beta", "gamma"}
    alpha = rows["alpha"]
    assert alpha == {
        "venue": "alpha",
        "display_name": "Alpha",
        "asset_class": "crypto",
        "state": "healthy",
        "reason": None,
        "latency_ms": 84.2,
        "quality": 0.98,
        "msg_rate": 41.5,
        "instruments": 1,
        "subscribed": 30,
        "books_fresh": 29,
        "last_update_ms": (T0 + 5_000_000) // 1_000_000,
        "reconnects": 1,
    }
    assert rows["gamma"]["state"] == "disabled"
    assert rows["beta"]["books_fresh"] == 0


def test_opportunities_list_filters_and_ms(client: TestClient) -> None:
    st = state_of(client)
    st.ingest(Topic.OPPORTUNITY, make_opp("old", detected=T0 - 5_000_000_000))
    st.ingest(Topic.OPPORTUNITY, make_opp("new", OpportunityStatus.EXECUTED))
    rows = client.get("/api/opportunities").json()
    assert [r["id"] for r in rows] == ["new", "old"]
    new = rows[0]
    assert new["strategy"] == "cross_venue"
    assert new["status"] == "executed"
    assert new["detected_ms"] == T0 // 1_000_000
    assert new["data_ts_ms"] == (T0 - 100_000_000) // 1_000_000
    assert new["updated_ms"] == (T0 + 50_000_000) // 1_000_000
    assert new["expires_ms"] is None
    assert not any(k.endswith("_ns") for k in new)
    assert new["notional"] == "963.75"
    assert new["costs"]["latency_penalty"] == "0.30"
    assert new["legs"][0]["limit_price"] == "64251.00"
    assert new["legs"][0]["side"] == "buy"
    assert new["meta"] == {"pair": "BTC/USD"}
    assert [r["id"] for r in client.get("/api/opportunities?status=executed").json()] == ["new"]
    assert client.get("/api/opportunities?strategy=funding").json() == []
    assert len(client.get("/api/opportunities?limit=1").json()) == 1
    assert client.get("/api/opportunities?status=bogus").status_code == 422


def test_opportunity_detail(client: TestClient) -> None:
    st = state_of(client)
    st.ingest(Topic.OPPORTUNITY, make_opp("a"))
    st.ingest(Topic.EXECUTION, make_report("a"))
    body = client.get("/api/opportunities/a").json()
    assert set(body) == {"opportunity", "execution", "risk"}
    assert body["opportunity"]["id"] == "a"
    assert body["execution"]["opportunity_id"] == "a"
    assert body["risk"] == {
        "approved": True,
        "checks": {"kill_switch": True},
        "reasons": [],
        "scale": "1",
    }
    st.ingest(Topic.OPPORTUNITY, make_opp("b"))
    assert client.get("/api/opportunities/b").json()["execution"] is None
    assert client.get("/api/opportunities/nope").status_code == 404


def test_executions(client: TestClient) -> None:
    st = state_of(client)
    st.ingest(Topic.EXECUTION, make_report("a"))
    rows = client.get("/api/executions").json()
    assert len(rows) == 1
    ex = rows[0]
    assert ex["status"] == "completed"
    assert ex["started_ms"] == (T0 + 1_300_000_000) // 1_000_000
    assert ex["finished_ms"] == (T0 + 1_520_000_000) // 1_000_000
    assert ex["legs"][0] == {
        "leg_index": 0,
        "status": "filled",
        "requested_qty": "0.015",
        "filled_qty": "0.015",
        "avg_price": "64250.40",
        "reason": None,
    }
    fill = ex["fills"][0]
    assert fill["ts_ms"] == (T0 + 1_500_000_000) // 1_000_000
    assert fill["liquidity"] == "taker"
    assert fill["is_unwind"] is False
    assert ex["expected_net"] == "1.34"
    assert ex["realized_net"] == "1.02"
    assert ex["notes"] == []


def test_balances(client: TestClient) -> None:
    body = client.get("/api/balances").json()
    assert body["ccy"] == "USD"
    assert body["equity"] == "100523.11"
    usdt = body["venues"]["alpha"]["USDT"]
    assert usdt == {
        "total": "10012.4",
        "available": "9012.4",
        "reserved": "1000.0",
        "value": "10012.4",
    }
    assert body["venues"]["alpha"]["BTC"]["value"] is None  # no BTC rate known


def test_pnl_memory(client: TestClient) -> None:
    st = state_of(client)
    st.ingest(Topic.OPPORTUNITY, make_opp("a"))
    st.ingest(Topic.EXECUTION, make_report("a", "1.02"))
    body = client.get("/api/pnl").json()
    assert body["ccy"] == "USD"
    assert body["points"][0]["equity"] == "100523.11"
    assert body["points"][0]["ts_ms"] == T0 // 1_000_000
    assert body["by_strategy"] == {"cross_venue": "1.02"}
    assert body["by_venue"] == {"alpha": "1.02"}
    assert body["costs"]["fees"] == "0.96"
    assert body["costs"]["latency_penalty"] == "0.30"
    assert body["costs"]["failed_legs"] == "0"


def test_risk_and_kill_switch(client: TestClient, env: Env) -> None:
    body = client.get("/api/risk").json()
    assert body["kill_switch"] is False
    assert body["kill_switch_reason"] is None
    assert body["limits"]["max_notional_per_trade"] == "1000"
    assert body["usage"]["daily_pnl"] == "23.11"
    assert body["usage"]["exposure_by_venue"] == {}
    assert body["breakers"][0]["until_ms"] == (T0 + 600_000_000_000) // 1_000_000

    engaged = client.post("/api/risk/kill-switch", json={"engaged": True, "reason": "manual"})
    assert engaged.status_code == 200
    assert engaged.json()["kill_switch"] is True
    assert engaged.json()["kill_switch_reason"] == "manual"
    assert env.risk.engaged
    assert env.risk.reason == "manual"
    assert client.get("/api/health").json()["kill_switch"] is True

    released = client.post("/api/risk/kill-switch", json={"engaged": False}).json()
    assert released["kill_switch"] is False
    assert env.risk.kill_switch_engaged is False
    assert client.post("/api/risk/kill-switch", json={}).status_code == 422


def test_funding(client: TestClient) -> None:
    state_of(client).ingest(
        Topic.FUNDING,
        FundingUpdate(
            venue="bybit_linear",
            symbol="BTCUSDT",
            rate=Decimal("0.0001"),
            interval_s=28800,
            recv_ts_ns=T0,
            next_funding_ns=T0 + 1_000_000_000,
            mark_price=Decimal("64251.2"),
        ),
    )
    assert client.get("/api/funding").json() == [
        {
            "venue": "bybit_linear",
            "symbol": "BTCUSDT",
            "base": None,
            "rate": "0.0001",
            "interval_s": 28800,
            "annualised_pct": "10.95",
            "next_funding_ms": (T0 + 1_000_000_000) // 1_000_000,
            "mark_price": "64251.2",
        }
    ]


def test_prices(client: TestClient) -> None:
    body = client.get("/api/prices/btc?kind=spot").json()
    assert body["base"] == "BTC"
    assert body["ccy"] == "USD"
    rows = {r["venue"]: r for r in body["rows"]}
    assert rows["beta"] == {
        "venue": "beta",
        "symbol": "XBT/USD",
        "quote": "USD",
        "bid": "64240.1",
        "ask": "64241.0",
        "bid_ccy": "64240.1",
        "ask_ccy": "64241.0",
        "age_ms": 5000,
        "fresh": False,
    }
    assert rows["alpha"]["fresh"] is True
    assert rows["alpha"]["age_ms"] == 120
    assert rows["alpha"]["bid_ccy"] == "100"  # USDT -> USD at 1
    assert client.get("/api/prices/XYZ").json()["rows"] == []
    assert client.get("/api/prices/BTC?kind=nope").status_code == 422


def test_book(client: TestClient, env: Env) -> None:
    body = client.get("/api/books/alpha/BTCUSDT").json()
    assert body["bids"] == [["100", "1"]]
    assert body["asks"] == [["101", "1"]]
    assert body["recv_ts_ms"] == (T0 - 120_000_000) // 1_000_000
    assert body["exchange_ts_ms"] is None
    assert body["seq"] is None
    assert client.get("/api/books/beta/XBT/USD").status_code == 200  # symbol with a slash
    assert client.get("/api/books/alpha/NOPE").status_code == 404
    assert isinstance(env.books.get("alpha", "BTCUSDT"), BookUpdate)


def test_mappings_and_decision(client: TestClient, env: Env) -> None:
    rows = client.get("/api/mappings?status=pending").json()
    assert len(rows) == 1
    m = rows[0]
    assert m["id"] == mapping_id("evt:fed-cut")
    assert m["id"].startswith("map_")
    assert m["canonical_event"] == "evt:fed-cut"
    assert m["status"] == "pending"
    assert m["confidence"] == 0.86
    assert m["warnings"] == ["close times differ"]
    assert m["legs"] == [
        {
            "venue": "poly",
            "event_key": "poly:0xabc",
            "title": "Fed cuts rates in December?",
            "outcomes": ["YES", "NO"],
            "close_ms": (T0 + 3_600_000_000_000) // 1_000_000,
            "rules": None,
        }
    ]
    assert client.get("/api/mappings?status=approved").json() == []
    assert client.get("/api/mappings?status=bogus").status_code == 422

    done = client.post(f"/api/mappings/{m['id']}", json={"decision": "approve"})
    assert done.status_code == 200
    assert done.json()["status"] == "approved"
    assert env.mapping.groups[0].status == "approved"
    rejected = client.post(f"/api/mappings/{m['id']}", json={"decision": "reject"}).json()
    assert rejected["status"] == "rejected"
    assert client.post("/api/mappings/map_nope", json={"decision": "approve"}).status_code == 404
    assert client.post(f"/api/mappings/{m['id']}", json={"decision": "maybe"}).status_code == 422


def test_alerts(client: TestClient) -> None:
    st = state_of(client)
    for i in range(3):
        st.ingest(
            Topic.ALERT,
            Alert(
                severity=Severity.WARNING,
                code="venue_stale",
                message=f"m{i}",
                ts_ns=T0 + i * 1_000_000_000,
                venue="gateio",
                context={"symbol": "BTC_USDT"},
            ),
        )
    rows = client.get("/api/alerts?limit=2").json()
    assert [r["message"] for r in rows] == ["m2", "m1"]
    assert rows[0] == {
        "severity": "warning",
        "code": "venue_stale",
        "message": "m2",
        "ts_ms": (T0 + 2_000_000_000) // 1_000_000,
        "venue": "gateio",
        "context": {"symbol": "BTC_USDT"},
    }


def test_config_strips_env_keys(client: TestClient) -> None:
    body = client.get("/api/config").json()
    assert body["report_ccy"] == "USD"
    assert "api_key_env" not in body["venues"]["alpha"]
    assert "api_secret_env" not in body["venues"]["alpha"]
    assert "telegram_token_env" not in body["alerts"]
    assert "ALPHA_KEY" not in client.get("/api/config").text
    assert body["risk"]["max_notional_per_trade"] == "1000"


def test_cors(client: TestClient) -> None:
    ok = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
    assert ok.headers["access-control-allow-origin"] == "http://localhost:5173"
    other = client.get("/api/health", headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in other.headers


def test_repository_merge() -> None:
    env = build_env(repo=FakeRepo())
    with TestClient(create_app(env.services)) as c:
        state_of(c).ingest(Topic.OPPORTUNITY, make_opp("live"))
        ids = [r["id"] for r in c.get("/api/opportunities").json()]
        assert ids == ["live", "opp_db"]
        detail = c.get("/api/opportunities/opp_db").json()
        assert detail["risk"]["approved"] is False
        assert detail["risk"]["reasons"] == ["too big"]
        assert [e["opportunity_id"] for e in c.get("/api/executions").json()] == ["opp_db"]
        pnl = c.get("/api/pnl").json()
        assert pnl["by_strategy"] == {"cross_venue": "412.10"}
        assert pnl["points"][0]["equity"] == "100000"


def test_serialize_renames_ns_keys() -> None:
    out = serialize({"a_ns": 1_999_999, "b": {"c_ns": None, "meta_ns": "x"}, "d": [{"e_ns": 2_000_000}]})
    assert out == {"a_ms": 1, "b": {"c_ms": None, "meta_ns": "x"}, "d": [{"e_ms": 2}]}


def wait_for(predicate: Any, timeout: float = 3.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def test_websocket_pushes_bus_events(client: TestClient, env: Env) -> None:
    with client.websocket_connect("/ws") as ws:
        first = ws.receive_json()
        assert first["type"] == "overview"
        assert first["data"]["equity"] == "100523.11"

        opp = make_opp("live1")
        client.portal.call(env.bus.publish, Topic.OPPORTUNITY, opp)  # type: ignore[union-attr]
        msg = ws.receive_json()
        assert msg["type"] == "opportunity"
        assert msg["data"]["id"] == "live1"
        assert msg["data"]["detected_ms"] == T0 // 1_000_000

        client.portal.call(env.bus.publish, Topic.EXECUTION, make_report("live1"))  # type: ignore[union-attr]
        assert ws.receive_json()["type"] == "execution"

        status = VenueStatusUpdate(venue="alpha", state=VenueState.DEGRADED, ts_ns=T0, reason="slow")
        client.portal.call(env.bus.publish, Topic.VENUE_STATUS, status)  # type: ignore[union-attr]
        assert ws.receive_json() == {
            "type": "venue_status",
            "data": {"venue": "alpha", "state": "degraded", "reason": "slow", "ts_ms": T0 // 1_000_000},
        }

        alert = Alert(severity=Severity.INFO, code="x", message="hello", ts_ns=T0)
        client.portal.call(env.bus.publish, Topic.ALERT, alert)  # type: ignore[union-attr]
        assert ws.receive_json()["data"]["message"] == "hello"

    # The bus-fed buffers serve REST too.
    wait_for(lambda: client.get("/api/opportunities/live1").status_code == 200)
    assert client.get("/api/executions").json()[0]["opportunity_id"] == "live1"


def test_hub_drops_slow_clients_without_blocking() -> None:
    hub = Hub()
    slow = hub.add()
    fast = hub.add()
    for i in range(300):
        hub.broadcast("overview", {"i": i})
        if i % 2 == 0:
            while not fast.queue.empty():
                fast.queue.get_nowait()
    assert slow.dropped
    assert slow not in hub.clients
    assert slow.queue.get_nowait() is None
    assert not fast.dropped
    assert fast in hub.clients


def test_kill_switch_raises_alert_on_bus(client: TestClient, env: Env) -> None:
    sub = env.bus.subscribe(Topic.ALERT, "test")
    client.post("/api/risk/kill-switch", json={"engaged": True, "reason": "because"})
    alert = sub.get_nowait()
    assert alert is not None
    assert alert.code == "kill_switch_engaged"
    assert "because" in alert.message


@pytest.mark.parametrize("path", ["/metrics"])
def test_metrics_not_implemented(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404
