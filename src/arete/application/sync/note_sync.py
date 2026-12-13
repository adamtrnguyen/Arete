"""Bring Anki's notes to what the vault says: the one copy of the sync decision logic.

`NoteSync` decides, for each vault card, which Anki note it is and what that note needs,
and leaves the doing to a `NoteStorePort`. Both backends implement the port, so whether
Anki is open changes how a note is reached, never what is decided.

Per batch, inside one store session:

1. **By nid.** The note at the card's `anki.nid` is the card's note when it carries the
   card's Arete id. A note carrying another card's id is that card's: the vault's nid is a
   copy and the card is resolved as if it had none. A note carrying an Arete id no vault
   card declares is refused, since creating beside it would orphan a note that may hold
   reviews. A note with no Arete id is taken only when its first field matches. A failed
   read fails the card; it is never taken for a missing note.
2. **By Arete id**, for a card with no nid or a nid Anki does not hold.
3. **By content**, the first field, for a card still unresolved. A note carrying another
   card's Arete id, or claimed by another card, is never taken.
4. **Create** the rest, except a card whose first field (compared through
   `first_field_key`) a note of its type already holds in its deck: that card is refused
   and named, with the note that holds the field. Within a batch the earlier card in the
   vault is created; across batches run at once, exactly one of the two is created and
   the other refused. From the next run on, the created card resolves by its own id and
   the other is refused every time. A create whose reply was lost is looked up by its
   Arete id and never sent again in the same run.
5. **Compare and write.** Fields, tags, home deck and note type are set to the vault's
   where they differ. Tags compare case-insensitively and as Anki stores them
   (`anki_tags`: a vault tag `A B` is the tags `A` and `B`), and the tags Anki owns
   (`ANKI_OWNED_TAGS`: `leech`, `marked`) are never removed. A type change that would
   drop cards is refused.

One note belongs to at most one card per run.
"""

from __future__ import annotations

import asyncio
import logging
import unicodedata
from collections.abc import Collection, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path

from arete.domain.identity import ANKI_OWNED_TAGS, anki_tags, first_field_key
from arete.domain.interfaces import NoteStorePort, NoteStoreSession
from arete.domain.models import (
    AddonOutdated,
    HeldNote,
    NewNote,
    NoteChange,
    NoteTypeInfo,
    OutcomeUnknown,
    UpdateItem,
    WorkItem,
)
from arete.domain.note_types import map_note_type_fields
from arete.domain.ownership import is_arete_id
from arete.domain.reconciliation import (
    allow_field_write,
    allow_front_assignment,
    choose_tagged,
)

SOURCE_FIELD = "_obsidian_source"


@dataclass(frozen=True)
class VaultClaims:
    """What the scanned vault declares, for telling a copied id from a foreign one.

    `nid_owners` maps each declared nid to the casefolded Arete ids of the cards
    declaring it (None for a card without one). `arete_ids` holds every declared Arete
    id, casefolded. A run over part of the vault declares less: an id it does not see
    counts as declared by no card, so the card is refused rather than guessed at.
    """

    nid_owners: dict[int, frozenset[str | None]] = field(default_factory=dict)
    arete_ids: frozenset[str] = frozenset()
    # (model casefolded, deck casefolded, first-field key) -> ((card label, nid, path, index), ...)
    # Pre-reserved from existing nid-holding vault cards so an earlier batch creating a new
    # card cannot collide with a later/concurrent batch updating an existing card's front.
    nid_fronts: dict[tuple[str, str, str], tuple[tuple[str, int, Path, int], ...]] = field(
        default_factory=dict
    )


@dataclass
class _Card:
    """One work item on its way through a batch."""

    work: WorkItem
    own: str | None  # the card's Arete id, casefolded
    nid: int | None = None  # the note it resolved to
    held: HeldNote | None = None  # that note as read, with its cards
    how: str = "update"  # update | adopt | create
    error: str | None = None
    changed: bool = False  # Anki was written for this card (a dry run: would be)
    # refused as a duplicate: what holds the first field, the deck, the note type
    duplicate: tuple[_Card | int | str | Exception, str, str] | None = None

    @property
    def loc(self) -> tuple[Path, int]:
        """Unique card location in the vault (full path + 1-based card index)."""
        return (self.work.source_file, self.work.source_index)

    @property
    def label(self) -> str:
        return f"{self.work.source_file.name} #{self.work.source_index}"

    @property
    def lookup_id(self) -> str | None:
        """The card's Arete id when it has the documented form; only that is looked up."""
        arete_id = self.work.note.arete_id
        return arete_id if arete_id and is_arete_id(arete_id) else None

    @property
    def open(self) -> bool:
        return self.error is None and self.nid is None

    def fail(self, error: object) -> None:
        if self.error is None:
            self.error = str(error)


