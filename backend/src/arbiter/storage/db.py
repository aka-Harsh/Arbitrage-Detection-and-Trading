"""SQLAlchemy 2.0 async engine and table definitions.

Works with the default SQLite URL (``sqlite+aiosqlite``) and with PostgreSQL
(``postgresql+asyncpg``). Only portable column types are used. Decimals are
stored as exact text (see ``DecimalText``), never as floats. Each row keeps the
full event as JSON in ``payload`` so the API can return it unchanged, and the
other columns exist for filtering and aggregation.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import BigInteger, Index, Integer, String, Text, event
from sqlalchemy.engine import URL, Dialect, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

log = structlog.get_logger(__name__)


class DecimalText(TypeDecorator[Decimal]):
    """Exact decimal stored as text, so no precision is lost on any database."""

    impl = String(64)
    cache_ok = True

    def process_bind_param(self, value: Decimal | None, dialect: Dialect) -> str | None:
        """Convert a ``Decimal`` to its canonical string."""
        return None if value is None else format(value, "f")

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        """Convert stored text back to ``Decimal``."""
        return None if value is None else Decimal(value)


class Base(DeclarativeBase):
    """Declarative base for every Arbiter table."""


class OpportunityRow(Base):
    """Latest known state of an opportunity, keyed by its id."""

    __tablename__ = "opportunities"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(255))
    strategy: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32))
    venues: Mapped[str] = mapped_column(Text)
    """Venue ids wrapped in pipes, for example ``|binance|kraken|``, so a filter is a substring match."""
    ccy: Mapped[str] = mapped_column(String(16))
    notional: Mapped[Decimal] = mapped_column(DecimalText)
    net_profit: Mapped[Decimal] = mapped_column(DecimalText)
    fees: Mapped[Decimal] = mapped_column(DecimalText)
    latency_penalty: Mapped[Decimal] = mapped_column(DecimalText)
    detected_ns: Mapped[int] = mapped_column(BigInteger)
    updated_ns: Mapped[int] = mapped_column(BigInteger)
    payload: Mapped[str] = mapped_column(Text)

    __table_args__ = (
        Index("ix_opportunities_detected", "detected_ns"),
        Index("ix_opportunities_status", "status", "detected_ns"),
        Index("ix_opportunities_strategy", "strategy", "detected_ns"),
    )


class RiskRow(Base):
    """The risk decision recorded for an opportunity."""

    __tablename__ = "risk_decisions"

    opportunity_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload: Mapped[str] = mapped_column(Text)


class ExecutionRow(Base):
    """Latest execution report for an opportunity."""

    __tablename__ = "executions"

    opportunity_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    strategy: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32))
    ccy: Mapped[str] = mapped_column(String(16))
    expected_net: Mapped[Decimal] = mapped_column(DecimalText)
    realized_net: Mapped[Decimal] = mapped_column(DecimalText)
    started_ns: Mapped[int] = mapped_column(BigInteger)
    finished_ns: Mapped[int] = mapped_column(BigInteger)
    payload: Mapped[str] = mapped_column(Text)

    __table_args__ = (Index("ix_executions_finished", "finished_ns"),)


class FillRow(Base):
    """One simulated fill. Inserted once; a repeat of the same id is ignored."""

    __tablename__ = "fills"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    opportunity_id: Mapped[str] = mapped_column(String(64))
    venue: Mapped[str] = mapped_column(String(64))
    notional: Mapped[Decimal] = mapped_column(DecimalText)
    ts_ns: Mapped[int] = mapped_column(BigInteger)
    payload: Mapped[str] = mapped_column(Text)

    __table_args__ = (
        Index("ix_fills_opportunity", "opportunity_id"),
        Index("ix_fills_ts", "ts_ns"),
    )


class AlertRow(Base):
    """An alert raised by the platform."""

    __tablename__ = "alerts"

    row_id: Mapped[int] = mapped_column(Integer().with_variant(BigInteger(), "postgresql"), primary_key=True)
    severity: Mapped[str] = mapped_column(String(16))
    code: Mapped[str] = mapped_column(String(64))
    venue: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ts_ns: Mapped[int] = mapped_column(BigInteger)
    payload: Mapped[str] = mapped_column(Text)

    __table_args__ = (Index("ix_alerts_ts", "ts_ns"),)


class EquitySnapshotRow(Base):
    """A periodic snapshot of total equity."""

    __tablename__ = "equity_snapshots"

    row_id: Mapped[int] = mapped_column(Integer().with_variant(BigInteger(), "postgresql"), primary_key=True)
    ts_ns: Mapped[int] = mapped_column(BigInteger)
    ccy: Mapped[str] = mapped_column(String(16))
    equity: Mapped[Decimal] = mapped_column(DecimalText)
    realized: Mapped[Decimal] = mapped_column(DecimalText)

    __table_args__ = (Index("ix_equity_ts", "ts_ns"),)


class Database:
    """Owns the async engine and session factory.

    ``start()`` creates any missing tables, so a fresh database needs no
    migration step. For a file based SQLite URL the parent directory is created.
    """

    def __init__(self, url: str, *, echo: bool = False) -> None:
        self.url: URL = make_url(url)
        self._prepare_sqlite_path()
        connect_args = {"timeout": 30} if self.url.get_backend_name() == "sqlite" else {}
        self.engine: AsyncEngine = create_async_engine(
            self.url, echo=echo, pool_pre_ping=True, connect_args=connect_args
        )
        if self.url.get_backend_name() == "sqlite":
            event.listen(self.engine.sync_engine, "connect", _sqlite_pragmas)
        self.sessions: async_sessionmaker[AsyncSession] = async_sessionmaker(self.engine, expire_on_commit=False)

    def _prepare_sqlite_path(self) -> None:
        if self.url.get_backend_name() != "sqlite":
            return
        name = self.url.database
        if name and name != ":memory:" and not name.startswith("file:"):
            Path(name).parent.mkdir(parents=True, exist_ok=True)

    async def start(self) -> None:
        """Create tables that do not exist yet."""
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        log.info("database_ready", backend=self.url.get_backend_name())

    async def stop(self) -> None:
        """Close every pooled connection."""
        await self.engine.dispose()


def _sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
    """Use WAL and a busy timeout so readers (the API) do not block the writer."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
    finally:
        cursor.close()
