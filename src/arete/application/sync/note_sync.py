"""Imperative sync shell over `NoteStorePort`, delegating all decisions to `domain.planner`.

`NoteSync` fetches only the Anki data unresolved cards need (preserving minimal HTTP
round-trips), runs the pure decision stages in `arete.domain.planner`, and executes the
resulting creates and updates through `NoteStoreSession`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Collection, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager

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
from arete.domain.planner import (
    SOURCE_FIELD,
    CardLoc,
    CardSpec,
    FrontSlot,
    PlanDraft,
    PlanEntry,
    SyncRunState,
    VaultClaims,
    arete_ids_of,
    begin_plan,
    first_key,
    format_duplicate_error,
    held_first_key,
    parse_declared_nids,
    plan_content_resolution,
    plan_creates,
    plan_fields_and_fronts,
    plan_id_resolution,
    plan_nid_resolution,
    plan_updates,
    prepare_creates,
    resolve_vault_claims,
    type_fields,
)

__all__ = ["SOURCE_FIELD", "NoteSync", "VaultClaims"]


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


def _spec_of(work: WorkItem) -> CardSpec:
    note = work.note
    return CardSpec.from_fields(
        source_file=work.source_file,
        source_index=work.source_index,
        arete_id=note.arete_id,
        raw_nid=note.nid,
        model=note.model,
        deck=note.deck,
        fields=note.fields,
        tags=note.tags,
    )


def _describe(entry: PlanEntry, change: NoteChange) -> str:
    """One line saying what a sync would overwrite on the card's note."""
    held = entry.held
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
    return f"would overwrite nid={change.nid} for {entry.spec.label}: {'; '.join(parts)}"