class _LazySession(NoteStoreSession):
    """A store session opened on first use: a batch that needs none opens none."""

    def __init__(self, store: NoteStorePort, stack: AsyncExitStack):
        """Open `store.session()` on `stack` when a primitive is first called."""
        self._store = store
        self._stack = stack
        self._session: NoteStoreSession | None = None
        self._opening = asyncio.Lock()

    async def _open(self) -> NoteStoreSession:
        async with self._opening:
            if self._session is None:
                self._session = await self._stack.enter_async_context(self._store.session())
            return self._session

    async def note_types(
        self, names: Collection[str]
    ) -> dict[str, NoteTypeInfo | None | Exception]:
        return await (await self._open()).note_types(names)

    async def add_field(self, model: str, field: str) -> None:
        await (await self._open()).add_field(model, field)

    async def deck_names(self) -> set[str]:
        return await (await self._open()).deck_names()

    async def create_decks(self, names: Collection[str]) -> dict[str, Exception | None]:
        return await (await self._open()).create_decks(names)

    async def read_notes(self, nids: Sequence[int]) -> dict[int, HeldNote | None | Exception]:
        return await (await self._open()).read_notes(nids)

    async def find_by_arete_ids(
        self, arete_ids: Sequence[str]
    ) -> dict[str, list[HeldNote] | Exception]:
        return await (await self._open()).find_by_arete_ids(arete_ids)

    async def scan_model(self, model: str) -> list[HeldNote]:
        return await (await self._open()).scan_model(model)

    async def create_notes(self, notes: Sequence[NewNote]) -> list[int | Exception]:
        return await (await self._open()).create_notes(notes)

    async def apply_changes(self, changes: Sequence[NoteChange]) -> list[Exception | None]:
        return await (await self._open()).apply_changes(changes)


def _key_of(arete_id: str | None) -> str | None:
    return arete_id.strip().casefold() if arete_id and arete_id.strip() else None


def _type_fields(info: NoteTypeInfo, fields: dict[str, str]) -> dict[str, str]:
    """The vault's fields under the type's names, in the type's order; others dropped.

    A vault field matches a type field by exact name, else ignoring case. Values are in
    NFC, the form Anki stores a note's text in: a decomposed character (macOS file names
    hold them, and a file name is part of `_obsidian_source`) would differ from what Anki
    holds on every sync.
    """
    by_fold = {name.casefold(): name for name in info.fields}
    out: dict[str, str] = {}
    for name, value in fields.items():
        value = unicodedata.normalize("NFC", value)
        if name in info.fields:
            out[name] = value
        elif (target := by_fold.get(name.casefold())) and target not in fields:
            out[target] = value
    return {name: out[name] for name in info.fields if name in out}


def _classify_user_fields(
    info: NoteTypeInfo, fields: dict[str, str]
) -> tuple[list[str], list[str]]:
    """Partition user-supplied field names into recognized model fields and unknown ones."""
    by_fold = {name.casefold(): name for name in info.fields}
    matched: list[str] = []
    unknown: list[str] = []
    for name in fields:
        if name == SOURCE_FIELD:
            continue
        if name in info.fields or name.casefold() in by_fold:
            matched.append(name)
        else:
            unknown.append(name)
    return matched, unknown


def _first_key(info: NoteTypeInfo, fields: dict[str, str]) -> str:
    """The content key of the vault card's first field under the type."""
    mapped = _type_fields(info, fields)
    return first_field_key(mapped.get(info.fields[0], "")) if info.fields else ""


def _held_first_key(held: HeldNote) -> str:
    return first_field_key(next(iter(held.fields.values()), ""))


def _arete_ids_of(held: HeldNote) -> set[str]:
    """The note's tags that are Arete ids, casefolded."""
    return {t.casefold() for t in held.tags if is_arete_id(t)}


