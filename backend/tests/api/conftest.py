"""Fixtures for API tests."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from arbiter.api.app import create_app
from arbiter.api.services import ApiServices
from arbiter.bus.bus import EventBus
from arbiter.config.schema import ApiConfig, AppConfig, VenueConfig
from arbiter.core.clock import SimulatedClock
from arbiter.core.enums import VenueState
from tests.api.fakes import (
    FakeBooks,
    FakeDirectory,
    FakeFx,
    FakeHealth,
    FakeMapping,
    FakePortfolio,
    FakeRisk,
    default_instruments,
)
from tests.conftest import T0, make_book


@dataclass
class Env:
    services: ApiServices
    books: FakeBooks
    health: FakeHealth
    risk: FakeRisk
    mapping: FakeMapping
    bus: EventBus
    clock: SimulatedClock


def build_env(repo: object | None = None) -> Env:
    books = FakeBooks()
    books.books[("alpha", "BTCUSDT")] = make_book("alpha", "BTCUSDT", ts=T0 - 120_000_000)
    books.books[("beta", "XBT/USD")] = make_book(
        "beta", "XBT/USD", bids=[("64240.1", "1")], asks=[("64241.0", "2")], ts=T0 - 5_000_000_000
    )
    health = FakeHealth()
    health.states = {"alpha": VenueState.HEALTHY, "beta": VenueState.STALE}
    risk = FakeRisk()
    mapping = FakeMapping()
    bus = EventBus()
    clock = SimulatedClock(start_ns=T0)
    config = AppConfig(
        venues={
            "alpha": VenueConfig(api_key_env="ALPHA_KEY", api_secret_env="ALPHA_SECRET"),
            "beta": VenueConfig(),
            "gamma": VenueConfig(enabled=False),
        },
        api=ApiConfig(cors_origins=["http://localhost:5173"]),
    )
    config = config.model_copy(
        update={
            "execution": config.execution.model_copy(
                update={"starting_balances": {"alpha": {"USDT": Decimal("100000")}}}
            )
        }
    )
    services = ApiServices(
        books=books,
        instruments=FakeDirectory(default_instruments()),
        health=health,
        portfolio=FakePortfolio(),
        risk=risk,
        fx=FakeFx(),
        mapping=mapping,
        bus=bus,
        clock=clock,
        config=config,
        repo=repo,  # type: ignore[arg-type]
        started_ns=T0 - 10_000_000_000,
    )
    return Env(services, books, health, risk, mapping, bus, clock)


@pytest.fixture
def env() -> Env:
    return build_env()


@pytest.fixture
def client(env: Env) -> Iterator[TestClient]:
    with TestClient(create_app(env.services)) as c:
        yield c
