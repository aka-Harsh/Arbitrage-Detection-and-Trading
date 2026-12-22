"""Command-line entry point: ``arbiter --help``."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from arbiter import __version__
from arbiter.config.loader import load_config

app = typer.Typer(help="Arbiter: multi-market arbitrage detection and paper trading.", no_args_is_help=True)
console = Console()


@app.command()
def version() -> None:
    """Print the version."""
    console.print(f"arbiter {__version__}")


@app.command("check-config")
def check_config(path: Path | None = typer.Option(None, help="Override file merged over default.yaml")) -> None:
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


if __name__ == "__main__":
    app()
