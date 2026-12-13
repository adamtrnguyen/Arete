from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

from arete.domain.constants import (
    BROWSE_INITIAL_DELAY,
    BROWSE_POLL_ATTEMPTS,
    BROWSE_POLL_INTERVAL,
    DEFAULT_ANKI_CONNECT_URL,
)
from arete.domain.interfaces import AnkiBridge
from arete.domain.ownership import is_arete_id
from arete.infrastructure.adapters.anki_connect_client import AnkiConnectClient
from arete.infrastructure.anki.note_session import DirectNoteSession
from arete.infrastructure.anki.repository import AnkiRepository
from arete.infrastructure.anki.search import search_term


class AnkiDirectAdapter(AnkiBridge):
    """Direct Python adapter for Anki using the 'anki' library."""

    def __init__(
        self,
        anki_base: Path | None,
        anki_connect_url: str = DEFAULT_ANKI_CONNECT_URL,
        anki_connect_api_key: str | None = None,
    ):
        """Initialize with path to the Anki base directory."""
        self.anki_base = anki_base
        self.anki_connect_url = anki_connect_url
        self.anki_connect_api_key = anki_connect_api_key
        self.logger = logging.getLogger(__name__)
        self._sync_lock = asyncio.Lock()

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[DirectNoteSession, None]:
        """The collection, open for one batch of note reads and writes (`NoteStorePort`).

        One session at a time: this backend opens the Anki SQLite file itself.
        """
        async with self._sync_lock:
            with AnkiRepository(self.anki_base) as repo:
                yield DirectNoteSession(repo.require_col(), self.logger)

    async def get_deck_names(self) -> list[str]:
        with AnkiRepository(self.anki_base) as repo:
            # `all_names` prints a deprecation notice to stdout, which a JSON command
            # must keep clean.
            return [d.name for d in repo.require_col().decks.all_names_and_ids()]

    async def get_filtered_deck_names(self) -> set[str]:
        """Filtered (dynamic) deck names present in Anki."""
        with AnkiRepository(self.anki_base) as repo:
            col = repo.require_col()
            all_decks = col.decks.all_names_and_ids(include_filtered=True)
            regular_decks = col.decks.all_names_and_ids(include_filtered=False)
            return {d.name for d in all_decks} - {d.name for d in regular_decks}

    async def get_due_cards(
        self, deck_name: str | None = None, include_new: bool = False
    ) -> list[int]:
        """Note ids (not card ids) with a card due today, or new when `include_new`.

        `deck_name` limits the search with Anki's `deck:` filter.
        """
        with AnkiRepository(self.anki_base) as repo:
            repo.require_col()
            deck_filter = f"{search_term('deck', deck_name)} " if deck_name else ""
            query = f"{deck_filter}(is:due OR is:new)" if include_new else f"{deck_filter}(is:due)"
            return repo.find_notes(query)

    async def map_nids_to_arete_ids(self, nids: list[int]) -> list[str]:
        """The first `arete_` tag of each note in `nids`; a note without one is skipped.

        A note that cannot be read raises, as on AnkiConnect: skipping it would count it
        as a note without an Arete id.
        """
        arete_ids: list[str] = []
        with AnkiRepository(self.anki_base) as repo:
            col = repo.require_col()
            for nid in nids:
                note = col.get_note(cast(Any, nid))
                tag = next((t for t in note.tags if is_arete_id(t)), None)
                if tag:
                    arete_ids.append(tag)
        return arete_ids

    async def get_notes_in_deck(self, deck_name: str) -> set[int]:
        """Every note ID in the deck (and its subdecks)."""
        with AnkiRepository(self.anki_base) as repo:
            repo.require_col()
            return {int(nid) for nid in repo.find_notes(search_term("deck", deck_name))}

    async def get_note_tags(self, nids: list[int]) -> dict[int, list[str]]:
        """Tags per note. A note that cannot be read is left out, so prune keeps it."""
        tags: dict[int, list[str]] = {}
        with AnkiRepository(self.anki_base) as repo:
            col = repo.require_col()
            for nid in nids:
                try:
                    tags[nid] = list(col.get_note(cast(Any, nid)).tags)
                except Exception as e:
                    self.logger.warning(f"Failed to get note {nid}: {e}")
        return tags

    async def delete_notes(self, nids: list[int]) -> bool:
        if not nids:
            return True
        with AnkiRepository(self.anki_base) as repo:
            from anki.notes import NoteId

            repo.require_col().remove_notes([NoteId(n) for n in nids])
            return True

    async def delete_decks(self, names: list[str]) -> bool:
        with AnkiRepository(self.anki_base) as repo:
            col = repo.require_col()
            for name in names:
                did = col.decks.id(name, create=False)
                if did is not None:
                    col.decks.remove([did])
            return True

    async def suspend_cards(self, cids: list[int]) -> bool:
        """Suspend cards via Direct DB (queue=-1)."""
        if not cids:
            return True
        with AnkiRepository(self.anki_base) as repo:
            col = repo.require_col()
            try:
                col.sched.suspend_cards(cast(Any, cids))
                return True
            except Exception as e:
                self.logger.error(f"Failed to suspend cards: {e}")
                return False

    async def unsuspend_cards(self, cids: list[int]) -> bool:
        """Unsuspend cards via Direct DB."""
        if not cids:
            return True
        with AnkiRepository(self.anki_base) as repo:
            col = repo.require_col()
            try:
                col.sched.unsuspend_cards(cast(Any, cids))
                return True
            except Exception as e:
                self.logger.error(f"Failed to unsuspend cards: {e}")
                return False

    async def get_model_styling(self, model_name: str) -> str:
        with AnkiRepository(self.anki_base) as repo:
            model = repo.require_col().models.by_name(model_name)
            if not model:
                return ""
            return model.get("css", "")

    async def get_model_templates(self, model_name: str) -> dict[str, dict[str, str]]:
        """Return template map, e.g. ``{"Card 1": {"Front": ..., "Back": ...}}``."""
        with AnkiRepository(self.anki_base) as repo:
            model = repo.require_col().models.by_name(model_name)
            if not model:
                return {}

            result = {}
            for tmpl in model["tmpls"]:
                result[tmpl["name"]] = {"Front": tmpl.get("qfmt", ""), "Back": tmpl.get("afmt", "")}
            return result

    async def gui_browse(self, query: str) -> bool:
        """Open the Anki browser.

        Launch Anki first, wait for startup, then use AnkiConnect to apply the search query.
        """
        import os
        import sys
        import urllib.parse

        # 1. ALWAYS launch/bring Anki to front first
        try:
            if sys.platform == "darwin":
                proc = await asyncio.create_subprocess_exec(
                    "open",
                    "-a",
                    "Anki",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.wait()
            elif sys.platform == "win32":
                uri = f"anki://x-callback-url/search?query={urllib.parse.quote(query)}"
                os.startfile(uri)
            else:
                uri = f"anki://x-callback-url/search?query={urllib.parse.quote(query)}"
                proc = await asyncio.create_subprocess_exec(
                    "xdg-open",
                    uri,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.wait()
        except Exception as e:
            self.logger.warning(f"[browse] could not open the Anki browser: {e}")

        await asyncio.sleep(BROWSE_INITIAL_DELAY)

        # 2. Poll AnkiConnect via the shared transport client (includes WSL curl support)
        client = AnkiConnectClient(url=self.anki_connect_url, api_key=self.anki_connect_api_key)
        try:
            for i in range(BROWSE_POLL_ATTEMPTS):
                if await client.probe("guiBrowse", timeout=0.5, query=query):
                    if i > 0:
                        self.logger.debug(
                            f"AnkiConnect ready after {i * BROWSE_POLL_INTERVAL}s of polling"
                        )
                    return True
                await asyncio.sleep(BROWSE_POLL_INTERVAL)
        finally:
            await client.close()

        self.logger.error("Anki launched but search query could not be applied via AnkiConnect.")
        return False

    async def get_card_ids_for_arete_ids(
        self, arete_ids: list[str], *, deck_name: str | None = None
    ) -> list[int]:
        """Resolve Arete IDs to Anki CIDs using tag search, optionally scoped to `deck_name`."""
        if not arete_ids:
            return []

        deck_filter = f"{search_term('deck', deck_name)} " if deck_name else ""
        cids_ordered = []
        with AnkiRepository(self.anki_base) as repo:
            col = repo.require_col()

            # The Arete id is a tag on the note, so `tag:<id>` finds every card of that
            # note. One search per id keeps the input order.

            seen: set[int] = set()
            for aid in arete_ids:
                found = col.find_cards(f"{deck_filter}{search_term('tag', aid)}")
                # Append all cards found (if multiple cards per note, they all go in queue)
                for cid in found:
                    if cid not in seen:
                        seen.add(cid)
                        cids_ordered.append(cid)

        return cids_ordered

    async def create_topo_deck(
        self, deck_name: str, cids: list[int], reschedule: bool = True
    ) -> bool:
        """Create a filtered deck enforcing the order of CIDs provided."""
        if not cids:
            return False

        with AnkiRepository(self.anki_base) as repo:
            col = repo.require_col()

            # 1. Get/Create Dynamic Deck
            did = col.decks.id(deck_name, create=False)
            if did:
                deck = col.decks.get(did)
                if not deck or not deck.get("dyn"):
                    self.logger.error(f"Deck {deck_name} exists and is not a filtered deck.")
                    return False
                # Empty existing filtered deck before rebuilding
                col.sched.empty_filtered_deck(did)
            else:
                did = col.decks.new_filtered(deck_name)

            # 2. Configure search terms
            deck = col.decks.get(did)
            if not deck:
                return False

            unique_cids = list(dict.fromkeys(cids))
            query = "cid:" + ",".join(str(cid) for cid in unique_cids)
            deck["terms"] = [[query, len(unique_cids), 0]]
            deck["resched"] = reschedule
            col.decks.save(deck)

            # 3. Rebuild (pull cards into filtered deck)
            col.sched.rebuild_filtered_deck(did)

            # 4. Enforce topological order via strictly negative ascending due values so
            # `due <= col.sched.today` holds for collections of any age. Skip intraday
            # learning cards (`queue == 1`) and cards with `odue == 0` (no backed-up due,
            # e.g. day-0 cards) so emptying the filtered deck never alters scheduling.
            base = -max(200_000, len(cids) + 100_000)
            for i, cid in enumerate(cids):
                try:
                    card = col.get_card(cast(Any, cid))
                    if card.did == did and card.queue != 1 and card.odue != 0:
                        card.due = base + i
                        col.update_card(card)
                except Exception as e:
                    # Card may not have been pulled into the filtered deck (suspended, etc.)
                    self.logger.debug(f"[queue] could not reorder cid={cid}: {e}")

            return True

    async def close(self) -> None:
        """No long-lived resources to clean up in Direct backend."""
        pass
