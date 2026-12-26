"""Vault maintenance commands: validate, fix, format."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

import typer

from arete.interface._common import make_typer, resolve_cli_config, stdout_to_stderr
from arete.interface._options import DryRunOption, JsonOption

vault_app = make_typer(name="vault", help="Vault maintenance: validate, fix, format.")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@vault_app.command("check")
def check(
    path: Annotated[Path, typer.Argument(help="Path to the markdown file to check.")],
    json_output: JsonOption = False,
):
    """Validate a single file for arete compatibility.

    Check YAML syntax and required fields. Exits 1 when validation fails or
    the path is missing/invalid (in both plain and --json modes).
    """
    from arete.application.validation import validate_arete_file

    target = path.expanduser()

    if not target.exists():
        result = validate_arete_file(target)
        if json_output:
            typer.echo(json.dumps(asdict(result)))
        else:
            typer.secho("File not found.", fg="red", err=True)
        raise typer.Exit(1)

    if target.is_dir():
        msg = "Path is a directory, expected a markdown file."
        if json_output:
            payload = {"ok": False, "errors": [{"line": 0, "message": msg}], "stats": {}}
            typer.echo(json.dumps(payload))
        else:
            typer.secho(msg, fg="red", err=True)
        raise typer.Exit(1)

    if json_output:
        with stdout_to_stderr():
            result = validate_arete_file(target)
        typer.echo(json.dumps(asdict(result)))
        if not result.ok:
            raise typer.Exit(1)
        return

    result = validate_arete_file(target)
    if result.ok:
        typer.secho("✅ Valid arete file!", fg="green")
        typer.echo(f"  Deck: {result.stats['deck']}")
        typer.echo(f"  Cards: {result.stats['cards_found']}")
        typer.echo(
            "  Ids shared with other files are not checked here: "
            "`arete graph check` reports them and a sync refuses them."
        )
    else:
        typer.secho("❌ Validation Failed:", fg="red")
        for err in result.errors:
            loc = f"L{err.get('line', '?')}"
            typer.echo(f"  [{loc}] {err['message']}")
        raise typer.Exit(1)


@vault_app.command("fix")
def fix(
    path: Annotated[Path, typer.Argument(help="Path to the markdown file to fix.")],
    json_output: JsonOption = False,
):
    """Attempt to automatically fix common format errors in a file."""
    from arete.application.validation import fix_arete_file

    target = path.expanduser()

    if not target.exists():
        typer.secho("File not found.", fg="red", err=True)
        raise typer.Exit(1)

    if target.is_dir():
        typer.secho("Path is a directory, expected a markdown file.", fg="red", err=True)
        raise typer.Exit(1)

    if json_output:
        with stdout_to_stderr():
            outcome = fix_arete_file(target)
        typer.echo(json.dumps(asdict(outcome)))
        return

    outcome = fix_arete_file(target)
    if not outcome.changed:
        typer.secho("✅ No fixable issues found.", fg="green")
        if outcome.still_has_errors:
            typer.secho(
                "  (Note: File still has validation errors that cannot be auto-fixed)", fg="yellow"
            )
    else:
        typer.secho("✨ File auto-fixed!", fg="green")
        typer.echo("  Normalized YAML frontmatter.")


@vault_app.command("format")
def format_cmd(
    ctx: typer.Context,
    path: Annotated[
        Path | None,
        typer.Argument(help="Path to vault or file. Defaults to config."),
    ] = None,
    dry_run: DryRunOption = None,
):
    """[bold blue]Format[/bold blue] YAML frontmatter in your vault.

    Normalize serialization to use stripped block scalars (|-).
    """
    from arete.application.config import VaultRootUnknown
    from arete.composition.orchestrator import (
        EXIT_SYNC_LOCKED,
        SyncLocked,
        opened_locked_vault_service,
    )

    if path is not None and not path.expanduser().exists():
        typer.secho(f"Error: path not found: {path}", fg="red", err=True)
        raise typer.Exit(1)

    config = resolve_cli_config(ctx, root_input=path, dry_run=dry_run)
    try:
        with opened_locked_vault_service(config) as vault:
            typer.echo(f"✨ Formatting vault: {vault.root}")
            count = vault.format_vault(dry_run=config.dry_run)
    except SyncLocked as e:
        typer.secho(f"Error: {e}", fg="red", err=True)
        raise typer.Exit(EXIT_SYNC_LOCKED) from e
    except VaultRootUnknown as e:
        typer.secho(f"Error: {e}", fg="red", err=True)
        raise typer.Exit(1) from e

    if config.dry_run:
        typer.secho(f"\n[DRY RUN] Would have formatted {count} files.", fg="yellow")
    else:
        typer.secho(f"\n✅ Formatted {count} files.", fg="green")
