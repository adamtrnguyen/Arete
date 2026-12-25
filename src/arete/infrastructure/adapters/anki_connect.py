from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Collection, Sequence
from contextlib import asynccontextmanager
from typing import Any

from arete.domain.constants import CHUNK_SIZE, DEFAULT_ANKI_CONNECT_URL
from arete.domain.interfaces import AnkiBridge, NoteStoreSession
from arete.domain.models import (
    AddonOutdated,
    HeldCard,
    HeldNote,
    NewNote,
    NoteChange,
    NoteTypeInfo,
    OutcomeUnknown,
)
from arete.domain.ownership import is_arete_id
from arete.infrastructure.adapters.anki_connect_client import AnkiConnectClient
from arete.infrastructure.anki.search import search_term

# Writes sent in one multi request. Every write resets Anki's UI on its main thread, so
# one request holds no more than a consumer batch.
_WRITES_PER_REQUEST = 50


def _outdated(action: str, error: object) -> AddonOutdated | None:
    """The error to stop the sync with, when the add-on lacks the action or a newer parameter."""
    if not isinstance(error, Exception):
        return None
    msg = str(error)
    if "unsupported action" in msg or "unexpected keyword argument" in msg:
        return AddonOutdated(
            f"The Anki add-on lacks the '{action}' action the sync needs. Update the "
            "arete_ankiconnect add-on and restart Anki."
        )
    return None


