"""Configuration inspection/editing and Anki review issue report commands."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from arete.interface._common import (
    get_cli_state,
    make_typer,
    open_in_os,
    resolve_cli_config,
    stdout_to_stderr,
)
from arete.interface._options import (
    AnkiBaseOption,
    AnkiConnectUrlOption,
    BackendOption,
    JsonOption,
)

if TYPE_CHECKING:
    from arete.application.config import AppConfig

config_app = make_typer(name="config", help="Manage arete configuration.")

_SECRET_CONFIG_KEYS = frozenset({"anki_connect_api_key"})


def _redact_config(config: AppConfig) -> dict:
    """Serialize resolved `AppConfig` for display, redacting secret fields."""
    out: dict = {}
    for key, value in config.model_dump().items():
        if key in _SECRET_CONFIG_KEYS and value is not None:
            out[key] = "***"
        elif isinstance(value, Path):
            out[key] = str(value)
        else:
            out[key] = value
    return out


# ---------------------------------------------------------------------------
# Config subgroup
# ---------------------------------------------------------------------------


@config_app.command("show")
def config_show(ctx: typer.Context):
    """Display final resolved configuration as JSON (secrets redacted)."""
    config = resolve_cli_config(ctx, detect_anki=True)
    typer.echo(json.dumps(_redact_config(config), indent=2))


@config_app.command("open")
def config_open(ctx: typer.Context):
    """Open the config file in your default editor."""
    from arete.application.config import default_config_path

    state = get_cli_state(ctx)
    cfg_path = (
        state.config_file.expanduser() if state.config_file is not None else default_config_path()
    )
    if not cfg_path.exists():
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.touch()
    open_in_os(cfg_path)


# ---------------------------------------------------------------------------
# Report command
# ---------------------------------------------------------------------------


def _clear_reports_cli(
    clear: int,
    *,
    config: AppConfig,
    json_output: bool,
) -> None:
    """Clear stored card reports and reconcile suspension state in Anki."""
    from arete.application.report_service import clear_and_reconcile_reports
    from arete.composition.factory import opened_anki_bridge

    indices = None if clear == 0 else [clear]
    if json_output:
        with stdout_to_stderr():
            outcome = asyncio.run(
                clear_and_reconcile_reports(indices, lambda: opened_anki_bridge(config))
            )
        typer.echo(json.dumps(asdict(outcome), indent=2, ensure_ascii=False))
        if outcome.unsuspend_error is not None:
            raise typer.Exit(code=1)
        return

    outcome = asyncio.run(clear_and_reconcile_reports(indices, lambda: opened_anki_bridge(config)))
    if not outcome.cleared:
        typer.secho("No reports to clear.", fg="yellow")
        return
    if outcome.unsuspend_error is not None:
        typer.secho(
            f"Cleared {len(outcome.cleared)} report(s), but unsuspending "
            f"{len(outcome.to_unsuspend)} card(s) FAILED: {outcome.unsuspend_error}\n"
            f"Those cards are still suspended. With Anki open, run: "
            f"arete anki unsuspend --cids {','.join(str(c) for c in outcome.to_unsuspend)}",
            fg="red",
            err=True,
        )
        raise typer.Exit(code=1)
    if outcome.unsuspended:
        typer.secho(
            f"Cleared {len(outcome.cleared)} report(s), "
            f"unsuspended {len(outcome.to_unsuspend)} card(s).",
            fg="green",
        )
    else:
        typer.secho(f"Cleared {len(outcome.cleared)} report(s).", fg="green")


def report(
    ctx: typer.Context,
    json_output: JsonOption = False,
    clear: Annotated[
        int | None,
        typer.Option(
            "--clear",
            min=0,
            help="Clear reports. Pass 0 to clear all, or a 1-based index to clear one.",
        ),
    ] = None,
    backend: BackendOption = None,
    anki_connect_url: AnkiConnectUrlOption = None,
    anki_base: AnkiBaseOption = None,
):
    """Show or clear reported card issues from Anki review sessions."""
    from arete.application.report_service import load_reports

    if clear is not None:
        # Resolve & validate config BEFORE clear_reports() mutates reports.json on disk.
        config = resolve_cli_config(
            ctx,
            backend=backend,
            anki_connect_url=anki_connect_url,
            anki_base=anki_base,
        )
        _clear_reports_cli(clear, config=config, json_output=json_output)
        return

    reports = load_reports()
    if json_output:
        typer.echo(json.dumps(reports, indent=2, ensure_ascii=False))
        return

    if not reports:
        typer.secho("No reported cards.", fg="green")
        return

    typer.echo(f"Reported cards: {len(reports)}\n")
    for i, r in enumerate(reports, 1):
        file_path = r.get("file_path", "?")
        line = r.get("line", "?")
        arete_id = r.get("arete_id", "")
        front = r.get("front", "")
        note = r.get("note", "")
        ts = r.get("timestamp", "")

        # Format timestamp: strip timezone offset for display
        when = ts[:16].replace("T", " ") if ts else "?"

        id_part = f" ({arete_id})" if arete_id else ""
        typer.echo(f"{i}. {file_path}:{line}{id_part}")
        typer.echo(f"   Front: {front}")
        typer.echo(f"   Issue: {note}")
        typer.echo(f"   When:  {when}")
        typer.echo()
