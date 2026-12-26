"""Sync command and terminal progress/prompt adapters."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from collections.abc import Generator
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from arete.interface._common import resolve_cli_config, stdout_to_stderr
from arete.interface._options import (
    ANKI_PANEL,
    OUTPUT_PANEL,
    SYNC_PANEL,
    AnkiBaseOption,
    AnkiConnectUrlOption,
    BackendOption,
    DryRunOption,
)

if TYPE_CHECKING:
    from arete.application.config import AppConfig
    from arete.application.sync.pipeline import ProgressAdvance

logger = logging.getLogger(__name__)


@contextlib.contextmanager
def _stderr_progress(total: int) -> Generator[ProgressAdvance, None, None]:
    """Render a transient Rich progress bar on stderr for interactive sync runs."""
    from rich.console import Console
    from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn

    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TextColumn("{task.fields[status]}"),
        console=Console(stderr=True),
        transient=True,
    ) as progress:
        task_id = progress.add_task("Processing", total=total, status="")

        def _advance(generated: int, synced: int, failed: int) -> None:
            progress.update(
                task_id,
                advance=1,
                status=f"gen={generated} ok={synced} err={failed}",
            )

        yield _advance


def _sync_json(stats, message: str | None) -> dict:
    """The sync report: the shape is documented in docs/CLI.md (sync, --json)."""
    return {
        "ok": message is None,
        "generated": stats.total_generated if stats else 0,
        "changed": stats.total_imported if stats else 0,
        "errors": stats.total_errors if stats else 0,
        "message": message,
        "prune": stats.prune.to_dict() if stats and stats.prune else None,
    }


def _confirm_prune_at_prompt(_report) -> bool:
    """Ask before prune deletes. Called only when interactive (non-JSON + TTY stdin)."""
    try:
        val = input("\nAre you sure you want to proceed? Type 'yes' to confirm: ")
    except EOFError:
        return False
    return val.strip().lower() == "yes"


def _run_sync_cli(config: AppConfig, *, confirm_prune: bool | str, json_output: bool) -> None:
    """Run sync with one shared exception/exit policy for plain and --json modes.

    In --json mode, everything the run prints goes to stderr so stdout holds the JSON
    report alone, and interactive prompts / Rich progress bars are disabled. Exit codes
    match across modes: 0 on success, 1 on failure, 75 when locked, 143 on SIGTERM.
    """
    from arete.composition.orchestrator import (
        EXIT_SYNC_LOCKED,
        EXIT_SYNC_TERMINATED,
        SYNC_TERMINATED_MESSAGE,
        SyncFailedError,
        SyncLocked,
        run_sync_logic,
    )

    prompt = None if json_output else _confirm_prune_at_prompt
    progress_tracker = _stderr_progress if (not json_output and sys.stderr.isatty()) else None

    stats = None
    message: str | None = None
    exit_code = 0

    with stdout_to_stderr() if json_output else contextlib.nullcontext():
        try:
            stats = asyncio.run(
                run_sync_logic(
                    config,
                    confirm_prune=confirm_prune,
                    prompt=prompt,
                    progress_tracker=progress_tracker,
                )
            )
        except asyncio.CancelledError:
            typer.echo(SYNC_TERMINATED_MESSAGE, err=True)
            message, exit_code = SYNC_TERMINATED_MESSAGE, EXIT_SYNC_TERMINATED
        except SyncLocked as e:
            typer.echo(str(e), err=True)
            message, exit_code = str(e), EXIT_SYNC_LOCKED
        except SyncFailedError as e:
            stats, message, exit_code = e.stats, str(e), 1
        except Exception as e:
            if not json_output:
                raise
            logger.exception("[sync] stopped by an error")
            message, exit_code = str(e) or type(e).__name__, 1

    if json_output:
        typer.echo(json.dumps(_sync_json(stats, message)))
    if exit_code:
        raise typer.Exit(exit_code)


def sync(
    ctx: typer.Context,
    path: Annotated[
        Path | None,
        typer.Argument(
            help=(
                "Path to Obsidian vault or Markdown file. "
                "Defaults to 'vault_root' in config, or CWD."
            )
        ),
    ] = None,
    backend: BackendOption = None,
    prune: Annotated[
        bool | None,
        typer.Option(
            "--prune/--no-prune",
            help="Prune orphaned cards from Anki.",
            rich_help_panel=SYNC_PANEL,
        ),
    ] = None,
    force: Annotated[
        bool | None,
        typer.Option(
            "--force/--no-force",
            "-f",
            help="Re-send every card, ignoring the content cache. Does not confirm a prune.",
            rich_help_panel=SYNC_PANEL,
        ),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Confirm the prune: delete the Arete notes and decks it lists, without asking.",
            rich_help_panel=SYNC_PANEL,
        ),
    ] = False,
    confirm_plan: Annotated[
        str | None, typer.Option("--confirm-plan", help="Confirm just this prune preview digest.")
    ] = None,
    clear_cache: Annotated[
        bool | None,
        typer.Option(
            "--clear-cache/--no-clear-cache",
            help="Empty the content cache first so every file is parsed again.",
            rich_help_panel=SYNC_PANEL,
        ),
    ] = None,
    dry_run: DryRunOption = None,
    anki_connect_url: AnkiConnectUrlOption = None,
    anki_media_dir: Annotated[
        Path | None,
        typer.Option(
            help="Custom Anki media directory.",
            rich_help_panel=ANKI_PANEL,
        ),
    ] = None,
    anki_base: AnkiBaseOption = None,
    workers: Annotated[
        int | None,
        typer.Option(help="Parallel sync workers.", rich_help_panel=SYNC_PANEL),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help=(
                "Print one JSON object on stdout: {ok, generated, changed, errors, message, "
                "prune}. Never asks: an unconfirmed prune returns its preview. See docs/CLI.md."
            ),
            rich_help_panel=OUTPUT_PANEL,
        ),
    ] = False,
):
    """[bold green]Sync[/bold green] your Obsidian notes to Anki."""
    if path is not None and not path.expanduser().exists():
        msg = f"Path not found: {path}"
        typer.secho(f"Error: {msg}", fg="red", err=True)
        if json_output:
            typer.echo(json.dumps(_sync_json(None, msg)))
        raise typer.Exit(1)

    on_error = (lambda msg: typer.echo(json.dumps(_sync_json(None, msg)))) if json_output else None
    config = resolve_cli_config(
        ctx,
        on_error=on_error,
        root_input=path,
        backend=backend,
        prune=prune,
        force=force,
        clear_cache=clear_cache,
        dry_run=dry_run,
        anki_connect_url=anki_connect_url,
        anki_media_dir=anki_media_dir,
        anki_base=anki_base,
        workers=workers,
    )

    approval = confirm_plan if confirm_plan is not None else yes
    _run_sync_cli(config, confirm_prune=approval, json_output=json_output)
