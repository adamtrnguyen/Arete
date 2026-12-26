"""Typed in-memory `ContentCache` fake implementing the domain port."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from arete.domain.interfaces import ContentCache


class FakeContentCache(ContentCache):
    """In-memory `ContentCache` implementation for unit tests."""

    def __init__(
        self,
        notes: dict[tuple[str, int], tuple[str, str | None]] | None = None,
        files: dict[str, tuple[float, int, dict[str, Any]]] | None = None,
    ) -> None:
        """Seed optional initial note and file-stat entries."""
        self.notes: dict[tuple[str, int], tuple[str, str | None]] = dict(notes or {})
        self.files: dict[str, tuple[float, int, dict[str, Any]]] = dict(files or {})
        self.graph_files: dict[str, tuple[float, int, dict[str, Any]]] = {}
        self.get_note_calls: list[tuple[Path, int]] = []
        self.set_notes_batches: list[list[tuple[Path, int, str, str]]] = []
        self.preloaded = 0
        self.cleared = 0

    def get_file_meta_by_stat(
        self, md_path: Path, mtime: float, size: int
    ) -> dict[str, Any] | None:
        hit = self.files.get(Path(md_path).as_posix())
        if hit is None:
            return None
        saved_mtime, saved_size, meta = hit
        if saved_size == size and abs(saved_mtime - mtime) < 0.001:
            return meta
        return None

    def set_file_meta(
        self,
        md_path: Path,
        current_hash: str,
        meta: dict[str, Any],
        mtime: float = 0.0,
        size: int = 0,
    ) -> None:
        del current_hash
        self.files[Path(md_path).as_posix()] = (mtime, size, meta)

    def set_file_metas(self, rows: list[tuple[Path, str, dict[str, Any], float, int]]) -> None:
        for md_path, _hash, meta, mtime, size in rows:
            self.files[Path(md_path).as_posix()] = (mtime, size, meta)

    def get_note(self, md_path: Path, card_index: int) -> tuple[str, str | None] | None:
        self.get_note_calls.append((md_path, card_index))
        return self.notes.get((Path(md_path).as_posix(), card_index))

    def set_notes(self, rows: list[tuple[Path, int, str, str]]) -> None:
        self.set_notes_batches.append(list(rows))
        for md_path, idx, content_hash, note_json in rows:
            self.notes[(Path(md_path).as_posix(), idx)] = (content_hash, note_json)

    def preload(self) -> None:
        self.preloaded += 1

    def get_graph_meta_by_stat(
        self, md_path: Path, mtime: float, size: int
    ) -> dict[str, Any] | None:
        hit = self.graph_files.get(Path(md_path).as_posix())
        if hit is None:
            return None
        saved_mtime, saved_size, meta = hit
        if saved_size == size and abs(saved_mtime - mtime) < 0.001:
            return meta
        return None

    def set_graph_metas(self, rows: list[tuple[Path, dict[str, Any], float, int]]) -> None:
        for md_path, meta, mtime, size in rows:
            self.graph_files[Path(md_path).as_posix()] = (mtime, size, meta)

    def clear(self) -> None:
        self.notes.clear()
        self.files.clear()
        self.graph_files.clear()
        self.cleared += 1