class ConnectNoteSession(NoteStoreSession):
    """`NoteStoreSession` over AnkiConnect, batched: a few requests per call, any size.

    Reads go 500 ids per request; writes go in `multi` requests of at most
    `_WRITES_PER_REQUEST`, step by step (`apply_changes`). Note types come from
    `getModelInfo`, home decks from `getHomeDecks`, and a card is filed with `setHomeDeck`,
    which leaves a queued card in its filtered deck.

    An add-on that answers "unsupported action" to one of those (or `changeNoteType`) is
    too old for the sync and stops it with `AddonOutdated`.
    """

    def __init__(self, client: AnkiConnectClient, logger: logging.Logger | None = None):
        """Send reads and writes through the shared `AnkiConnectClient`."""
        self._client = client
        self._logger = logger or logging.getLogger(__name__)
        # The deck names, read along with the note types (one request for both).
        self._deck_names: set[str] | None = None

    # -- reads ---------------------------------------------------------------

    async def note_types(
        self, names: Collection[str]
    ) -> dict[str, NoteTypeInfo | None | Exception]:
        ordered = sorted(names)
        if not ordered:
            return {}
        info, decks = await self._client.send_writes(
            [("getModelInfo", {"models": ordered}), ("deckNames", {})], results=True
        )
        if isinstance(decks, list):
            self._deck_names = set(decks)
        if outdated := _outdated("getModelInfo", info):
            raise outdated
        if isinstance(info, Exception):
            return dict.fromkeys(ordered, info)
        return {name: _model_info(name, info.get(name)) for name in ordered}

    async def deck_names(self) -> set[str]:
        if self._deck_names is None:
            self._deck_names = set(await self._client.invoke("deckNames"))
        return set(self._deck_names)

    async def _read_notes(self, nids: list[int]) -> dict[int, dict | Exception]:
        """NotesInfo for each nid, one request per chunk; a failed chunk maps to its error.

        A nid Anki does not hold maps to ``{}``, as the add-on answers.
        """
        held: dict[int, dict | Exception] = {}
        unique = list(dict.fromkeys(nids))
        for i in range(0, len(unique), CHUNK_SIZE):
            chunk = unique[i : i + CHUNK_SIZE]
            try:
                infos = await self._client.invoke("notesInfo", notes=chunk)
                if not isinstance(infos, list) or len(infos) != len(chunk):
                    raise ValueError(f"notesInfo answered {infos!r:.80} for {len(chunk)} notes")
                held.update(zip(chunk, infos, strict=True))
            except Exception as e:
                held.update((nid, e) for nid in chunk)
        return held

    async def read_notes(self, nids: Sequence[int]) -> dict[int, HeldNote | None | Exception]:
        unique = list(dict.fromkeys(int(n) for n in nids))
        infos = await self._read_notes(unique)
        cids = [c for i in infos.values() if isinstance(i, dict) for c in i.get("cards") or []]
        homes = await self._homes_of(cids)
        out: dict[int, HeldNote | None | Exception] = {}
        for nid in unique:
            info = infos[nid]
            if isinstance(info, Exception):
                out[nid] = info
            elif not info.get("noteId"):
                out[nid] = None
            else:
                out[nid] = _held(info, homes)
        return out

    @staticmethod
    def _record_home_decks(
        chunk: list[int],
        reply: list[Any],
        homes: dict[int, tuple[str | None, bool | None, int | None]],
    ) -> None:
        """Populate `homes` entries from one `getHomeDecks` chunk response."""
        for cid, home in zip(chunk, reply, strict=True):
            if not home:
                continue
            raw_ord = home.get("ord")
            ord_ = raw_ord if type(raw_ord) is int else None
            homes[cid] = (home.get("homeDeck"), bool(home.get("filteredDeck")), ord_)

    async def _homes_of(
        self, cids: list[int]
    ) -> dict[int, tuple[str | None, bool | None, int | None]]:
        """Per card: home deck, whether queued, and card ordinal; a failed chunk stays unknown."""
        homes: dict[int, tuple[str | None, bool | None, int | None]] = {}
        for i in range(0, len(cids), CHUNK_SIZE):
            chunk = [int(c) for c in cids[i : i + CHUNK_SIZE]]
            try:
                reply = await self._client.invoke("getHomeDecks", cards=chunk)
                self._record_home_decks(chunk, reply, homes)
            except Exception as e:
                if outdated := _outdated("getHomeDecks", e):
                    raise outdated from e
                self._logger.warning(f"[anki] getHomeDecks failed; decks unknown: {e}")
        return homes

    async def find_by_arete_ids(
        self, arete_ids: Sequence[str]
    ) -> dict[str, list[HeldNote] | Exception]:
        ids = list(dict.fromkeys(arete_ids))
        if not ids:
            return {}
        replies = await self._client.send_writes(
            [("findNotes", {"query": search_term("tag", i)}) for i in ids], results=True
        )
        hits = {i: r for i, r in zip(ids, replies, strict=True) if isinstance(r, list)}
        held = await self.read_notes(sorted({int(n) for found in hits.values() for n in found}))
        out: dict[str, list[HeldNote] | Exception] = {}
        for arete_id, reply in zip(ids, replies, strict=True):
            if arete_id not in hits:
                failed = reply if isinstance(reply, Exception) else None
                out[arete_id] = failed or Exception(f"findNotes answered {reply!r:.80}")
                continue
            out[arete_id] = _tagged(arete_id, sorted(int(n) for n in hits[arete_id]), held)
        return out

    async def scan_model(self, model: str) -> list[HeldNote]:
        """Every note of this type, and no note of another.

        Each hit's own type is checked against the name, ignoring case as Anki does: Anki
        keeps note type names unique ignoring case, and the direct backend finds the type
        the same way (`models.by_name`).
        """
        candidates = await self._client.invoke("findNotes", query=search_term("note", model))
        infos = await self._read_notes([int(n) for n in candidates or []])
        failed = [i for i in infos.values() if isinstance(i, Exception)]
        if failed:
            raise failed[0]
        wanted = model.casefold()
        return [
            _held(i, {})
            for i in infos.values()
            if isinstance(i, dict)
            and i.get("noteId")
            and str(i.get("modelName", "")).casefold() == wanted
        ]

    # -- writes --------------------------------------------------------------

    async def add_field(self, model: str, field: str) -> None:
        await self._client.invoke("modelFieldAdd", modelName=model, fieldName=field)

    async def create_decks(self, names: Collection[str]) -> dict[str, Exception | None]:
        ordered = sorted(names)
        if not ordered:
            return {}
        errors = await self._client.send_writes([("createDeck", {"deck": n}) for n in ordered])
        if self._deck_names is not None:
            self._deck_names.update(n for n, e in zip(ordered, errors, strict=True) if e is None)
        return dict(zip(ordered, errors, strict=True))

    async def create_notes(self, notes: Sequence[NewNote]) -> list[int | Exception]:
        out: list[int | Exception] = []
        for start in range(0, len(notes), _WRITES_PER_REQUEST):
            group = notes[start : start + _WRITES_PER_REQUEST]
            writes = [("addNote", {"note": _add_params(n)}) for n in group]
            results = await self._client.send_writes(writes, results=True)
            for result in results:
                if isinstance(result, Exception):
                    out.append(result)
                elif not result:
                    out.append(Exception("addNote returned null ID"))
                else:
                    out.append(int(result))
        return out

    async def apply_changes(self, changes: Sequence[NoteChange]) -> list[Exception | None]:
        """Each note's steps in order, the k-th step of every note in one request."""
        steps = [_steps_of(c) for c in changes]
        errors: list[Exception | None] = [None] * len(changes)
        k = 0
        while due := [i for i, s in enumerate(steps) if errors[i] is None and k < len(s)]:
            for start in range(0, len(due), _WRITES_PER_REQUEST):
                group = due[start : start + _WRITES_PER_REQUEST]
                sent = await self._client.send_writes([steps[i][k] for i in group])
                for i, error in zip(group, sent, strict=True):
                    errors[i] = await self._settle(changes[i], steps[i][k], error)
            k += 1
        return errors

    async def _settle(
        self, change: NoteChange, step: tuple[str, dict], error: Exception | None
    ) -> Exception | None:
        """A step's final error: an unknown action is named, a lost retype confirmed."""
        if error is None:
            return None
        action, _params = step
        if outdated := _outdated(action, error):
            raise outdated from error
        if action == "changeNoteType":
            return await self._confirm_retype(change, error)
        return error

    async def _confirm_retype(self, change: NoteChange, error: Exception) -> Exception | None:
        """A lost `changeNoteType` reply: done if the note has the new type, else the error.

        It is never sent again: its field map indexes the old type's fields, and on a note
        already converted it would move them again.
        """
        if not isinstance(error, OutcomeUnknown) or change.retype is None:
            return error
        new_model = change.retype[0]
        try:
            [held] = await self._client.invoke("notesInfo", notes=[change.nid])
        except Exception as e:
            return OutcomeUnknown(f"{error}. Re-reading note {change.nid} failed: {e}")
        if str(held.get("modelName", "")).casefold() != new_model.casefold():
            return OutcomeUnknown(
                f"{error}. Note {change.nid} is still {held.get('modelName')!r}, so it was not "
                "sent again; the next sync converts it."
            )
        self._logger.warning(
            f"[retype] {error}; note {change.nid} has type {new_model}, counted as done"
        )
        return None