class NoteSync:
    """The sync use-case: reconciles vault cards against a `NoteStorePort`."""

    def __init__(
        self,
        store: NoteStorePort,
        claims: VaultClaims | None = None,
        logger: logging.Logger | None = None,
        dry_run: bool = False,
    ):
        """One instance per run: its caches and claims hold for the run.

        With `dry_run` it reads and decides exactly as a sync does, writes nothing, and
        logs what a sync would do, one line per card, deck and field.
        """
        self._store = store
        self._claims = claims or VaultClaims()
        self._log = logger or logging.getLogger(__name__)
        self._dry = dry_run
        self._types: dict[str, NoteTypeInfo | None | Exception] = {}
        self._types_lock = asyncio.Lock()
        self._source_tried: set[str] = set()
        self._decks: set[str] | None = None
        self._decks_lock = asyncio.Lock()
        self._index: dict[str, dict[str, list[tuple[int, frozenset[str]]]]] = {}
        self._index_lock = asyncio.Lock()
        self._claimed: dict[int, tuple[tuple[Path, int], str]] = {}  # nid -> (loc, label)
        # nid -> the note as `prefetch` read it (None: not in Anki); each entry used once.
        self._snapshot: dict[int, HeldNote | None] = {}
        # (type, deck casefolded, first-field key) -> the card of this run that holds it
        self._fronts: dict[tuple[str, str, str], _Card] = {}
        # (type, deck casefolded, first-field key) -> nids holding that slot at prefetch time
        self._initial_slots: dict[tuple[str, str, str], set[int]] = {}

    # -- entry ---------------------------------------------------------------

    async def sync_notes(self, work_items: list[WorkItem]) -> list[UpdateItem]:
        """Each card's decision and result.

        A session opens only if the batch needs one: a batch the prefetched snapshot
        answers, with nothing to write, touches nothing.
        """
        cards = [_Card(w, _key_of(w.note.arete_id)) for w in work_items]
        try:
            async with AsyncExitStack() as stack:
                await self._run(_LazySession(self._store, stack), cards)
        except AddonOutdated:
            raise
        except Exception as e:  # the session itself failed: no card got a decision
            self._log.error(f"[sync] the Anki collection could not be used: {e}")
            for card in cards:
                card.fail(f"Anki collection unavailable: {e}")
        return [self._result(card) for card in cards]

    async def prefetch(self, nids: Collection[int], models: Collection[str]) -> None:
        """Read, in one session, every note the vault names and the note types it uses.

        Batches then compare against this snapshot instead of reading per batch. A note
        whose read failed is read again by its own batch. An edit made in Anki after the
        prefetch can survive this run; the next run overwrites it. An `AddonOutdated`
        propagates: no batch can sync against that add-on.
        """
        try:
            async with self._store.session() as s:
                await self._load_types(s, models)
                async with self._decks_lock:
                    if self._decks is None:
                        self._decks = {d.casefold() for d in await s.deck_names()}
                held = await s.read_notes(sorted(set(nids)))
        except AddonOutdated:
            raise
        except Exception as e:
            self._log.warning(f"[sync] prefetch failed; each batch reads its own notes: {e}")
            return
        for nid, note in held.items():
            if isinstance(note, Exception):
                continue
            self._snapshot[nid] = note
            if isinstance(note, HeldNote) and note.cards:
                key = _held_first_key(note)
                if key:
                    model_key = note.model.casefold()
                    for c in note.cards:
                        if c.home_deck:
                            self._initial_slots.setdefault(
                                (model_key, c.home_deck.casefold(), key), set()
                            ).add(nid)

    async def rewrite_fields(
        self, items: Sequence[tuple[int, str, dict[str, str]]]
    ) -> dict[int, Exception | None]:
        """Set fields of notes this run synced, in one session: (nid, note type, fields).

        For a field whose vault value changed after the card was synced, such as the
        line in `_obsidian_source` after the write-back moved the card. A field the
        note type lacks is left out. Nothing is written in a dry run.
        """
        changes = []
        for nid, model, fields in items:
            info = self._types.get(model.casefold())
            wanted = _type_fields(info, fields) if isinstance(info, NoteTypeInfo) else {}
            if wanted:
                changes.append(NoteChange(nid, fields=wanted))
        if self._dry or not changes:
            return {}
        try:
            async with self._store.session() as s:
                errors = await s.apply_changes(changes)
        except AddonOutdated:
            raise
        except Exception as e:
            errors = [e] * len(changes)
        return {c.nid: error for c, error in zip(changes, errors, strict=True)}

    async def _run(self, s: NoteStoreSession, cards: list[_Card]) -> None:
        await self._load_types(s, {c.work.note.model for c in cards})
        await self._ensure_source_fields(s, cards)
        await self._resolve_by_nid(s, cards)
        await self._resolve_by_id(s, [c for c in cards if c.open])
        await self._resolve_by_content(s, [c for c in cards if c.open])
        await self._read_adopted(
            s,
            [
                c
                for c in cards
                if c.how == "adopt" and c.error is None and not (c.held and c.held.cards)
            ],
        )
        self._validate_fields(cards)
        self._check_resolved_fronts(cards)
        await self._create(s, [c for c in cards if c.open])
        for card in cards:
            if card.duplicate is not None:  # named once the earlier card has its note
                card.error = self._duplicate_error(card)
                if self._dry:
                    self._plan(f"would refuse {card.label}: {card.error}")
        await self._read_adopted(
            s,
            [
                c
                for c in cards
                if c.how == "adopt" and c.error is None and not (c.held and c.held.cards)
            ],
        )
        await self._load_types(s, {c.held.model for c in cards if c.held})
        await self._write(s, cards)

    def _plan(self, line: str) -> None:
        """Log what a sync would do (a dry run only)."""
        self._log.info(f"[dry-run] {line}")

    # -- note types and decks, cached for the run ----------------------------

    async def _load_types(self, s: NoteStoreSession, names: Collection[str]) -> None:
        async with self._types_lock:
            # A type whose read failed is read again by the next batch that needs it.
            # Deduplicate case-insensitively: Anki treats note type names ignoring case.
            wanted: dict[str, str] = {}
            for name in sorted(names):
                key = name.casefold()
                if key not in self._types or isinstance(self._types[key], Exception):
                    wanted.setdefault(key, name)
            todo = list(wanted.values())
            if not todo:
                return
            try:
                loaded = await s.note_types(todo)
            except AddonOutdated:
                raise
            except Exception as e:
                self._log.error(f"[sync] reading note types {todo} failed: {e}")
                return  # not cached: the cards fail now, a later batch reads again
            for req_name, info in loaded.items():
                self._types[req_name.casefold()] = info

    def _type(self, name: str) -> NoteTypeInfo | str:
        """The type, or why the card cannot be synced."""
        key = name.casefold()
        info = self._types.get(key)
        if isinstance(info, NoteTypeInfo):
            return info
        if info is None and key in self._types:
            return f"note type '{name}' not found in Anki"
        return f"note type '{name}' could not be read: {info}"

    async def _ensure_source_fields(self, s: NoteStoreSession, cards: list[_Card]) -> None:
        """Give each type a card sends `_obsidian_source` to that field, once per run."""
        needed = {c.work.note.model.casefold() for c in cards if SOURCE_FIELD in c.work.note.fields}
        async with self._types_lock:
            for key in sorted(needed - self._source_tried):
                info = self._types.get(key)
                if not isinstance(info, NoteTypeInfo) or SOURCE_FIELD in info.fields:
                    continue
                self._source_tried.add(key)
                if self._dry:
                    self._plan(f"would add field {SOURCE_FIELD} to note type '{info.name}'")
                else:
                    try:
                        await s.add_field(info.name, SOURCE_FIELD)
                    except Exception as e:
                        self._log.warning(f"Could not add {SOURCE_FIELD} to '{info.name}': {e}")
                        continue
                    self._log.info(f"Added '{SOURCE_FIELD}' field to model '{info.name}'")
                self._types[key] = NoteTypeInfo(
                    info.name, (*info.fields, SOURCE_FIELD), info.is_cloze, info.n_templates
                )

    async def _ensure_decks(self, s: NoteStoreSession, names: Collection[str]) -> dict[str, str]:
        """Create the decks Anki lacks; per deck that could not be created, why."""
        async with self._decks_lock:
            try:
                if self._decks is None:
                    self._decks = {d.casefold() for d in await s.deck_names()}
                known = self._decks
                todo = sorted({n for n in names if n.casefold() not in known})
                if self._dry:
                    for name in todo:
                        self._plan(f"would create deck '{name}'")
                    created: dict[str, Exception | None] = dict.fromkeys(todo)
                else:
                    created = await s.create_decks(todo) if todo else {}
            except Exception as e:
                return {n: f"deck '{n}' could not be checked or created: {e}" for n in names}
            failed: dict[str, str] = {}
            for name, error in created.items():
                if error is None:
                    known.add(name.casefold())
                else:
                    failed[name] = f"deck '{name}' could not be created: {error}"
            return failed

    # -- identity ------------------------------------------------------------

    def _claim(self, card: _Card, nid: int, how: str) -> bool:
        """Resolve the card to the note, unless another card resolved to it this run."""
        holder = self._claimed.get(nid)
        if holder is not None and holder[0] != card.loc:
            card.fail(f"note {nid} is already synced by {holder[1]} this run")
            return False
        self._claimed[nid] = (card.loc, card.label)
        card.nid, card.how = nid, how
        return True

    def _declared_by_another(self, card: _Card, nid: int) -> bool:
        """True when a vault card other than this one declares the nid."""
        owners = self._claims.nid_owners.get(nid)
        if not owners:
            return False
        if card.own is not None:
            return bool(owners - {card.own})
        return (card.work.note.nid or "").strip() != str(nid)

    def _free(self, card: _Card, nid: int) -> bool:
        holder = self._claimed.get(nid)
        taken = holder is not None and holder[0] != card.loc
        return not taken and not self._declared_by_another(card, nid)

    async def _resolve_by_nid(self, s: NoteStoreSession, cards: list[_Card]) -> None:
        wanted: dict[int, _Card] = {}
        ordered: list[tuple[_Card, int]] = []
        for card in cards:
            raw = (card.work.note.nid or "").strip()
            if not raw:
                continue
            try:
                nid = int(raw)
            except ValueError:
                card.fail(f"anki.nid {raw!r} is not a note id")
                continue
            ordered.append((card, nid))
            wanted.setdefault(nid, card)
        if not ordered:
            return
        held: dict[int, HeldNote | None | Exception] = {
            n: self._snapshot.pop(n) for n in list(wanted) if n in self._snapshot
        }
        unread = [n for n in wanted if n not in held]
        if unread:
            try:
                held.update(await s.read_notes(unread))
            except AddonOutdated:
                raise
            except Exception as e:
                held.update(dict.fromkeys(unread, e))
        for card, nid in ordered:
            self._check_identity(card, nid, held.get(nid))

    def _check_identity(self, card: _Card, nid: int, held: HeldNote | None | Exception) -> None:
        """Decide whether the note at the card's nid is the card's note (module docstring)."""
        if isinstance(held, Exception):
            card.fail(f"reading note {nid} failed: {held}")
            return
        if held is None:
            self._log.warning(
                f"[dangling-nid] {card.label}: nid={nid} not in Anki; reconciling by ID tag "
                "/ content"
            )
            return
        tags = {t.casefold() for t in held.tags}
        if card.own and card.own in tags:
            if self._claim(card, nid, "update"):
                card.held = held
            return
        foreign = sorted(t for t in held.tags if is_arete_id(t) and t.casefold() != card.own)
        if {t.casefold() for t in foreign} & self._claims.arete_ids:
            self._log.warning(
                f"[copied-nid] {card.label}: nid={nid} is the note of another vault card "
                f"({', '.join(foreign)}); reconciling by ID tag / content"
            )
            return
        if foreign:
            card.fail(
                f"anki.nid {nid} points at a note carrying Arete id {foreign[0]}, "
                "which no card in the vault declares. Not syncing: if this card's id was "
                "edited, restore it"
            )
            return
        self._adopt_untagged(card, nid, held)

    def _adopt_untagged(self, card: _Card, nid: int, held: HeldNote) -> None:
        """A note with no Arete id is the card's only if its first field matches."""
        info = self._type(card.work.note.model)
        key = _first_key(info, card.work.note.fields) if isinstance(info, NoteTypeInfo) else ""
        if key and key == _held_first_key(held):
            if self._claim(card, nid, "update"):
                card.held = held
            return
        card.fail(
            f"anki.nid {nid} points at a note Arete does not own: it carries no Arete id "
            "and its first field differs. Not syncing"
        )

    async def _resolve_by_id(self, s: NoteStoreSession, cards: list[_Card]) -> None:
        by_id: dict[str, list[_Card]] = {}
        for card in cards:
            if card.lookup_id:
                by_id.setdefault(card.lookup_id, []).append(card)
        if not by_id:
            return
        try:
            found = await s.find_by_arete_ids(list(by_id))
        except AddonOutdated:
            raise
        except Exception as e:
            found = dict.fromkeys(by_id, e)
        for arete_id, group in by_id.items():
            result = found.get(arete_id, [])
            for card in group:
                if isinstance(result, Exception):
                    card.fail(f"looking up Arete id {arete_id} failed: {result}")
                else:
                    self._adopt_by_id(card, result)

    def _adopt_by_id(self, card: _Card, candidates: list[HeldNote]) -> None:
        info = self._type(card.work.note.model)
        key = _first_key(info, card.work.note.fields) if isinstance(info, NoteTypeInfo) else ""
        best, best_matches = 0, False
        available: dict[int, HeldNote] = {}
        for held in candidates:
            if held.nid <= 0:
                card.fail("Invalid note id in exact tag lookup")
                return
            free = self._free(card, held.nid)
            matches = bool(key and _held_first_key(held) == key)
            if free:
                available[held.nid] = held
            best = choose_tagged(best, best_matches, held.nid, free, matches)
            if best == held.nid:
                best_matches = matches
        if best == 0:
            return
        if best < 0:
            card.fail(f"Arete id {card.lookup_id} matches only notes claimed by another card")
            return
        chosen = available[best]
        if len(available) > 1:
            self._log.warning(
                f"[heal] tag {card.lookup_id} is on {len(available)} notes; using nid={best}"
            )
        if self._claim(card, chosen.nid, "adopt"):
            card.held = chosen
            self._log.info(f" -> Healed by arete ID {card.lookup_id}: nid={chosen.nid}")

    async def _resolve_by_content(self, s: NoteStoreSession, cards: list[_Card]) -> None:
        for card in cards:
            info = self._type(card.work.note.model)
            if not isinstance(info, NoteTypeInfo):
                continue  # fails at create, with the reason
            key = _first_key(info, card.work.note.fields)
            if not key:
                continue
            index = await self._content_index(s, info.name)
            if isinstance(index, Exception):
                card.fail(f"matching by content failed, scanning '{info.name}': {index}")
                continue
            for nid, ids in index.get(key, []):
                if ids <= {card.own} and self._free(card, nid):
                    if self._claim(card, nid, "adopt"):
                        self._log.info(f" -> Healed! matched existing note: {nid}")
                    break

    async def _content_index(
        self, s: NoteStoreSession, model: str
    ) -> dict[str, list[tuple[int, frozenset[str]]]] | Exception:
        """First-field key -> (nid, Arete ids), oldest first; read once per type per run.

        A failed scan is not kept, so a later batch scans again.
        """
        model_key = model.casefold()
        async with self._index_lock:
            if model_key not in self._index:
                try:
                    scanned = await s.scan_model(model)
                except Exception as e:
                    return e
                index: dict[str, list[tuple[int, frozenset[str]]]] = {}
                # A note of another type is never adopted as this type's, whatever the
                # store's search returned.
                of_type = [h for h in scanned if h.model.casefold() == model_key]
                for held in sorted(of_type, key=lambda h: h.nid):
                    if key := _held_first_key(held):
                        index.setdefault(key, []).append((held.nid, frozenset(_arete_ids_of(held))))
                self._index[model_key] = index
            return self._index[model_key]

    # -- create --------------------------------------------------------------

    async def _create(self, s: NoteStoreSession, cards: list[_Card]) -> None:
        todo = await self._creatable(s, cards)
        if not todo:
            return
        if self._dry:
            for card, new in todo:
                card.how, card.changed = "create", True
                self._plan(f"would create {card.label} in deck '{new.deck}' ({new.model})")
            return
        try:
            results: list[int | Exception] = await s.create_notes([n for _, n in todo])
        except Exception as e:
            results = [e] * len(todo)
        lost = []
        for (card, _), result in zip(todo, results, strict=True):
            if isinstance(result, OutcomeUnknown):
                lost.append((card, result))
            elif isinstance(result, Exception):
                card.fail(f"Add failed: {result}")
            elif self._claim(card, int(result), "create"):
                card.changed = True
                self._log.debug(f"[create] {card.label} -> nid={result}")
        await self._adopt_lost(s, lost)

    async def _creatable(
        self, s: NoteStoreSession, cards: list[_Card]
    ) -> list[tuple[_Card, NewNote]]:
        """The notes to create, their decks made first; a card that cannot be is failed."""
        todo: list[tuple[_Card, NewNote]] = []
        for card in cards:
            new = self._new_note(card)
            if new is not None:
                todo.append((card, new))
        await self._refuse_duplicates(s, todo)
        todo = [(c, n) for c, n in todo if c.error is None]
        failed = await self._ensure_decks(s, {new.deck for _, new in todo}) if todo else {}
        for card, new in todo:
            if new.deck in failed:
                card.fail(failed[new.deck])
        return [(c, n) for c, n in todo if c.error is None]

    async def _refuse_duplicates(
        self, s: NoteStoreSession, todo: list[tuple[_Card, NewNote]]
    ) -> None:
        """Refuse a new note whose first field a note of its type already holds in its deck.

        First fields compare through `first_field_key`; a card counts as in the deck it
        belongs to (its home deck). The notes Anki held at the content scan are checked,
        their decks read in one batch, and so is every card this run created or resolved
        before: the earlier card wins, the later one is refused. Checking and reserving
        a field share no await, so batches run at once never both get it.
        """
        keyed = [(c, n, k) for c, n in todo if (k := self._front_key(n))]
        index = self._index
        nids = sorted(
            {n for _, new, k in keyed for n, _ in index.get(new.model.casefold(), {}).get(k, [])}
        )
        held: dict[int, HeldNote | None | Exception] = {}
        if nids:
            try:
                held = await s.read_notes(nids)
            except AddonOutdated:
                raise
            except Exception as e:
                held = dict.fromkeys(nids, e)
        for card, new, key in keyed:
            model_key = new.model.casefold()
            deck = new.deck.casefold()
            earlier = self._fronts.get((model_key, deck, key))
            reserved = self._reserved_front_holder(card, model_key, deck, key, earlier_only=False)
            anki_holder = self._anki_front_holder(card, model_key, deck, key, held)
            if allow_front_assignment(
                is_create=True,
                same_slot=False,
                slot_claimed_in_run=earlier is not None,
                slot_reserved_by_other=reserved is not None,
                anki_other_holds_slot=anki_holder is not None,
            ):
                self._fronts.setdefault((model_key, deck, key), card)
            else:
                holder = (
                    earlier
                    if earlier is not None
                    else (reserved if reserved is not None else anki_holder)
                )
                assert holder is not None
                card.duplicate = (holder, new.deck, new.model)
                card.fail("duplicate first field")

    def _front_key(self, new: NewNote) -> str:
        info = self._types.get(new.model.casefold())
        if not isinstance(info, NoteTypeInfo) or not info.fields:
            return ""
        return first_field_key(new.fields.get(info.fields[0], ""))

    def _reserved_front_holder(
        self, card: _Card, model_key: str, deck: str, key: str, *, earlier_only: bool
    ) -> str | None:
        """Another nid-bound vault card with a pre-scanned reservation on `(model, deck, key)`."""
        self_loc = card.loc
        self_order = (card.work.source_file.as_posix(), card.work.source_index)
        initial_holders = self._initial_slots.get((model_key, deck, key), ())
        for label, planned_nid, planned_path, planned_idx in self._claims.nid_fronts.get(
            (model_key, deck, key), ()
        ):
            if (planned_path, planned_idx) == self_loc:
                continue
            if earlier_only:
                staying = planned_nid in initial_holders and planned_nid != card.nid
                if not staying and (planned_path.as_posix(), planned_idx) >= self_order:
                    continue
            return f"note {planned_nid} of {label}"
        return None

    def _anki_front_holder(
        self,
        card: _Card,
        model_key: str,
        deck: str,
        key: str,
        held: dict[int, HeldNote | None | Exception],
    ) -> int | Exception | None:
        """Another Anki note holding `(model, deck, key)`, or a read error (fail closed)."""
        for nid, _ in self._index.get(model_key, {}).get(key, []):
            if card.nid is not None and nid == card.nid:
                continue
            note = held.get(nid)
            if isinstance(note, Exception):
                return Exception(f"note {nid}, whose decks could not be read: {note}")
            if note and any(c.home_deck and c.home_deck.casefold() == deck for c in note.cards):
                return nid
        return None

    def _validate_fields(self, cards: list[_Card]) -> None:
        """Refuse cards whose user fields do not map cleanly to their target note type."""
        for card in cards:
            if card.error is not None:
                continue
            info = self._type(card.work.note.model)
            if not isinstance(info, NoteTypeInfo):
                continue
            matched, unknown = _classify_user_fields(info, card.work.note.fields)
            mapped = _type_fields(info, card.work.note.fields)
            first_mapped = bool(info.fields and info.fields[0] in mapped)
            if allow_field_write(len(matched), len(unknown), first_mapped):
                continue
            if unknown:
                valid = ", ".join(f for f in info.fields if f != SOURCE_FIELD)
                bad = ", ".join(repr(k) for k in unknown)
                card.fail(
                    f"unknown field(s) {bad} for note type '{info.name}' (valid fields: {valid})"
                )
            else:
                card.fail(f"no recognized fields for note type '{info.name}'")

    @staticmethod
    def _occupies_slot(card: _Card, model_key: str, deck_key: str, key: str) -> bool:
        """True iff `card.held` already holds `(model_key, deck_key, key)` on every card."""
        held = card.held
        return (
            held is not None
            and held.model.casefold() == model_key
            and _held_first_key(held) == key
            and bool(held.cards)
            and all(
                c.home_deck is not None and c.home_deck.casefold() == deck_key for c in held.cards
            )
        )

    def _partition_resolved_fronts(
        self, cards: list[_Card]
    ) -> list[tuple[_Card, NoteTypeInfo, tuple[str, str, str]]]:
        """Reserve unchanged resolved slots; return cards moving into a different slot."""
        moving: list[tuple[_Card, NoteTypeInfo, tuple[str, str, str]]] = []
        for card in cards:
            if card.error is not None or card.nid is None:
                continue
            info = self._type(card.work.note.model)
            if not isinstance(info, NoteTypeInfo):
                continue
            key = _first_key(info, card.work.note.fields)
            if not key:
                continue
            slot = (info.name.casefold(), card.work.note.deck.casefold(), key)
            if self._occupies_slot(card, *slot):
                if allow_front_assignment(False, True, False, False, False):
                    self._fronts.setdefault(slot, card)
            else:
                moving.append((card, info, slot))
        return moving

    def _check_resolved_fronts(self, cards: list[_Card]) -> None:
        """Reserve unchanged resolved fronts and refuse vault updates that collide on a slot."""
        moving = self._partition_resolved_fronts(cards)
        for card, info, slot in moving:
            model_key, deck_key, key = slot
            earlier = self._fronts.get(slot)
            slot_claimed = earlier is not None and earlier.loc != card.loc
            reserved = self._reserved_front_holder(
                card, model_key, deck_key, key, earlier_only=True
            )
            if allow_front_assignment(
                is_create=False,
                same_slot=False,
                slot_claimed_in_run=slot_claimed,
                slot_reserved_by_other=reserved is not None,
                anki_other_holds_slot=False,
            ):
                self._fronts[slot] = card
            else:
                holder = earlier if slot_claimed else reserved
                assert holder is not None
                card.duplicate = (holder, card.work.note.deck, info.name)
                card.fail("duplicate first field")

    @staticmethod
    def _duplicate_error(card: _Card) -> str:
        """The refusal of a duplicate, naming the card, its file and what holds the field."""
        assert card.duplicate is not None
        holder, deck, model = card.duplicate
        if isinstance(holder, _Card):
            if holder.nid is not None:
                what = f"note {holder.nid} of {holder.label}"
            elif holder.error is not None:
                what = f"{holder.label}, which was not created either ({holder.error})"
            else:
                what = f"{holder.label}, which this run creates"
        elif isinstance(holder, (Exception, str)):
            what = str(holder)
        else:
            what = f"note {holder}"
        verb = "Not updated" if card.nid is not None else "Not created"
        return (
            f"duplicate first field: {card.label} ({card.work.source_file.as_posix()}) has "
            f"the same first field as {what} in deck '{deck}' ({model}). {verb}: change "
            "the card's first field or its deck"
        )

    def _new_note(self, card: _Card) -> NewNote | None:
        note = card.work.note
        info = self._type(note.model)
        if not isinstance(info, NoteTypeInfo):
            card.fail(info)
            return None
        return NewNote(
            info.name, note.deck, _type_fields(info, note.fields), tuple(anki_tags(note.tags))
        )

    async def _adopt_lost(
        self, s: NoteStoreSession, lost: Sequence[tuple[_Card, Exception]]
    ) -> None:
        """A create whose reply was lost: the note found by the card's Arete id, if any."""
        if not lost:
            return
        ids = [c.lookup_id for c, _ in lost if c.lookup_id]
        try:
            found = await s.find_by_arete_ids(ids) if ids else {}
        except AddonOutdated:
            raise
        except Exception as e:
            found = dict.fromkeys(ids, e)
        for card, error in lost:
            result = found.get(card.lookup_id or "", [])
            free = (
                []
                if isinstance(result, Exception)
                else [h for h in result if self._free(card, h.nid)]
            )
            landed = min(free, key=lambda h: h.nid) if free else None
            if landed is not None and self._claim(card, landed.nid, "adopt"):
                card.held = landed
                self._log.warning(f"[adopt] {error}; Anki holds {card.lookup_id} as nid={card.nid}")
                continue
            card.fail(
                f"{error}. No note with id {card.lookup_id} found in Anki, so it was not sent "
                "again; the next sync reconciles this card"
            )

    async def _read_adopted(self, s: NoteStoreSession, cards: list[_Card]) -> None:
        """Read whole each adopted note its lookup read without cards (a content match)."""
        nids = sorted({c.nid for c in cards if c.nid is not None})
        if not nids:
            return
        try:
            held = await s.read_notes(nids)
        except AddonOutdated:
            raise
        except Exception as e:
            held = dict.fromkeys(nids, e)
        for card in cards:
            got = held.get(card.nid or 0)
            if isinstance(got, HeldNote):
                card.held = got
            else:
                card.fail(f"reading adopted note {card.nid} failed: {got or 'not found'}")

    # -- compare and write ---------------------------------------------------

    async def _write(self, s: NoteStoreSession, cards: list[_Card]) -> None:
        planned = await self._changes(s, cards)
        if self._dry:
            for card, change in planned:
                card.changed = True
                self._plan(_describe(card, change))
            return
        if planned:
            try:
                errors = await s.apply_changes([c for _, c in planned])
            except AddonOutdated:
                raise
            except Exception as e:
                errors = [e] * len(planned)
            for (card, _), error in zip(planned, errors, strict=True):
                if error is None:
                    card.changed = True
                else:
                    card.fail(error)
        await self._read_created(s, [c for c in cards if c.how == "create" and c.error is None])

    async def _changes(
        self, s: NoteStoreSession, cards: list[_Card]
    ) -> list[tuple[_Card, NoteChange]]:
        """Each resolved note's change, its home deck made first; empty changes left out."""
        planned: list[tuple[_Card, NoteChange]] = []
        for card in cards:
            if card.error is None and card.held is not None and card.how != "create":
                change = self._change_for(card, card.held)
                if change is not None and not change.is_empty:
                    planned.append((card, change))
        moves = {c.home_deck[1] for _, c in planned if c.home_deck}
        failed = await self._ensure_decks(s, moves) if moves else {}
        for card, change in planned:
            if change.home_deck and change.home_deck[1] in failed:
                card.fail(failed[change.home_deck[1]])
        return [(card, change) for card, change in planned if card.error is None]

    def _change_for(self, card: _Card, held: HeldNote) -> NoteChange | None:
        """What the note needs to equal the vault, or None after failing the card."""
        note = card.work.note
        info = self._type(note.model)
        if not isinstance(info, NoteTypeInfo):
            card.fail(info)
            return None
        retype = None
        if held.model.casefold() != info.name.casefold():
            n_cards = len(held.cards)
            lost = 0 if info.is_cloze else sum(1 for c in held.cards if c.ord >= info.n_templates)
            if lost:
                card.fail(
                    f"Changing note {held.nid} from {held.model} to {info.name} would delete "
                    f"{lost} of its {n_cards} cards and their reviews; not "
                    "converting. Split the card in the vault, or change the type in Anki."
                )
                return None
            old = self._types.get(held.model.casefold())
            old_fields = list(old.fields) if isinstance(old, NoteTypeInfo) else list(held.fields)
            retype = (info.name, tuple(map_note_type_fields(old_fields, list(info.fields))))
        fields = _type_fields(info, note.fields)
        # Invariant 1: omitted note-type fields (except `_obsidian_source` outside vault)
        # are cleared to "" so removed vault fields and Anki-side edits do not survive.
        # Done here only — never in `_type_fields`, which `rewrite_fields` uses for partial writes.
        for name in info.fields:
            if name not in fields and name != SOURCE_FIELD:
                fields[name] = ""
        if retype is None and all(held.fields.get(k, "") == v for k, v in fields.items()):
            fields = {}
        add, remove = _tag_change(note.tags, held.tags)
        return NoteChange(
            held.nid,
            retype=retype,
            fields=fields or None,
            add_tags=add,
            remove_tags=remove,
            home_deck=_deck_change(note.deck, held),
        )

    async def _read_created(self, s: NoteStoreSession, cards: list[_Card]) -> None:
        """Read the created notes once, for the card id the vault records."""
        nids = sorted({c.nid for c in cards if c.nid is not None})
        if not nids:
            return
        try:
            held = await s.read_notes(nids)
        except AddonOutdated:
            raise
        except Exception as e:
            self._log.warning(f"Failed to fetch CIDs for {len(nids)} new notes: {e}")
            return
        for card in cards:
            got = held.get(card.nid or 0)
            if isinstance(got, HeldNote):
                card.held = got

    # -- report --------------------------------------------------------------

    def _result(self, card: _Card) -> UpdateItem:
        work = card.work
        if self._dry:
            return self._planned(card)
        if card.error is not None or card.nid is None:
            error = card.error or "no decision was reached for this card"
            self._log.error(
                f"ERR file={work.source_file.as_posix()} card={work.source_index} error={error}"
            )
            return UpdateItem(
                work.source_file, work.source_index, None, None, False, error, work.note
            )
        cids = [c.cid for c in card.held.cards] if card.held else []
        new_cid = None
        if card.how != "update":
            new_cid = str(cids[0]) if cids else None
            self._log.info(
                f"[{'heal' if card.how == 'adopt' else 'create'}] {work.source_file.as_posix()} "
                f"#{work.source_index} -> nid={card.nid} cid={new_cid}"
            )
        elif work.note.cid and cids and work.note.cid.strip() not in {str(c) for c in cids}:
            new_cid = str(cids[0])
        return UpdateItem(
            work.source_file,
            work.source_index,
            str(card.nid),
            new_cid,
            True,
            None,
            work.note,
            changed=card.changed,
        )

    def _planned(self, card: _Card) -> UpdateItem:
        """A dry run's result: the note the card resolved to, or the refusal; no cid."""
        work = card.work
        if card.error is not None:
            self._plan(f"would refuse {card.label}: {card.error}")
            return UpdateItem(
                work.source_file, work.source_index, None, None, False, card.error, work.note
            )
        if card.how == "adopt":
            self._plan(f"would adopt nid={card.nid} for {card.label}")
        nid = None if card.nid is None else str(card.nid)
        return UpdateItem(
            work.source_file, work.source_index, nid, None, True, None, work.note, card.changed
        )


