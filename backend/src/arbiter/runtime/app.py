"""Builds and runs the whole platform from configuration.

Start order matters: storage and recorders first so nothing early is lost,
then the read-side services, then the trading engine, then the API, and the
venue connectors last. Shutdown runs in reverse.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import structlog
import uvicorn
from fastapi.staticfiles import StaticFiles

from arbiter.api.app import create_app
from arbiter.api.services import ApiServices
from arbiter.bus.bus import EventBus
from arbiter.config.loader import DEFAULT_CONFIG_DIR
from arbiter.config.schema import AppConfig
from arbiter.core.clock import Clock, LiveClock, SimulatedClock
from arbiter.core.enums import StrategyKind, VenueState
from arbiter.core.errors import CredentialsMissingError
from arbiter.core.events import Topic
from arbiter.core.ids import IdGenerator
from arbiter.core.models import VenueStatusUpdate
from arbiter.execution.latency import LatencyModel
from arbiter.execution.paper import PaperExecutionEngine
from arbiter.fees.model import ConfiguredFeeModel
from arbiter.ledger.portfolio import PaperPortfolio
from arbiter.mapping.events import EventMatcher, MatcherConfig, listings_from_instruments
from arbiter.mapping.store import MappingStore
from arbiter.marketdata.bookstore import BookStore
from arbiter.marketdata.fx import FxService
from arbiter.marketdata.health import HealthMonitor
from arbiter.marketdata.instruments import InstrumentStore
from arbiter.observability.metrics import MetricsService
from arbiter.risk.engine import RiskManager
from arbiter.runtime.adapters import MappingServiceAdapter, RepositoryAdapter
from arbiter.runtime.engine import TradingEngine
from arbiter.runtime.positions import PositionManager
from arbiter.storage.db import Database
from arbiter.storage.recorder import EventRecorder, RawRecorder
from arbiter.storage.repository import EquityPoint, PersistenceService, Repository
from arbiter.strategies.base import Strategy, StrategyContext
from arbiter.strategies.complete_set import CompleteSetStrategy
from arbiter.strategies.cross_venue import CrossVenueStrategy
from arbiter.strategies.funding import FundingStrategy
from arbiter.strategies.tracker import OpportunityTracker
from arbiter.strategies.triangular import TriangularStrategy
from arbiter.venues.base import ConnectorContext, VenueConnector
from arbiter.venues.registry import load_connector_class

log = structlog.get_logger(__name__)

BACKEND_ROOT = DEFAULT_CONFIG_DIR.parent
REPO_ROOT = BACKEND_ROOT.parent
FRONTEND_DIST = REPO_ROOT / "frontend" / "dist"

STRATEGY_CLASSES: dict[str, type[Strategy]] = {
    StrategyKind.CROSS_VENUE.value: CrossVenueStrategy,
    StrategyKind.TRIANGULAR.value: TriangularStrategy,
    StrategyKind.FUNDING.value: FundingStrategy,
    StrategyKind.COMPLETE_SET.value: CompleteSetStrategy,
}


def resolve_data_dir(config: AppConfig) -> Path:
    data_dir = config.storage.data_dir
    return data_dir if data_dir.is_absolute() else (BACKEND_ROOT / data_dir).resolve()


def resolve_database_url(config: AppConfig, data_dir: Path) -> str:
    """Make the default relative SQLite path live inside the data directory."""
    url = config.storage.database_url
    prefix = "sqlite+aiosqlite:///"
    if url.startswith(prefix):
        path = Path(url[len(prefix) :])
        if not path.is_absolute():
            path = data_dir / path.name
        return f"{prefix}{path.as_posix()}"
    return url


@dataclass
class Application:
    config: AppConfig
    venues: list[str] | None = None
    """Venue names to run. ``None`` runs every enabled venue."""
    api: bool = True
    trading: bool = True
    record: bool = True
    mode: Literal["live", "replay"] = "live"
    clock: Clock = field(default_factory=LiveClock)

    def __post_init__(self) -> None:
        if self.venues is not None:
            # Scope every service to the venues actually running.
            selected = set(self.venues)
            scoped = {name: v for name, v in self.config.venues.items() if name in selected}
            scoped = {name: v.model_copy(update={"enabled": True}) for name, v in scoped.items()}
            self.config = self.config.model_copy(update={"venues": scoped})
        cfg = self.config
        self.data_dir = resolve_data_dir(cfg)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.bus = EventBus()
        self.ids = IdGenerator(cfg.execution.seed if self.mode == "replay" else None)
        self.venue_names = self._select_venues()

        # Read side
        self.books = BookStore.from_config(cfg, self.bus)
        self.instruments = InstrumentStore(self.bus)
        self.health = HealthMonitor.from_config(cfg, self.bus, self.clock)
        self.fx = FxService.from_config(cfg, self.books, self.clock, self.bus)
        self.fees = ConfiguredFeeModel.from_config(cfg)
        self.mapping_store = MappingStore(self.data_dir, self.clock)
        self.mapping = MappingServiceAdapter(self.mapping_store)
        self.matcher = EventMatcher(MatcherConfig())

        # Money side
        self.portfolio = PaperPortfolio(cfg.execution, self.venue_names, fees=self.fees, clock=self.clock)
        self.latency = LatencyModel(
            {name: cfg.venue(name).latency for name in self.venue_names}, seed=cfg.execution.seed, health=self.health
        )
        self.execution = PaperExecutionEngine(
            cfg.execution,
            clock=self.clock,
            books=self.books,
            instruments=self.instruments,
            fees=self.fees,
            fx=self.fx,
            portfolio=self.portfolio,
            report_ccy=cfg.report_ccy,
            latency=self.latency,
            health=self.health,
            bus=self.bus,
            ids=self.ids,
        )
        self.risk = RiskManager(cfg.risk, self.clock, self.health, self.fx, cfg.report_ccy)

        # Detection
        self.strategies = self._build_strategies()
        self.tracker = OpportunityTracker(self.bus, self.clock, self.ids, cfg.strategies)

        # Storage and observability
        if self.mode == "replay":
            replay_db = self.data_dir / "replay.db"
            replay_db.unlink(missing_ok=True)
            db_url = f"sqlite+aiosqlite:///{replay_db.as_posix()}"
        else:
            db_url = resolve_database_url(cfg, self.data_dir)
        self.db = Database(db_url)
        self.repo = Repository(self.db)
        self.persistence = PersistenceService(
            self.bus, self.clock, self.repo, equity_provider=self.equity_point, equity_interval_s=30.0
        )
        storage_cfg = cfg.storage.model_copy(update={"data_dir": self.data_dir})
        self.recorder = EventRecorder(self.bus, self.clock, storage_cfg)
        self.raw_recorder = RawRecorder(self.clock, storage_cfg)
        self.metrics = MetricsService(self.bus)

        self.positions = PositionManager(
            config=cfg,
            portfolio=self.portfolio,
            books=self.books,
            instruments=self.instruments,
            execution=self.execution,
            risk=self.risk,
            clock=self.clock,
            ids=self.ids,
            venues=self.venue_names,
        )
        self.engine = TradingEngine(
            bus=self.bus,
            clock=self.clock,
            strategies=self.strategies,
            tracker=self.tracker,
            risk=self.risk,
            execution=self.execution,
            max_concurrent_executions=cfg.risk.max_concurrent_executions,
            decision_sink=self.repo.save_risk,
            execution_observers=[self.positions.on_execution],
            trading_enabled=self.trading,
        )
        self.connectors: dict[str, VenueConnector] = {}
        self._tasks: list[asyncio.Task[Any]] = []
        self._server: uvicorn.Server | None = None
        self.starting_equity: Decimal | None = None

    # -- construction helpers -------------------------------------------------

    def _select_venues(self) -> list[str]:
        enabled = list(self.config.enabled_venues())
        if self.venues is not None:
            unknown = [v for v in self.venues if v not in enabled]
            if unknown:
                log.warning("venues_not_in_config", venues=unknown)
        return enabled

    def _build_strategies(self) -> list[Strategy]:
        cfg = self.config
        latency_ms = {name: cfg.venue(name).latency.base_ms for name in self.venue_names}
        strategies: list[Strategy] = []
        for name, strategy_cfg in cfg.strategies.items():
            if not strategy_cfg.enabled or name not in STRATEGY_CLASSES:
                continue
            ctx = StrategyContext(
                books=self.books,
                instruments=self.instruments,
                fees=self.fees,
                fx=self.fx,
                balances=self.portfolio,
                health=self.health,
                clock=self.clock,
                ids=self.ids,
                config=strategy_cfg,
                report_ccy=cfg.report_ccy,
                latency_ms=latency_ms,
                events=self.mapping,
            )
            strategies.append(STRATEGY_CLASSES[name](ctx))
        return strategies

    def build_api(self) -> Any:
        services = ApiServices(
            books=self.books,
            instruments=self.instruments,
            health=self.health,
            portfolio=self.portfolio,
            risk=self.risk,
            fx=self.fx,
            mapping=self.mapping,
            bus=self.bus,
            clock=self.clock,
            config=self.config,
            repo=RepositoryAdapter(self.repo),
            mode=self.mode,
        )
        app = create_app(services)
        app.mount("/metrics", self.metrics.asgi_app())
        if FRONTEND_DIST.is_dir():
            app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="dashboard")
        return app

    # -- periodic jobs ------------------------------------------------------------

    def equity_point(self) -> EquityPoint | None:
        equity = self.portfolio.equity(self.config.report_ccy, self.fx)
        if equity is None:
            return None
        if self.starting_equity is None:
            self.starting_equity = equity
        realized = equity - self.starting_equity
        self.metrics.set_equity(equity)
        self.metrics.set_realized_pnl(realized)
        return EquityPoint(ts_ns=self.clock.now_ns(), equity=equity, realized=realized, ccy=self.config.report_ccy)

    async def _mapping_loop(self, interval_s: float = 60.0) -> None:
        """Propose cross-venue event matches for outcome markets."""
        while True:
            await self.clock.sleep(interval_s)
            try:
                outcomes = [i for i in self.instruments.all() if i.event_key and i.active]
                if not outcomes:
                    continue
                listings = listings_from_instruments(outcomes)
                groups = self.matcher.propose(listings, rejected=self.mapping_store.rejected_keys())
                if groups:
                    self.mapping_store.upsert_proposals(groups, listings)
            except Exception:
                log.exception("mapping_loop_failed")

    async def _funding_loop(self) -> None:
        sub = self.bus.subscribe(Topic.FUNDING, "positions.funding")
        while True:
            update = await sub.get()
            try:
                self.positions.on_funding(update)
            except Exception:
                log.exception("funding_accrual_failed")

    async def _equity_loop(self, interval_s: float = 5.0) -> None:
        while True:
            await self.clock.sleep(interval_s)
            try:
                self.equity_point()
            except Exception:
                log.exception("equity_update_failed")

    async def _run_connector(self, name: str) -> None:
        try:
            cls = load_connector_class(name)
        except Exception as exc:
            log.error("connector_import_failed", venue=name, error=str(exc))
            self._venue_state(name, VenueState.FAILED, f"import failed: {exc}")
            return
        ctx = ConnectorContext(
            bus=self.bus, clock=self.clock, config=self.config.venue(name), raw_sink=self.raw_recorder.sink
        )
        connector = cls(ctx)
        self.connectors[name] = connector
        try:
            await connector.run()
        except CredentialsMissingError:
            log.warning("venue_needs_credentials", venue=name)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("connector_crashed", venue=name)
            self._venue_state(name, VenueState.FAILED, "connector crashed")
        finally:
            await connector.close()

    def _venue_state(self, venue: str, state: VenueState, reason: str) -> None:
        self.bus.publish(
            Topic.VENUE_STATUS, VenueStatusUpdate(venue=venue, state=state, ts_ns=self.clock.now_ns(), reason=reason)
        )

    # -- lifecycle ----------------------------------------------------------------

    def _spawn(self, factory: Callable[[], Coroutine[Any, Any, Any]], name: str) -> None:
        self._tasks.append(asyncio.create_task(factory(), name=name))

    async def start(self) -> None:
        log.info("starting", mode=self.mode, venues=self.venue_names, trading=self.trading)
        await self.db.start()
        await self.persistence.start()
        if self.record and self.mode == "live":
            await self.recorder.start()
            await self.raw_recorder.start()
        self._spawn(self.metrics.run, "metrics")
        self.books.start()
        self.instruments.start()
        self.health.start()
        self.fx.start()
        self.engine.start()
        self._spawn(self._mapping_loop, "mapping")
        self._spawn(self._equity_loop, "equity")
        self._spawn(self._funding_loop, "positions.funding")
        self._spawn(self.positions.run, "positions")
        if self.api:
            api_cfg = self.config.api
            server_config = uvicorn.Config(
                self.build_api(), host=api_cfg.host, port=api_cfg.port, log_level="warning", lifespan="on"
            )
            self._server = uvicorn.Server(server_config)
            self._spawn(self._server.serve, "api")
            log.info("api_listening", url=f"http://{api_cfg.host}:{api_cfg.port}")
        if self.mode == "live":
            for name in self.venue_names:
                self._spawn(lambda n=name: self._run_connector(n), f"venue.{name}")  # type: ignore[misc]

    async def stop(self) -> None:
        log.info("stopping")
        if self._server is not None:
            self._server.should_exit = True
        for task in self._tasks:
            if task.get_name() != "api":
                task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.engine.stop()
        for service in (self.books, self.instruments, self.health, self.fx):
            await service.stop()
        if self.record and self.mode == "live":
            await self.recorder.stop()
            await self.raw_recorder.stop()
        await self.persistence.stop()
        await self.db.stop()
        self.bus.close()
        log.info("stopped")

    async def run_forever(self) -> None:
        await self.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()


def replay_application(config: AppConfig, *, venues: Iterable[str] | None = None) -> Application:
    """An application wired to a simulated clock for replaying recordings."""
    return Application(
        config=config,
        venues=list(venues) if venues is not None else None,
        api=False,
        record=False,
        mode="replay",
        clock=SimulatedClock(),
    )
