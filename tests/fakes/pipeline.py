"""Typed fakes and DI helpers for testing `run_pipeline` without `MagicMock`."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from arete.domain.models import AnkiNote, UpdateItem
from arete.domain.vault import ScannedFile, VaultSnapshot


class FakePipelineVault:
    """In-memory `VaultService` double serving a fixed `VaultSnapshot`."""

    def __init__(
        self,
        files: list[ScannedFile] | None = None,
        unreadable: list[tuple[Path, str]] | None = None,
    ) -> None:
        """Seed the scanned files and unreadable entries served by `snapshot()`."""
        self._files = list(files) if files is not None else []
        self._unreadable = list(unreadable) if unreadable is not None else []
        self.write_refused: list[tuple[Path, int, str]] = []
        self.apply_calls: list[tuple[list[UpdateItem], bool]] = []
        self.recorded_synced: list[Path] = []

    def snapshot(self) -> VaultSnapshot:
        return VaultSnapshot(tuple(self._files), tuple(self._unreadable))

    def assign_ids(
        self, _path: Path, *, dry_run: bool = False
    ) -> tuple[int, dict[str, Any], dict[int, str]]:
        return 0, {}, {}

    def apply_updates(self, updates: list[UpdateItem], *, dry_run: bool = False) -> set[Path]:
        self.apply_calls.append((list(updates), dry_run))
        return set()

    def record_synced(self, paths: Iterable[Path]) -> None:
        self.recorded_synced.extend(paths)


class FakePipelineParser:
    """In-memory `MarkdownParser` double returning canned notes or raising an injected error."""

    def __init__(
        self,
        notes: list[AnkiNote] | None = None,
        *,
        inventory: list[dict[str, Any]] | None = None,
        error: Exception | None = None,
    ) -> None:
        """Seed notes, inventory rows, or an exception raised by `parse_file`."""
        self._notes = list(notes) if notes is not None else []
        self._inventory = list(inventory) if inventory is not None else []
        self._error = error
        self.contested_nids: dict[str, list[str]] = {}
        self.duplicate_ids: dict[str, list[str]] = {}

    def declared_id(self, _card: Any) -> str | None:
        return None

    def extract_raw_nid(self, _card: Any) -> str | None:
        return None

    def parse_file(
        self,
        _md_file: Path,
        _meta: dict[str, Any],
        _cache: Any,
        _name_index: Any,
        _is_fresh: bool,
    ) -> tuple[list[AnkiNote], list[int], list[dict[str, Any]]]:
        if self._error is not None:
            raise self._error
        return list(self._notes), [], list(self._inventory)


class FakePipelineCache:
    """In-memory `ContentCache` double recording `set_notes` batches."""

    def __init__(self) -> None:
        """Initialize an empty batch log."""
        self.batches: list[list[tuple[Path, int, str, str]]] = []

    def set_notes(self, rows: list[tuple[Path, int, str, str]]) -> None:
        self.batches.append(list(rows))


class FakePipelineBridge:
    """In-memory `SyncBackend` / `NoteSync` double for pipeline orchestration tests."""

    def __init__(
        self,
        updates: list[UpdateItem] | None = None,
        *,
        sync_handler: Callable[[list[Any]], Any] | None = None,
        error: Exception | None = None,
        decks: list[str] | None = None,
    ) -> None:
        """Seed canned sync updates, an async handler, an error, or prune decks."""
        self.dry_run = False
        self._updates = list(updates) if updates is not None else []
        self._sync_handler = sync_handler
        self._error = error
        self._decks = list(decks) if decks is not None else ["Default"]
        self.sync_batches: list[list[Any]] = []

    async def prefetch(self, _nid_owners: Any, _models: Any) -> None:
        return None

    async def sync_notes(self, batch: list[Any]) -> list[UpdateItem]:
        self.sync_batches.append(list(batch))
        if self._sync_handler is not None:
            return await self._sync_handler(batch)
        if self._error is not None:
            raise self._error
        return list(self._updates)

    async def get_deck_names(self) -> list[str]:
        return list(self._decks)

    async def get_filtered_deck_names(self) -> set[str]:
        return set()


def note_sync_factory_for(fake: Any) -> Callable[..., Any]:
    """Return a `note_sync_factory` for `run_pipeline` that yields `fake`.

    A fake with a `dry_run` attribute receives the run's `dry_run` flag. A fake lacking
    `rewrite_fields` gets an async stub recording rewritten field updates.
    """
    if not hasattr(fake, "rewrite_fields"):
        fake.rewritten = []

        async def rewrite_fields(items: Any) -> dict:
            fake.rewritten.extend(items)
            return {}

        fake.rewrite_fields = rewrite_fields

    def build(_store: Any, _claims: Any = None, _logger: Any = None, dry_run: bool = False) -> Any:
        if hasattr(fake, "dry_run"):
            fake.dry_run = dry_run
        return fake

    return build