def _no_such_model(error: Exception) -> bool:
    """Whether the add-on refused because the collection holds no type of that name."""
    return "model was not found" in str(error)


def _model_info(name: str, info: Any) -> NoteTypeInfo | None:
    """A note type from `getModelInfo`: kind 1 is cloze; uses Anki's canonical name when sent."""
    if not isinstance(info, dict):
        return None
    fields = tuple(str(f) for f in info.get("fields") or [])
    canonical = str(info.get("name") or name)
    return NoteTypeInfo(canonical, fields, info.get("type") == 1, int(info.get("templates") or 0))


def _held(info: dict, homes: dict[int, tuple[str | None, bool | None, int | None]]) -> HeldNote:
    """A notesInfo entry as a held note; card order is Anki's `ord` order."""
    raw = info.get("fields") or {}
    names = sorted(raw, key=lambda n: (raw[n] or {}).get("order", 0))
    cards = tuple(
        HeldCard(int(c), ord_ if ord_ is not None else i, home_deck, in_filtered)
        for i, c in enumerate(info.get("cards") or [])
        for home_deck, in_filtered, ord_ in (homes.get(int(c), (None, None, None)),)
    )
    return HeldNote(
        int(info["noteId"]),
        str(info.get("modelName", "")),
        {n: str((raw[n] or {}).get("value", "")) for n in names},
        tuple(info.get("tags") or []),
        cards,
    )


def _tagged(
    arete_id: str, nids: list[int], held: dict[int, HeldNote | None | Exception]
) -> list[HeldNote] | Exception:
    """The notes among `nids` that carry the id as a whole tag, ignoring case."""
    key = arete_id.casefold()
    out: list[HeldNote] = []
    for nid in nids:
        note = held.get(nid)
        if isinstance(note, Exception):
            return note
        if note is not None and key in {t.casefold() for t in note.tags}:
            out.append(note)
    return out


def _add_params(new: NewNote) -> dict:
    """An addNote note. Anki's duplicate check is off: NoteSync refuses duplicates before."""
    return {
        "deckName": new.deck,
        "modelName": new.model,
        "fields": dict(new.fields),
        "tags": list(new.tags),
        "options": {"allowDuplicate": True},
    }


