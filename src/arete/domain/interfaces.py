"""Ports: what the application layer is allowed to ask of the outside world.

The role ports below are what each caller actually uses, so a use-case that only
plans a study queue never holds a handle that can delete decks. Type a use-case on
its role and the type checker refuses any call outside it. `AnkiBridge` stays as
the composite: it is the type of an adapter and of the shared test fake, nothing else.
"""

from abc import ABC, abstractmethod
from collections.abc import Collection, Sequence
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

from .models import HeldNote, NewNote, NoteChange, NoteTypeInfo


class ContentCache(ABC):
    """Abstract port for the file-content cache."""

    @abstractmethod
    def get_file_meta_by_stat(
        self, md_path: Path, mtime: float, size: int
    ) -> dict[str, Any] | None: ...

    @abstractmethod
    def set_file_meta(
        self,
        md_path: Path,
        current_hash: str,
        meta: dict[str, Any],
        mtime: float = 0.0,
        size: int = 0,
    ) -> None: ...

    @abstractmethod
    def set_file_metas(self, rows: list[tuple[Path, str, dict[str, Any], float, int]]) -> None:
        """Write (path, hash, meta, mtime, size) rows in one transaction, all or none."""
        ...

    @abstractmethod
    def get_note(self, md_path: Path, card_index: int) -> tuple[str, str | None] | None: ...

    @abstractmethod
    def set_notes(self, rows: list[tuple[Path, int, str, str]]) -> None:
        """Write (path, index, hash, note_json) rows in one transaction, all or none.

        The sync calls it once per batch, only with cards Anki has accepted.
        """
        ...

    @abstractmethod
    def preload(self) -> None:
        """Load cached file and card rows into memory in bulk for fast point lookups."""
        ...

    @abstractmethod
    def get_graph_meta_by_stat(
        self, md_path: Path, mtime: float, size: int
    ) -> dict[str, Any] | None:
        """Return cached graph frontmatter metadata for unchanged `(mtime, size)`, or None."""
        ...

    @abstractmethod
    def set_graph_metas(self, rows: list[tuple[Path, dict[str, Any], float, int]]) -> None:
        """Write `(path, meta, mtime, size)` graph-cache rows in one transaction."""
        ...

    @abstractmethod
    def clear(self) -> None: ...


class PrunePort(ABC):
    """What prune needs: deck and note reads, and the deletes. Used by application/sync only.

    Cards themselves are synced by `NoteSync` over a `NoteStorePort`.
    """

    @abstractmethod
    async def get_deck_names(self) -> list[str]:
        """Return list of all deck names present in Anki."""
        pass

    @abstractmethod
    async def get_filtered_deck_names(self) -> set[str]:
        """Return names of filtered (dynamic) decks present in Anki."""
        pass

    @abstractmethod
    async def get_notes_in_deck(self, deck_name: str) -> set[int]:
        """Every note ID in the deck (and its subdecks).

        Prune uses this to find the notes the vault no longer claims.
        """
        pass

    @abstractmethod
    async def get_note_tags(self, nids: list[int]) -> dict[int, list[str]]:
        """Return {anki_nid: tags} for the given notes. A missing note is left out.

        Used by the prune stage: only a note carrying an Arete id tag may be deleted.
        """
        pass

    @abstractmethod
    async def delete_notes(self, nids: list[int]) -> bool:
        """Permanently delete specified note IDs from Anki."""
        pass

    @abstractmethod
    async def delete_decks(self, names: list[str]) -> bool:
        """Permanently delete specified decks (and their notes) from Anki."""
        pass


