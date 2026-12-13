"""Anki Repository.

Provides direct access to the Anki Collection (SQLite) using the `anki` python library.
"""

from __future__ import annotations

import logging
import os
import pickle
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from anki.collection import Collection as AnkiCollection

# Deferred until __enter__ so importing Arete/AnkiConnect never pays anki's ~78ms load cost.
# Tests may patch `arete.infrastructure.anki.repository.Collection` directly.
Collection: Any = None

logger = logging.getLogger(__name__)


def _collection_cls() -> Any:
    if Collection is not None:
        return Collection
    from anki.collection import Collection as _Collection

    return _Collection


class AnkiRepository:
    """Direct interface to Anki's database."""

    def __init__(self, base_path: Path | None = None, profile_name: str | None = None):
        """Initialize AnkiRepository."""
        if not base_path:
            raise ValueError("Anki base path must be provided.")

        self.base_path = base_path
        self.profile_name = profile_name
        self.col: AnkiCollection | None = None
        self._saved_cwd: str | None = None

    def _resolve_collection_path(self) -> Path:
        """Determine the path to collection.anki2 by checking prefs21.db for the active profile."""
        # If profile explicitly set, use it without requiring prefs21.db
        if self.profile_name:
            return self.base_path / self.profile_name / "collection.anki2"

        prefs_db = self.base_path / "prefs21.db"
        if not prefs_db.exists():
            raise FileNotFoundError(f"Anki prefs not found at {prefs_db}")

        # Otherwise read last loaded profile (read-only so we never contend on write locks)
        conn = sqlite3.connect(f"{prefs_db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            res = conn.execute("select cast(data as blob) from profiles where name = '_global'")
            data = res.fetchone()
            if not data:
                raise ValueError("Could not read global profile data from prefs21.db")

            meta = pickle.loads(data[0])  # noqa: S301 - Anki stores prefs21.db metadata as pickle
            last_profile = meta.get("last_loaded_profile_name")

            if not last_profile:
                # No profile is guessed: an ambiguous collection is an error.
                raise ValueError("Could not determine last loaded profile.")

            self.profile_name = last_profile
            return self.base_path / last_profile / "collection.anki2"

        finally:
            conn.close()

    def __enter__(self) -> AnkiRepository:
        """Enter context manager and open the Anki collection."""
        path = self._resolve_collection_path()

        # Save CWD: opening a Collection changes it.
        self._saved_cwd = os.getcwd()

        try:
            self.col = _collection_cls()(str(path))
        except Exception as e:
            # Restore CWD if init fails
            os.chdir(self._saved_cwd)
            hint = ""
            if "already open" in str(e):
                # Anki holds the collection, so it cannot be opened here: with backend
                # `direct`, or with `auto` when the add-on did not answer in time.
                hint = (
                    " Anki is running and holds the collection. Close Anki, or reach it"
                    " through the arete AnkiConnect add-on (backend auto or ankiconnect,"
                    " with the add-on enabled)."
                )
            raise OSError(f"Could not open Anki collection at {path}: {e}.{hint}") from e

        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Exit context manager and close the Anki collection."""
        try:
            if self.col:
                self.col.close()
        finally:
            self.col = None
            # Restore CWD even if col.close() raised
            if self._saved_cwd is not None:
                os.chdir(self._saved_cwd)
                self._saved_cwd = None

    def require_col(self) -> AnkiCollection:
        """Return the open Anki collection, or raise OSError if not open."""
        if self.col is None:
            raise OSError("Anki collection did not open")
        return self.col

    def find_notes(self, query: str) -> list[int]:
        """Return list of note IDs matching the query."""
        if not self.col:
            raise RuntimeError("Collection not open")
        return list(self.col.find_notes(query))