def _steps_of(change: NoteChange) -> list[tuple[str, dict]]:
    """The note's writes in the port's order: retype, fields, add tags, remove tags, deck."""
    nid = change.nid
    steps: list[tuple[str, dict]] = []
    if change.retype:
        model, mapping = change.retype
        steps.append(
            ("changeNoteType", {"notes": [nid], "modelName": model, "newFields": list(mapping)})
        )
    if change.fields:
        steps.append(("updateNoteFields", {"note": {"id": nid, "fields": dict(change.fields)}}))
    if change.add_tags:
        steps.append(("addTags", {"notes": [nid], "tags": " ".join(change.add_tags)}))
    if change.remove_tags:
        steps.append(("removeTags", {"notes": [nid], "tags": " ".join(change.remove_tags)}))
    if change.home_deck:
        cids, deck = change.home_deck
        params: dict[str, Any] = {"cards": list(cids), "deck": deck}
        if change.retype or change.fields:
            params["notes"] = [nid]
        steps.append(("setHomeDeck", params))
    return steps


class AnkiConnectAdapter(AnkiBridge):
    """Adapter for communicating with Anki via the AnkiConnect add-on (HTTP API)."""

    def __init__(
        self,
        url: str = DEFAULT_ANKI_CONNECT_URL,
        *,
        client: AnkiConnectClient | None = None,
    ):
        """Initialize with an AnkiConnect URL or shared `AnkiConnectClient`."""
        self.logger = logging.getLogger(__name__)
        self.client = client or AnkiConnectClient(url=url)

    @property
    def url(self) -> str:
        return self.client.url

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[ConnectNoteSession, None]:
        """Note reads and writes over AnkiConnect (`NoteStorePort`); nothing to open."""
        yield ConnectNoteSession(self.client, self.logger)

    async def _send_writes(self, writes: list[tuple[str, dict]], results: bool = False) -> list:
        """Delegate batched writes to the shared AnkiConnect client."""
        return await self.client.send_writes(writes, results=results)

    async def _notes_info_chunked(self, nids: list[int]) -> list[dict]:
        """Fetch notesInfo in CHUNK_SIZE batches; a failed chunk is logged and skipped."""
        infos: list[dict] = []
        for i in range(0, len(nids), CHUNK_SIZE):
            try:
                infos.extend(await self._invoke("notesInfo", notes=nids[i : i + CHUNK_SIZE]))
            except Exception as e:
                self.logger.warning(f"[anki] notesInfo chunk failed: {e}")
        return infos

    async def _invoke(self, action: str, **params) -> Any:
        return await self.client.invoke(action, **params)

    async def get_deck_names(self) -> list[str]:
        return await self._invoke("deckNames")

    async def get_filtered_deck_names(self) -> set[str]:
        """Filtered (dynamic) deck names present in Anki."""
        decks = [d for d in await self.get_deck_names() if d.casefold() != "default"]
        if not decks:
            return set()
        replies = await self._send_writes(
            [("getDeckConfig", {"deck": d}) for d in decks], results=True
        )
        filtered: set[str] = set()
        for deck_name, cfg in zip(decks, replies, strict=True):
            if isinstance(cfg, Exception):
                raise RuntimeError(f"AnkiConnect error reading deck {deck_name!r}: {cfg}") from cfg
            if isinstance(cfg, dict) and bool(cfg.get("dyn")):
                filtered.add(deck_name)
        return filtered

    async def get_due_cards(
        self, deck_name: str | None = None, include_new: bool = False
    ) -> list[int]:
        """Fetch NIDs of due cards, optionally including new cards."""
        deck_filter = f"{search_term('deck', deck_name)} " if deck_name else ""
        query = f"{deck_filter}(is:due)" if not include_new else f"{deck_filter}(is:due OR is:new)"

        # No fallback: an empty list here would build an empty queue and report
        # "nothing due" during an AnkiConnect outage. Let the caller fail loudly.
        return await self._invoke("findNotes", query=query)

    async def map_nids_to_arete_ids(self, nids: list[int]) -> list[str]:
        """The first valid Arete ID tag of each note; a note without one is skipped.

        A failed read raises: an empty answer would build an empty queue and report
        nothing due.
        """
        arete_ids = []
        for i in range(0, len(nids), CHUNK_SIZE):
            for note in await self._invoke("notesInfo", notes=nids[i : i + CHUNK_SIZE]):
                tag = next((t for t in note.get("tags", []) if is_arete_id(t)), None)
                if tag:
                    arete_ids.append(tag)
        return arete_ids

    async def get_notes_in_deck(self, deck_name: str) -> set[int]:
        """Every note ID in the deck (and its subdecks)."""
        nids = await self._invoke("findNotes", query=search_term("deck", deck_name))
        return {int(nid) for nid in nids or []}

    async def get_note_tags(self, nids: list[int]) -> dict[int, list[str]]:
        """Tags per note. A note whose chunk failed is left out, so prune keeps it."""
        return {
            int(info["noteId"]): list(info.get("tags") or [])
            for info in await self._notes_info_chunked(nids)
            if info and "noteId" in info
        }

    async def delete_notes(self, nids: list[int]) -> bool:
        self.logger.info(f"Deleting notes: {nids}")
        await self._invoke("deleteNotes", notes=nids)
        return True

    async def delete_decks(self, names: list[str]) -> bool:
        await self._invoke("deleteDecks", decks=names, cardsToo=True)
        return True

    async def suspend_cards(self, cids: list[int]) -> bool:
        if not cids:
            return True  # Nothing to do
        await self._invoke("suspend", cards=cids)
        return True

    async def unsuspend_cards(self, cids: list[int]) -> bool:
        if not cids:
            return True
        await self._invoke("unsuspend", cards=cids)
        return True

    async def get_model_styling(self, model_name: str) -> str:
        """The note type's CSS; "" for a type Anki does not hold, as the direct backend."""
        try:
            res = await self._invoke("modelStyling", modelName=model_name)
        except Exception as e:
            if _no_such_model(e):
                return ""
            raise
        if isinstance(res, dict):
            return res.get("css", "")
        return str(res)

    async def get_model_templates(self, model_name: str) -> dict[str, dict[str, str]]:
        """`{"Card 1": {"Front", "Back"}}`; {} for a type Anki does not hold."""
        try:
            return await self._invoke("modelTemplates", modelName=model_name)
        except Exception as e:
            if _no_such_model(e):
                return {}
            raise

    async def gui_browse(self, query: str) -> bool:
        """Open the Anki browser via AnkiConnect's guiBrowse action."""
        try:
            await self._invoke("guiBrowse", query=query)
            return True
        except Exception as e:
            self.logger.error(f"Failed to open Anki browser: {e}")
            return False

    @staticmethod
    def _append_chunk_cids(
        chunk: list[str], replies: list[Any], seen: set[int], cids_ordered: list[int]
    ) -> None:
        """Validate `findCards` replies for `chunk` and append unique CIDs in order."""
        for aid, reply in zip(chunk, replies, strict=True):
            if isinstance(reply, Exception):
                raise RuntimeError(f"looking up the cards of {aid} failed: {reply}") from reply
            if not isinstance(reply, list):
                raise RuntimeError(f"looking up the cards of {aid} failed: {reply}")
            for cid in reply:
                if cid not in seen:
                    seen.add(cid)
                    cids_ordered.append(cid)

    async def get_card_ids_for_arete_ids(
        self, arete_ids: list[str], *, deck_name: str | None = None
    ) -> list[int]:
        """Resolve Arete IDs to CIDs, preserving topological input order.

        When `deck_name` is set, only cards in that deck (or its subdecks) are included.
        A failed lookup raises: dropping its cards would build a shorter queue, or none,
        with "Have you synced?" as the reason.
        """
        deck_filter = f"{search_term('deck', deck_name)} " if deck_name else ""
        cids_ordered: list[int] = []
        seen: set[int] = set()
        for start in range(0, len(arete_ids), _WRITES_PER_REQUEST):
            chunk = arete_ids[start : start + _WRITES_PER_REQUEST]
            replies = await self._send_writes(
                [
                    ("findCards", {"query": f"{deck_filter}{search_term('tag', aid)}"})
                    for aid in chunk
                ],
                results=True,
            )
            self._append_chunk_cids(chunk, replies, seen, cids_ordered)
        return cids_ordered

    async def create_topo_deck(
        self, deck_name: str, cids: list[int], reschedule: bool = True
    ) -> bool:
        """Create a filtered deck via the Arete AnkiConnect plugin."""
        if not cids:
            return False
        try:
            await self._invoke(
                "createFilteredDeck",
                name=deck_name,
                cids=cids,
                reschedule=reschedule,
            )
            return True
        except Exception as e:
            if outdated := _outdated("createFilteredDeck", e):
                raise outdated from e
            self.logger.error(f"create_topo_deck failed: {e}")
            return False

    async def close(self) -> None:
        await self.client.close()