class NoteSync:
    """I/O shell executing pure sync plans from `domain.planner` against a `NoteStorePort`."""

    def __init__(
        self,
        store: NoteStorePort,
        claims: VaultClaims | None = None,
        logger: logging.Logger | None = None,
        dry_run: bool = False,
    ):
        """One instance per run: caches and run state persist across batches."""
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
        self._claimed: dict[int, tuple[CardLoc, str]] = {}
        self._fronts: dict[FrontSlot, tuple[CardLoc, str, int | None]] = {}
        self._outcomes: dict[CardLoc, tuple[int | None, str | None]] = {}
        self._snapshot: dict[int, HeldNote | None] = {}
        self._initial_slots: dict[FrontSlot, frozenset[int]] = {}
        self._shared_session: _LazySession | None = None

    @asynccontextmanager
    async def session_scope(self) -> AsyncGenerator[None, None]:
        """Hold one lazy store session across prefetch, batches, and source-line rewrites."""
        async with AsyncExitStack() as stack:
            self._shared_session = _LazySession(self._store, stack)
            try:
                yield
            finally:
                self._shared_session = None

    async def sync_notes(self, work_items: list[WorkItem]) -> list[UpdateItem]:
        """Plan and execute one batch of vault cards over a lazy store session."""
        state = SyncRunState(
            claimed_nids=self._claimed,
            claimed_fronts=self._fronts,
            initial_slots=self._initial_slots,
        )
        draft = begin_plan(
            [_spec_of(w) for w in work_items],
            self._claims,
            state,
            shared_nids=self._claimed,
            shared_fronts=self._fronts,
        )
        changed: dict[CardLoc, bool] = {}
        try:
            if self._shared_session is not None:
                await self._run(self._shared_session, draft, changed)
            else:
                async with AsyncExitStack() as stack:
                    await self._run(_LazySession(self._store, stack), draft, changed)
        except AddonOutdated:
            raise
        except Exception as e:
            self._log.error(f"[sync] the Anki collection could not be used: {e}")
            for entry in draft.entries:
                entry.fail(f"Anki collection unavailable: {e}")
        return [
            self._result(work, entry, changed.get(entry.spec.loc, False))
            for work, entry in zip(work_items, draft.entries, strict=True)
        ]

    def _index_snapshot_note(
        self, nid: int, note: HeldNote | None | Exception, slots: dict[FrontSlot, set[int]]
    ) -> None:
        """Record one prefetched note in `self._snapshot` and its occupied front slots."""
        if isinstance(note, Exception):
            return
        self._snapshot[nid] = note
        if not (isinstance(note, HeldNote) and note.cards):
            return
        key = held_first_key(note)
        if not key:
            return
        model_key = note.model.casefold()
        for c in note.cards:
            if c.home_deck:
                slots.setdefault((model_key, c.home_deck.casefold(), key), set()).add(nid)

    async def prefetch(self, nids: Collection[int], models: Collection[str]) -> None:
        """Read note types, decks, and declared notes in one session before batches run."""
        try:
            if self._shared_session is not None:
                held = await self._prefetch_with(self._shared_session, nids, models)
            else:
                async with self._store.session() as s:
                    held = await self._prefetch_with(s, nids, models)
        except AddonOutdated:
            raise
        except Exception as e:
            self._log.warning(f"[sync] prefetch failed; each batch reads its own notes: {e}")
            return
        slots: dict[FrontSlot, set[int]] = {}
        for nid, note in held.items():
            self._index_snapshot_note(nid, note, slots)
        self._initial_slots = {k: frozenset(v) for k, v in slots.items()}

    async def _prefetch_with(
        self, s: NoteStoreSession, nids: Collection[int], models: Collection[str]
    ) -> dict[int, HeldNote | None | Exception]:
        await self._load_types(s, models)
        self._claims = resolve_vault_claims(self._claims, self._types)
        async with self._decks_lock:
            if self._decks is None:
                self._decks = {d.casefold() for d in await s.deck_names()}
        return await s.read_notes(sorted(set(nids)))

    async def rewrite_fields(
        self, items: Sequence[tuple[int, str, dict[str, str]]]
    ) -> dict[int, Exception | None]:
        """Set fields of notes this run synced (e.g. shifted `_obsidian_source` line numbers)."""
        changes = []
        for nid, model, fields in items:
            info = self._types.get(model.casefold())
            wanted = type_fields(info, fields) if isinstance(info, NoteTypeInfo) else {}
            if wanted:
                changes.append(NoteChange(nid, fields=wanted))
        if self._dry or not changes:
            return {}
        try:
            if self._shared_session is not None:
                errors = await self._shared_session.apply_changes(changes)
            else:
                async with self._store.session() as s:
                    errors = await s.apply_changes(changes)
        except AddonOutdated:
            raise
        except Exception as e:
            errors = [e] * len(changes)
        return {c.nid: error for c, error in zip(changes, errors, strict=True)}

    async def _run(
        self, s: NoteStoreSession, draft: PlanDraft, changed: dict[CardLoc, bool]
    ) -> None:
        needed_models = {e.spec.model for e in draft.entries} | {
            c.model for c in self._claims.nid_claims
        }
        await self._load_types(s, needed_models)
        if self._claims.nid_claims:
            self._claims = resolve_vault_claims(self._claims, self._types)
            draft.claims = self._claims
        await self._ensure_source_fields(s, draft.entries)
        await self._resolve_by_nid(s, draft)
        await self._resolve_by_id(s, draft)
        await self._resolve_by_content(s, draft)
        await self._read_adopted(s, draft.entries)
        plan_fields_and_fronts(draft, self._types)
        await self._create(s, draft, changed)
        for entry in draft.entries:
            self._outcomes[entry.spec.loc] = (entry.nid, entry.error)
        for entry in draft.entries:
            if entry.duplicate is not None:
                entry.error = format_duplicate_error(
                    entry.spec,
                    entry.duplicate,
                    is_update=entry.nid is not None,
                    outcome_by_loc=self._outcomes,
                )
                if self._dry:
                    self._plan(f"would refuse {entry.spec.label}: {entry.error}")
        await self._read_adopted(s, draft.entries)
        await self._load_types(s, {e.held.model for e in draft.entries if e.held})
        plan_updates(draft, self._types)
        await self._write(s, draft.entries, changed)

    def _plan(self, line: str) -> None:
        self._log.info(f"[dry-run] {line}")

    def _flush_warnings(self, entries: Sequence[PlanEntry]) -> None:
        for entry in entries:
            for msg in entry.warnings:
                self._log.warning(msg)
            entry.warnings.clear()

    # -- note types & decks --------------------------------------------------

    async def _load_types(self, s: NoteStoreSession, names: Collection[str]) -> None:
        async with self._types_lock:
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
                return
            for req_name, info in loaded.items():
                self._types[req_name.casefold()] = info

    async def _ensure_source_fields(
        self, s: NoteStoreSession, entries: Sequence[PlanEntry]
    ) -> None:
        needed = {e.spec.model.casefold() for e in entries if SOURCE_FIELD in e.spec.fields}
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

    async def _create_missing_decks(
        self, s: NoteStoreSession, todo: list[str]
    ) -> dict[str, Exception | None]:
        """Create missing decks (or log them in dry-run mode) and return per-deck errors."""
        if self._dry:
            for name in todo:
                self._plan(f"would create deck '{name}'")
            return dict.fromkeys(todo)
        return await s.create_decks(todo) if todo else {}

    async def _ensure_decks(self, s: NoteStoreSession, names: Collection[str]) -> dict[str, str]:
        async with self._decks_lock:
            try:
                if self._decks is None:
                    self._decks = {d.casefold() for d in await s.deck_names()}
                known = self._decks
                todo = sorted({n for n in names if n.casefold() not in known})
                created = await self._create_missing_decks(s, todo)
            except Exception as e:
                return {n: f"deck '{n}' could not be checked or created: {e}" for n in names}
            failed: dict[str, str] = {}
            for name, error in created.items():
                if error is None:
                    known.add(name.casefold())
                else:
                    failed[name] = f"deck '{name}' could not be created: {error}"
            return failed

    # -- lazy Anki reads feeding pure planner stages -------------------------

    async def _resolve_by_nid(self, s: NoteStoreSession, draft: PlanDraft) -> None:
        ordered = parse_declared_nids(draft)
        if not ordered:
            return
        wanted = list(dict.fromkeys(nid for _, nid in ordered))
        held: dict[int, HeldNote | None | Exception] = {
            n: self._snapshot.pop(n) for n in wanted if n in self._snapshot
        }
        unread = [n for n in wanted if n not in held]
        if unread:
            try:
                held.update(await s.read_notes(unread))
            except AddonOutdated:
                raise
            except Exception as e:
                held.update(dict.fromkeys(unread, e))
        plan_nid_resolution(draft, self._types, held)
        self._flush_warnings(draft.entries)

    async def _resolve_by_id(self, s: NoteStoreSession, draft: PlanDraft) -> None:
        ids = list(
            dict.fromkeys(e.spec.lookup_id for e in draft.entries if e.is_open and e.spec.lookup_id)
        )
        if not ids:
            return
        try:
            found = await s.find_by_arete_ids(ids)
        except AddonOutdated:
            raise
        except Exception as e:
            found = dict.fromkeys(ids, e)
        before_nids = {e.spec.loc: e.nid for e in draft.entries}
        plan_id_resolution(draft, self._types, found)
        self._flush_warnings(draft.entries)
        for entry in draft.entries:
            if before_nids[entry.spec.loc] is None and entry.nid is not None:
                self._log.info(f" -> Healed by arete ID {entry.spec.lookup_id}: nid={entry.nid}")

    async def _content_index(
        self, s: NoteStoreSession, model: str
    ) -> dict[str, list[tuple[int, frozenset[str]]]] | Exception:
        model_key = model.casefold()
        async with self._index_lock:
            if model_key not in self._index:
                try:
                    scanned = await s.scan_model(model)
                except Exception as e:
                    return e
                index: dict[str, list[tuple[int, frozenset[str]]]] = {}
                of_type = [h for h in scanned if h.model.casefold() == model_key]
                for held in sorted(of_type, key=lambda h: h.nid):
                    if key := held_first_key(held):
                        index.setdefault(key, []).append((held.nid, frozenset(arete_ids_of(held))))
                self._index[model_key] = index
            return self._index[model_key]

    async def _resolve_by_content(self, s: NoteStoreSession, draft: PlanDraft) -> None:
        indexes: dict[str, dict[str, list[tuple[int, frozenset[str]]]] | Exception] = {}
        for entry in draft.entries:
            if not entry.is_open:
                continue
            info = self._types.get(entry.spec.model.casefold())
            if not isinstance(info, NoteTypeInfo) or not first_key(info, entry.spec.fields):
                continue
            model_key = info.name.casefold()
            if model_key not in indexes:
                indexes[model_key] = await self._content_index(s, info.name)
        if not indexes:
            return
        before_nids = {e.spec.loc: e.nid for e in draft.entries}
        plan_content_resolution(draft, self._types, indexes)
        for entry in draft.entries:
            if before_nids[entry.spec.loc] is None and entry.nid is not None:
                self._log.info(f" -> Healed! matched existing note: {entry.nid}")

    async def _read_adopted(self, s: NoteStoreSession, entries: Sequence[PlanEntry]) -> None:
        need = [
            e
            for e in entries
            if e.how == "adopt"
            and e.error is None
            and e.nid is not None
            and not (e.held and e.held.cards)
        ]
        nids = sorted({e.nid for e in need if e.nid is not None})
        if not nids:
            return
        try:
            held = await s.read_notes(nids)
        except AddonOutdated:
            raise
        except Exception as e:
            held = dict.fromkeys(nids, e)
        for entry in need:
            got = held.get(entry.nid or 0)
            if isinstance(got, HeldNote):
                entry.held = got
            else:
                entry.fail(f"reading adopted note {entry.nid} failed: {got or 'not found'}")

    # -- execute creates & writes --------------------------------------------

    async def _read_create_conflicts(
        self, s: NoteStoreSession, prepared: Sequence[tuple[PlanEntry, NewNote, str]]
    ) -> dict[int, HeldNote | None | Exception]:
        nids = sorted(
            {
                n
                for _, new, key in prepared
                if key
                for n, _ in self._index.get(new.model.casefold(), {}).get(key, [])
            }
        )
        if not nids:
            return {}
        try:
            return await s.read_notes(nids)
        except AddonOutdated:
            raise
        except Exception as e:
            return dict.fromkeys(nids, e)

    async def _send_creates(
        self,
        s: NoteStoreSession,
        draft: PlanDraft,
        todo: Sequence[tuple[PlanEntry, NewNote]],
        changed: dict[CardLoc, bool],
    ) -> None:
        try:
            results: list[int | Exception] = await s.create_notes([n for _, n in todo])
        except Exception as e:
            results = [e] * len(todo)
        lost: list[tuple[PlanEntry, Exception]] = []
        for (entry, _), result in zip(todo, results, strict=True):
            if isinstance(result, OutcomeUnknown):
                lost.append((entry, result))
            elif isinstance(result, Exception):
                entry.fail(f"Add failed: {result}")
            elif draft.claim_nid(entry, int(result), "create"):
                changed[entry.spec.loc] = True
                self._log.debug(f"[create] {entry.spec.label} -> nid={result}")
        await self._adopt_lost(s, draft, lost)

    async def _create(
        self, s: NoteStoreSession, draft: PlanDraft, changed: dict[CardLoc, bool]
    ) -> None:
        prepared = prepare_creates(draft, self._types)
        content_notes = await self._read_create_conflicts(s, prepared)
        plan_creates(draft, self._types, self._index, content_notes, prepared=prepared)
        todo = [
            (e, e.new_note) for e in draft.entries if e.error is None and e.new_note is not None
        ]
        if not todo:
            return
        failed = await self._ensure_decks(s, {new.deck for _, new in todo})
        for entry, new in todo:
            if new.deck in failed:
                entry.fail(failed[new.deck])
        todo = [(e, n) for e, n in todo if e.error is None]
        if not todo:
            return
        if self._dry:
            for entry, new in todo:
                changed[entry.spec.loc] = True
                self._plan(f"would create {entry.spec.label} in deck '{new.deck}' ({new.model})")
            return
        await self._send_creates(s, draft, todo, changed)

    def _reconcile_lost_entry(
        self,
        draft: PlanDraft,
        entry: PlanEntry,
        error: Exception,
        found: Mapping[str, list[HeldNote] | Exception],
    ) -> None:
        """Adopt a note created before an ambiguous transport failure, or fail the entry."""
        result = found.get(entry.spec.lookup_id or "", [])
        free = (
            []
            if isinstance(result, Exception)
            else [h for h in result if draft.is_free(entry.spec, h.nid)]
        )
        landed = min(free, key=lambda h: h.nid) if free else None
        if landed is not None and draft.claim_nid(entry, landed.nid, "adopt"):
            entry.held = landed
            self._log.warning(
                f"[adopt] {error}; Anki holds {entry.spec.lookup_id} as nid={entry.nid}"
            )
            return
        entry.fail(
            f"{error}. No note with id {entry.spec.lookup_id} found in Anki, so it was not "
            "sent again; the next sync reconciles this card"
        )

    async def _adopt_lost(
        self, s: NoteStoreSession, draft: PlanDraft, lost: Sequence[tuple[PlanEntry, Exception]]
    ) -> None:
        if not lost:
            return
        ids = [e.spec.lookup_id for e, _ in lost if e.spec.lookup_id]
        try:
            found = await s.find_by_arete_ids(ids) if ids else {}
        except AddonOutdated:
            raise
        except Exception as e:
            found = dict.fromkeys(ids, e)
        for entry, error in lost:
            self._reconcile_lost_entry(draft, entry, error, found)

    async def _apply_planned_changes(
        self,
        s: NoteStoreSession,
        planned: Sequence[tuple[PlanEntry, NoteChange]],
        changed: dict[CardLoc, bool],
    ) -> None:
        """Send non-empty note changes through `s`, recording successes or per-entry failures."""
        if not planned:
            return
        try:
            errors = await s.apply_changes([c for _, c in planned])
        except AddonOutdated:
            raise
        except Exception as e:
            errors = [e] * len(planned)
        for (entry, _), error in zip(planned, errors, strict=True):
            if error is None:
                changed[entry.spec.loc] = True
            else:
                entry.fail(error)

    async def _write(
        self, s: NoteStoreSession, entries: Sequence[PlanEntry], changed: dict[CardLoc, bool]
    ) -> None:
        planned = [(e, e.change) for e in entries if e.error is None and e.change is not None]
        moves = {c.home_deck[1] for _, c in planned if c.home_deck}
        failed = await self._ensure_decks(s, moves) if moves else {}
        for entry, change in planned:
            if change.home_deck and change.home_deck[1] in failed:
                entry.fail(failed[change.home_deck[1]])
        planned = [(e, c) for e, c in planned if e.error is None]
        if self._dry:
            for entry, change in planned:
                changed[entry.spec.loc] = True
                self._plan(_describe(entry, change))
            return
        await self._apply_planned_changes(s, planned, changed)
        await self._read_created(s, [e for e in entries if e.how == "create" and e.error is None])

    async def _read_created(self, s: NoteStoreSession, entries: Sequence[PlanEntry]) -> None:
        nids = sorted({e.nid for e in entries if e.nid is not None})
        if not nids:
            return
        try:
            held = await s.read_notes(nids)
        except AddonOutdated:
            raise
        except Exception as e:
            self._log.warning(f"Failed to fetch CIDs for {len(nids)} new notes: {e}")
            return
        for entry in entries:
            got = held.get(entry.nid or 0)
            if isinstance(got, HeldNote):
                entry.held = got

    # -- reporting -----------------------------------------------------------

    def _dry_run_result(self, work: WorkItem, entry: PlanEntry, did_change: bool) -> UpdateItem:
        """Build the dry-run `UpdateItem` for `entry` and log what would have happened."""
        if entry.error is not None:
            self._plan(f"would refuse {entry.spec.label}: {entry.error}")
            return UpdateItem(
                work.source_file, work.source_index, None, None, False, entry.error, work.note
            )
        if entry.how == "adopt":
            self._plan(f"would adopt nid={entry.nid} for {entry.spec.label}")
        nid = None if entry.nid is None else str(entry.nid)
        return UpdateItem(
            work.source_file, work.source_index, nid, None, True, None, work.note, did_change
        )

    def _new_cid_for(self, work: WorkItem, entry: PlanEntry) -> str | None:
        """Return a replacement CID to write back for created/adopted or stale-CID notes."""
        cids = [c.cid for c in entry.held.cards] if entry.held else []
        if entry.how != "update":
            new_cid = str(cids[0]) if cids else None
            self._log.info(
                f"[{'heal' if entry.how == 'adopt' else 'create'}] {work.source_file.as_posix()} "
                f"#{work.source_index} -> nid={entry.nid} cid={new_cid}"
            )
            return new_cid
        if work.note.cid and cids and work.note.cid.strip() not in {str(c) for c in cids}:
            return str(cids[0])
        return None

    def _result(self, work: WorkItem, entry: PlanEntry, did_change: bool) -> UpdateItem:
        if self._dry:
            return self._dry_run_result(work, entry, did_change)
        if entry.error is not None or entry.nid is None:
            error = entry.error or "no decision was reached for this card"
            self._log.error(
                f"ERR file={work.source_file.as_posix()} card={work.source_index} error={error}"
            )
            return UpdateItem(
                work.source_file, work.source_index, None, None, False, error, work.note
            )
        return UpdateItem(
            work.source_file,
            work.source_index,
            str(entry.nid),
            self._new_cid_for(work, entry),
            True,
            None,
            work.note,
            changed=did_change,
        )
