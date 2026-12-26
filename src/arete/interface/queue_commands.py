"""Study queue builder and dependency graph diagnostics commands."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from arete.domain.constants import DEFAULT_MAX_QUEUE_SIZE, DEFAULT_PREREQ_DEPTH, QueueAlgo
from arete.interface._common import make_typer, resolve_cli_config, stdout_to_stderr
from arete.interface._options import (
    OUTPUT_PANEL,
    AnkiBaseOption,
    AnkiConnectUrlOption,
    BackendOption,
    JsonOption,
)

if TYPE_CHECKING:
    from arete.application.config import AppConfig

graph_app = make_typer(name="graph", help="Dependency graph diagnostics.")


def _resolve_graph_root(config: AppConfig) -> Path:
    """Return the directory root for graph/queue commands.

    Directories (including vault subfolders) stay scoped as given. A single file path
    resolves to its enclosing vault root, exiting 1 cleanly when no vault is found.
    """
    from arete.application.config import VaultRootUnknown, require_vault_root

    assert config.root_input is not None
    if not config.root_input.exists():
        typer.secho(f"Error: path not found: {config.root_input}", fg="red", err=True)
        raise typer.Exit(1)
    if config.root_input.is_file():
        try:
            return require_vault_root(config)
        except VaultRootUnknown as e:
            typer.secho(f"Error: {e}", fg="red", err=True)
            raise typer.Exit(1) from e
    return config.root_input


# ---------------------------------------------------------------------------
# Queue command
# ---------------------------------------------------------------------------


def queue(
    ctx: typer.Context,
    path: Annotated[
        Path | None, typer.Argument(help="Path to Obsidian vault. Defaults to config.")
    ] = None,
    deck: Annotated[str | None, typer.Option(help="Filter by deck name.")] = None,
    depth: Annotated[int, typer.Option(help="Prerequisite search depth.")] = DEFAULT_PREREQ_DEPTH,
    include_new: Annotated[
        bool, typer.Option("--include-new", help="Include new (unreviewed) cards.")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show plan without creating decks.")
    ] = False,
    cross_deck: Annotated[
        bool,
        typer.Option(
            "--cross-deck",
            help="Pull in prerequisites from other decks. Without this, --deck is an isolated set.",
        ),
    ] = False,
    algo: Annotated[
        QueueAlgo,
        typer.Option(
            "--algo",
            help=(
                "Queue algorithm. "
                "'static' = build once and study as-is. "
                "'dynamic' = ready-frontier ordering for prerequisite-aware sequencing."
            ),
        ),
    ] = "static",
    max_cards: Annotated[
        int, typer.Option(help="Most cards in the queue.")
    ] = DEFAULT_MAX_QUEUE_SIZE,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help=(
                "Print the queue as JSON: {deck, due_count, total_with_prereqs, queue}, "
                "each queue item {position, id, title, file, is_prereq}."
            ),
            rich_help_panel=OUTPUT_PANEL,
        ),
    ] = False,
    backend: BackendOption = None,
    anki_connect_url: AnkiConnectUrlOption = None,
    anki_base: AnkiBaseOption = None,
):
    """Build a dependency-sorted filtered deck in Anki.

    Uses due cards by default (optionally includes new cards), resolves
    prerequisites up to --depth, and writes the ordered result to
    the filtered deck 'Arete::Queue'.

    When --deck is specified without --cross-deck, only cards in that deck
    are included (isolated set). Use --cross-deck to also pull in
    prerequisites from other decks.
    """
    from arete.application.config import cache_path_for
    from arete.application.queue.service import build_study_queue
    from arete.composition.factory import opened_anki_bridge, opened_cache

    config = resolve_cli_config(
        ctx,
        root_input=path,
        backend=backend,
        anki_connect_url=anki_connect_url,
        anki_base=anki_base,
    )
    vault_root = _resolve_graph_root(config)

    async def run():
        with opened_cache(cache_path_for(config)) as cache:
            async with opened_anki_bridge(config) as anki:
                return await build_study_queue(
                    anki,
                    vault_root,
                    deck=deck,
                    depth=depth,
                    max_cards=max_cards,
                    include_new=include_new,
                    cross_deck=cross_deck,
                    algo=algo,
                    dry_run=dry_run,
                    enrich=json_output,
                    cache=cache,
                )

    if json_output:
        try:
            with stdout_to_stderr():
                result = asyncio.run(run())
        except Exception as e:
            typer.secho(f"Error: {e}", fg="red", err=True)
            raise typer.Exit(1) from e
        typer.echo(json.dumps(_queue_json(result, deck)))
        if not dry_run and result.total_queued > 0 and not result.deck_created:
            typer.secho("Failed to create filtered deck.", fg="red", err=True)
            raise typer.Exit(1)
        return

    try:
        result = asyncio.run(run())
    except Exception as e:
        typer.secho(f"Error: {e}", fg="red", err=True)
        raise typer.Exit(1) from e
    _print_queue_summary(result)


def _print_queue_summary(result) -> None:
    """Render human-readable queue output and exit 1 if deck creation failed."""
    if result.due_count == 0:
        typer.secho("No cards found.", fg="yellow")
        return

    if result.unmapped_count > 0:
        typer.secho(
            f"WARNING: {result.unmapped_count}/{result.due_count}"
            " cards have no Arete ID tag."
            " Run 'arete sync' to assign IDs and fix this.",
            fg="yellow",
        )

    typer.echo(f"Due cards: {result.due_count} ({result.unmapped_count} without Arete IDs)")
    typer.echo(f"Algorithm: {result.algo}")
    if result.prereq_count:
        typer.echo(f"Prerequisites: {result.prereq_count}")
    typer.echo(f"Main queue: {result.main_count}")
    if result.missing_prereqs:
        typer.secho(f"Missing prereqs: {result.missing_prereqs}", fg="yellow")
    if result.dropped_prereqs:
        typer.secho(
            f"Left out by the queue size limit: {len(result.dropped_prereqs)} prereqs",
            fg="yellow",
        )
    if result.cycles:
        typer.secho(f"Cycles detected: {len(result.cycles)}", fg="yellow")

    if not result.dry_run and result.deck_created:
        typer.secho(
            f"Created '{result.deck_name}' with {result.deck_card_count} cards.",
            fg="green",
        )
    elif not result.dry_run and result.total_queued > 0 and not result.deck_created:
        typer.secho("Failed to create filtered deck.", fg="red", err=True)
        raise typer.Exit(1)


def _queue_json(result, deck: str | None) -> dict:
    """The queue as JSON: what the Obsidian queue builder draws."""
    return {
        "deck": deck or "All Decks",
        "due_count": result.due_count - result.unmapped_count,
        "total_with_prereqs": result.total_queued,
        "queue": [
            {
                "position": item.position,
                "id": item.id,
                "title": item.title,
                "file": item.file,
                "is_prereq": item.is_prereq,
            }
            for item in result.queue_items
        ],
    }


# ---------------------------------------------------------------------------
# Graph subgroup
# ---------------------------------------------------------------------------


def _print_graph_section(
    header: str, lines: list[str], *, color: str, empty_label: str | None = None
) -> None:
    """Print one section of the dependency graph health report."""
    if lines:
        typer.secho(f"\n{header}", fg=color)
        for line in lines:
            typer.echo(f"  {line}")
    elif empty_label:
        typer.secho(empty_label, fg="green")


def _print_graph_health(result) -> None:
    """Render the human-readable dependency graph health report."""
    typer.echo(
        f"Nodes: {result.total_nodes}  Edges: {result.total_edges}"
        f"  Components: {result.components}  Roots: {result.roots}"
    )
    _print_graph_section(
        f"Cycles: {len(result.cycles)}",
        [" -> ".join(entry.title for entry in cycle) for cycle in result.cycles],
        color="red",
        empty_label="Cycles: 0",
    )
    _print_graph_section(
        f"Isolated cards (no deps in or out): {len(result.isolated_nodes)}",
        [f"{entry.title}  ({Path(entry.file).name})" for entry in result.isolated_nodes],
        color="yellow",
        empty_label="Isolated: 0",
    )
    unresolved = [
        f"{entry.title} -> {ref}  (missing)"
        for entry in result.unresolved_refs
        for ref in entry.missing_refs
    ]
    _print_graph_section(
        f"Unresolved references: {len(unresolved)}",
        unresolved,
        color="red",
        empty_label="Unresolved: 0",
    )
    if result.components > 1:
        typer.secho(f"\nConnected components: {result.components}", fg="yellow")
    _print_graph_section(
        f"Files that could not be parsed (their cards are missing from the graph): "
        f"{len(result.skipped_files)}",
        list(result.skipped_files),
        color="red",
    )
    _print_graph_section(
        f"Arete ids used by more than one card (only the first is synced/queued): "
        f"{len(result.duplicate_ids)}",
        [
            f"{dup.card_id}: {', '.join(Path(f).name for f in dup.files)}"
            for dup in result.duplicate_ids
        ],
        color="red",
    )


@graph_app.command("check")
def graph_check(
    ctx: typer.Context,
    path: Annotated[Path | None, typer.Argument(help="Vault path override.")] = None,
    json_output: JsonOption = False,
):
    """Check dependency graph health: cycles, isolated cards, missing refs, components."""
    from arete.application.config import cache_path_for
    from arete.application.queue.graph_resolver import check_graph_health
    from arete.composition.factory import opened_cache

    config = resolve_cli_config(ctx, root_input=path)
    vault_root = _resolve_graph_root(config)

    if json_output:
        with stdout_to_stderr(), opened_cache(cache_path_for(config)) as cache:
            result = check_graph_health(vault_root, cache=cache)
        typer.echo(json.dumps(asdict(result), indent=2))
        if not result.ok:
            raise typer.Exit(1)
        return

    with opened_cache(cache_path_for(config)) as cache:
        result = check_graph_health(vault_root, cache=cache)
    _print_graph_health(result)
    if not result.ok:
        raise typer.Exit(1)


@graph_app.command("export")
def graph_export(
    ctx: typer.Context,
    path: Annotated[Path | None, typer.Argument(help="Vault path override.")] = None,
):
    """Print the resolved dependency graph as JSON (what the Obsidian graph views draw)."""
    from arete.application.config import cache_path_for
    from arete.application.queue.graph_resolver import export_graph
    from arete.composition.factory import opened_cache

    config = resolve_cli_config(ctx, root_input=path)
    vault_root = _resolve_graph_root(config)

    with stdout_to_stderr(), opened_cache(cache_path_for(config)) as cache:
        graph = asdict(export_graph(vault_root, cache=cache))
    typer.echo(json.dumps(graph, separators=(",", ":")))
