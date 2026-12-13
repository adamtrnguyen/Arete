"""Arete CLI — root router, global options, and subgroup registration."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from arete.interface._common import (
    CliState,
    configure_cli_logging,
    make_typer,
    open_in_os,
    resolve_cli_config,
    utf8_console,
)
from arete.interface.anki_commands import anki_app
from arete.interface.config_commands import config_app, report
from arete.interface.queue_commands import graph_app, queue
from arete.interface.sync_commands import sync
from arete.interface.vault_commands import vault_app

app = make_typer(help="arete: Pro-grade Obsidian to Anki sync tool.")

app.add_typer(vault_app, name="vault")
app.add_typer(anki_app, name="anki")
app.add_typer(config_app, name="config")
app.add_typer(graph_app, name="graph")

app.command("sync")(sync)
app.command("queue")(queue)
app.command("report")(report)


def _version_callback(show: bool) -> None:
    """Print the installed arete version and exit."""
    if not show:
        return
    from importlib.metadata import PackageNotFoundError, version

    try:
        ver = version("arete")
    except PackageNotFoundError:
        ver = "unknown"
    typer.echo(f"arete {ver}")
    raise typer.Exit()


@app.callback()
def main_callback(
    ctx: typer.Context,
    verbose: Annotated[
        int,
        typer.Option(
            "--verbose",
            "-v",
            count=True,
            help="Increase verbosity (-v for DEBUG). Overrides config.toml verbose.",
        ),
    ] = 0,
    config_file: Annotated[
        Path | None,
        typer.Option(
            "--config",
            help="Path to TOML config file (overrides default ~/.config/arete/config.toml).",
        ),
    ] = None,
    show_version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = False,
):
    """Global settings for arete."""
    _ = show_version
    utf8_console()
    configure_cli_logging(verbose)
    # Default config verbosity is 1 (INFO); -v bumps to 2 (DEBUG), -vv to 3, etc.
    # Leave None when omitted so config.toml and ARETE_VERBOSE are respected.
    ctx.obj = CliState(
        verbose=(1 + verbose) if verbose > 0 else None,
        config_file=config_file,
    )


@app.command()
def init():
    """Launch the interactive setup wizard."""
    from arete.interface.wizard import run_init_wizard

    if not run_init_wizard():
        raise typer.Exit(1)


@app.command()
def logs(ctx: typer.Context):
    """Open the log directory."""
    config = resolve_cli_config(ctx)
    if not config.log_dir.exists():
        config.log_dir.mkdir(parents=True, exist_ok=True)
    open_in_os(config.log_dir)