class NoteStoreSession(ABC):
    """The primitives the sync decides with, over one open collection.

    Every batch method returns one result per input, an exception in place of a result
    that failed, so one bad note never fails another. Reads may be repeated freely.
    Nothing here deletes a note or a card, and nothing reads or writes scheduling.
    """

    @abstractmethod
    async def note_types(
        self, names: Collection[str]
    ) -> dict[str, NoteTypeInfo | None | Exception]:
        """Per name: the type, None when Anki has no type of that name, or the read error."""
        ...

    @abstractmethod
    async def add_field(self, model: str, field: str) -> None:
        """Append an empty field to a note type that lacks it; raise if that fails."""
        ...

    @abstractmethod
    async def deck_names(self) -> set[str]:
        """Every deck name Anki holds."""
        ...

    @abstractmethod
    async def create_decks(self, names: Collection[str]) -> dict[str, Exception | None]:
        """Create each deck that does not exist; per name, None or the error."""
        ...

    @abstractmethod
    async def read_notes(self, nids: Sequence[int]) -> dict[int, HeldNote | None | Exception]:
        """Per nid: the note with its cards and home decks, None if Anki holds no such note."""
        ...

    @abstractmethod
    async def find_by_arete_ids(
        self, arete_ids: Sequence[str]
    ) -> dict[str, list[HeldNote] | Exception]:
        """Per Arete id, every note carrying it as a tag (case-insensitive), oldest first.

        Each note comes whole, as `read_notes` gives it.
        """
        ...

    @abstractmethod
    async def scan_model(self, model: str) -> list[HeldNote]:
        """Every note of the type, for matching by content; raise if the scan fails.

        A note may come without its cards.
        """
        ...

    @abstractmethod
    async def create_notes(self, notes: Sequence[NewNote]) -> list[int | Exception]:
        """Add each note; its nid, or the error. `OutcomeUnknown`: it may have been added.

        A note whose first field duplicates another note's is added all the same: the
        sync use-case decides which duplicates to refuse, alike on every backend.
        """
        ...

    @abstractmethod
    async def apply_changes(self, changes: Sequence[NoteChange]) -> list[Exception | None]:
        """Apply each change in the order retype, fields, add tags, remove tags, home deck.

        A step that fails stops that note's later steps and is its result; other notes
        are unaffected.
        """
        ...


class NoteStorePort(ABC):
    """A collection the sync reads and writes notes in, one session at a time per caller."""

    @abstractmethod
    def session(self) -> AbstractAsyncContextManager[NoteStoreSession]:
        """Open the collection for a batch of reads and writes; closed on exit."""
        ...


class SyncBackend(NoteStorePort, PrunePort):
    """What the sync pipeline needs: the note store it syncs cards in, and prune's port."""


class QueuePort(ABC):
    """What the study-queue builder needs. Used by application/queue only."""

    @abstractmethod
    async def get_due_cards(
        self, deck_name: str | None = None, include_new: bool = False
    ) -> list[int]:
        """Fetch NIDs of due cards, optionally filtered by deck.

        If include_new is True, also includes new (unreviewed) cards.
        """
        pass

    @abstractmethod
    async def map_nids_to_arete_ids(self, nids: list[int]) -> list[str]:
        """Convert Anki Note IDs to Arete IDs."""
        pass

    @abstractmethod
    async def get_card_ids_for_arete_ids(
        self, arete_ids: list[str], *, deck_name: str | None = None
    ) -> list[int]:
        """Resolve Arete IDs (e.g. arete_123) to Anki Card IDs (CIDs).

        When `deck_name` is set, only cards in that deck (or its subdecks) are returned.
        """
        pass

    @abstractmethod
    async def create_topo_deck(
        self, deck_name: str, cids: list[int], reschedule: bool = True
    ) -> bool:
        """Create a filtered deck with topological ordering enforced."""
        pass


class AnkiAdminPort(ABC):
    """Direct Anki housekeeping the user asks for by name (decks, suspend, browse, styling)."""

    @abstractmethod
    async def get_deck_names(self) -> list[str]:
        """Return list of all deck names present in Anki."""
        pass

    @abstractmethod
    async def gui_browse(self, query: str) -> bool:
        """Open the Anki browser with the specified search query."""
        pass

    @abstractmethod
    async def suspend_cards(self, cids: list[int]) -> bool:
        """Suspend specified card IDs in Anki."""
        pass

    @abstractmethod
    async def unsuspend_cards(self, cids: list[int]) -> bool:
        """Unsuspend specified card IDs in Anki."""
        pass

    @abstractmethod
    async def get_model_styling(self, model_name: str) -> str:
        """Fetch CSS styling for a specific Anki model."""
        pass

    @abstractmethod
    async def get_model_templates(self, model_name: str) -> dict[str, dict[str, str]]:
        """Fetch front/back templates for all cards in an Anki model."""
        pass


class AnkiBridge(SyncBackend, QueuePort, AnkiAdminPort):
    """Every role at once: the type of an adapter and of the shared test fake.

    Use a role port in a use-case signature. Use this one only where something
    must own the connection itself, which means the composition root.
    """

    @abstractmethod
    async def close(self) -> None:
        """Release any held resources (e.g. HTTP clients, DB connections)."""
        pass
