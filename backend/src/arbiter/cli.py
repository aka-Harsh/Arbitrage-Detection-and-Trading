"""Command-line entry point: ``arbiter --help``."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from arbiter import __version__
from arbiter.config.loader import load_config
from arbiter.observability.logging import configure_logging

app = typer.Typer(help="Arbiter: multi-market arbitrage detection and paper trading.", no_args_is_help=True)
console = Console()

ConfigOpt = typer.Option(None, "--config", "-c", help="YAML file merged over default.yaml")


def _venue_list(value: str | None) -> list[str] | None:
    return [v.strip() for v in value.split(",") if v.strip()] if value else None


def _parse_time(value: str | None) -> int | None:
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp() * 1_000_000_000)


def _run(coro: object) -> None:
    # The default Proactor loop on Windows has no 512-socket limit, which
    # matters with dozens of venue WebSockets open at once.
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(coro)  # type: ignore[arg-type]


@app.command()
def version() -> None:
    """Print the version."""
    console.print(f"arbiter {__version__}")


@app.command("check-config")
def check_config(path: Path | None = ConfigOpt) -> None:
    """Validate configuration and list enabled venues and strategies."""
    config = load_config(path)
    table = Table(title="Enabled venues")
    table.add_column("Venue")
    table.add_column("Kinds")
    table.add_column("Taker fee")
    for name, venue in config.enabled_venues().items():
        table.add_row(name, ",".join(venue.kinds), str(venue.fees.taker))
    console.print(table)
    enabled = [name for name, s in config.strategies.items() if s.enabled]
    console.print(f"Strategies: {', '.join(enabled) or 'none'}")
    console.print(f"Report currency: {config.report_ccy}")


@app.command()
def venues() -> None:
    """List every registered venue and whether its connector loads."""
    from arbiter.venues.registry import VENUE_MODULES, load_connector_class

    config = load_config()
    table = Table(title="Venues")
    for col in ("Venue", "Class", "Asset class", "Enabled", "Needs key", "Loads"):
        table.add_column(col)
    for name in VENUE_MODULES:
        try:
            cls = load_connector_class(name)
            row = [
                cls.__name__,
                cls.asset_class.value,
                str(config.venue(name).enabled),
                str(cls.requires_credentials),
                "yes",
            ]
        except Exception as exc:
            row = ["-", "-", str(config.venue(name).enabled), "-", f"no: {exc}"]
        table.add_row(name, *row)
    console.print(table)


@app.command()
def run(
    config_path: Path | None = ConfigOpt,
    venues: str | None = typer.Option(None, "--venues", "-v", help="Comma-separated venues (default: all enabled)"),
    no_trading: bool = typer.Option(False, "--no-trading", help="Detect opportunities without paper trading"),
    no_api: bool = typer.Option(False, "--no-api", help="Do not start the dashboard API"),
    no_record: bool = typer.Option(False, "--no-record", help="Do not record market data"),
    port: int | None = typer.Option(None, "--port", help="API port"),
) -> None:
    """Run the platform live against real venues."""
    overrides = {"api": {"port": port}} if port else None
    config = load_config(config_path, overrides=overrides)
    configure_logging(config.log_level, json=config.log_json)
    from arbiter.runtime.app import Application

    application = Application(
        config, venues=_venue_list(venues), api=not no_api, trading=not no_trading, record=not no_record
    )
    if not no_api:
        console.print(f"[bold green]Dashboard:[/] http://{config.api.host}:{config.api.port}")
    _run(application.run_forever())


@app.command()
def demo(port: int | None = typer.Option(None, "--port", help="API port")) -> None:
    """Run fully offline on two simulated venues with injected arbitrage."""
    overrides: dict[str, object] = {
        "venues": {
            "sim_alpha": {
                "enabled": True,
                "fees": {"maker": "0.0005", "taker": "0.0005"},
                "options": {"dislocation_prob": 0.06},
            },
            "sim_beta": {
                "enabled": True,
                "fees": {"maker": "0.0005", "taker": "0.0005"},
                "options": {"dislocation_prob": 0.06},
            },
        },
        "risk": {"max_data_age_ms": 5000},
    }
    if port:
        overrides["api"] = {"port": port}
    config = load_config(overrides=overrides)
    configure_logging(config.log_level, json=config.log_json)
    from arbiter.runtime.app import Application

    application = Application(config, venues=["sim_alpha", "sim_beta"], record=False)
    console.print(f"[bold green]Demo dashboard:[/] http://{config.api.host}:{config.api.port}")
    _run(application.run_forever())


@app.command()
def replay(
    config_path: Path | None = ConfigOpt,
    start: str | None = typer.Option(None, help="Start time, ISO 8601 (UTC if no zone)"),
    end: str | None = typer.Option(None, help="End time, ISO 8601 (UTC if no zone)"),
    speed: float = typer.Option(0.0, help="0 replays as fast as possible, 1 is real time"),
) -> None:
    """Replay recorded market data through the full detection and execution pipeline."""
    config = load_config(config_path)
    configure_logging("WARNING", json=False)

    async def _replay() -> None:
        from arbiter.core.clock import SimulatedClock
        from arbiter.replay.engine import ReplayEngine
        from arbiter.runtime.app import replay_application

        application = replay_application(config)
        clock = application.clock
        assert isinstance(clock, SimulatedClock)
        engine = ReplayEngine(application.bus, clock, application.data_dir, speed=speed, drain_s=5.0)
        await application.start()
        try:
            stats = await engine.run(_parse_time(start), _parse_time(end))
            await asyncio.sleep(0.1)
        finally:
            await application.stop()
        table = Table(title="Replay result")
        table.add_column("Metric")
        table.add_column("Value")
        table.add_row("Recording files", str(stats.files))
        table.add_row("Events replayed", str(stats.events_published))
        for status, count in sorted(application.tracker.stats.by_status.items()):
            table.add_row(f"Opportunities {status}", str(count))
        table.add_row("Executions", str(application.engine.stats["executions"]))
        equity = application.portfolio.equity(config.report_ccy, application.fx)
        table.add_row(f"Final equity ({config.report_ccy})", str(equity.quantize(1) if equity is not None else "n/a"))
        console.print(table)

    _run(_replay())


if __name__ == "__main__":
    app()
