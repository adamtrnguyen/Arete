"""Shared Typer option types and help panels — single source of truth across commands."""

from pathlib import Path
from typing import Annotated, Literal

import typer

BackendChoice = Literal["auto", "ankiconnect", "direct"]

ANKI_PANEL = "Anki Connection"
OUTPUT_PANEL = "Output"
SYNC_PANEL = "Sync Behavior"

BackendOption = Annotated[
    BackendChoice | None,
    typer.Option(
        help="Anki backend: auto, ankiconnect, or direct.",
        rich_help_panel=ANKI_PANEL,
    ),
]
AnkiConnectUrlOption = Annotated[
    str | None,
    typer.Option(
        help="Custom AnkiConnect HTTP endpoint.",
        rich_help_panel=ANKI_PANEL,
    ),
]
AnkiBaseOption = Annotated[
    Path | None,
    typer.Option(
        help="Custom Anki base directory (direct backend).",
        rich_help_panel=ANKI_PANEL,
    ),
]
JsonOption = Annotated[
    bool,
    typer.Option(
        "--json",
        help="Print result as a single JSON value on stdout.",
        rich_help_panel=OUTPUT_PANEL,
    ),
]
DryRunOption = Annotated[
    bool | None,
    typer.Option(
        "--dry-run/--no-dry-run",
        help="Preview changes without applying them.",
        rich_help_panel=SYNC_PANEL,
    ),
]