def _describe(card: _Card, change: NoteChange) -> str:
    """One line saying what a sync would overwrite on the card's note."""
    held = card.held
    parts = []
    if change.retype and held is not None:
        parts.append(f"type {held.model} -> {change.retype[0]}")
    if change.fields and held is not None:
        names = [k for k, v in change.fields.items() if held.fields.get(k, "") != v]
        parts.append(f"fields {', '.join(names or list(change.fields))}")
    if change.add_tags or change.remove_tags:
        tags = [f"+{t}" for t in change.add_tags] + [f"-{t}" for t in change.remove_tags]
        parts.append(f"tags {' '.join(tags)}")
    if change.home_deck and held is not None:
        before = sorted({str(c.home_deck) for c in held.cards})
        parts.append(f"deck {', '.join(before)} -> {change.home_deck[1]}")
    return f"would overwrite nid={change.nid} for {card.label}: {'; '.join(parts)}"


def _tag_change(
    vault: Sequence[str], held: Sequence[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Tags to add and to remove so the note's tags equal the vault's, ignoring case.

    The vault's tags are compared as Anki stores them (`anki_tags`): a vault tag
    `Cognitive Science` is the note's `Cognitive` and `Science`. Those forms are also what
    is sent, as on create, since Anki keeps them as sent. A tag Anki owns stays on the
    note.
    """
    stored = anki_tags(vault)
    wanted = {t.casefold() for t in stored}
    present = {t.casefold() for t in held}
    add = tuple(t for t in stored if t.casefold() not in present)
    remove = tuple(
        t for t in held if t.casefold() not in wanted and t.casefold() not in ANKI_OWNED_TAGS
    )
    return add, remove


def _deck_change(deck: str, held: HeldNote) -> tuple[tuple[int, ...], str] | None:
    """Every card filed under the vault's deck, unless each provably is already."""
    if not held.cards:
        return None
    if all(
        c.home_deck is not None and c.home_deck.casefold() == deck.casefold() for c in held.cards
    ):
        return None
    return tuple(c.cid for c in held.cards), deck
