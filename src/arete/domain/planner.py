"""Pure sync and prune planners: zero I/O, zero async, zero logging.

All reconciliation, field-safety, duplicate-front, note-diff, and prune-subtree decisions
live here as pure functions over immutable snapshots and explicit state. The application
layer (`note_sync.py`, `prune.py`) only fetches Anki state, calls this planner, and
executes the resulting plan.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from arete.domain.identity import ANKI_OWNED_TAGS, anki_tags, first_field_key
from arete.domain.models import HeldNote, NewNote, NoteChange, NoteTypeInfo, deck_parents
from arete.domain.note_types import map_note_type_fields
from arete.domain.ownership import is_arete_id
from arete.domain.reconciliation import (
    allow_field_write,
    allow_front_assignment,
    allow_prune,
    choose_tagged,
    orphan,
)

SOURCE_FIELD = "_obsidian_source"

CardLoc = tuple[Path, int]
FrontSlot = tuple[str, str, str]  # (model_cf, deck_cf, first_field_key)
FrontHolder = tuple[CardLoc, str, int | None] | int | str | Exception


# ---------------------------------------------------------------------------
# Pure input / state / output value objects for sync planning
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NidClaim:
    """An nid-bound custom-model vault card whose first-field slot awaits Anki `NoteTypeInfo`."""

    label: str
    nid: int
    path: Path
    index: int
    model: str
    deck: str
    fields: Mapping[str, str]


@dataclass(frozen=True)
class VaultClaims:
    """What the scanned vault declares, for telling a copied id from a foreign one.

    `nid_owners` maps each declared nid to the casefolded Arete ids of the cards
    declaring it (None for a card without one). `arete_ids` holds every declared Arete
    id, casefolded. `nid_fronts` pre-reserves `(model_cf, deck_cf, first_field_key)` for
    nid-bound cards across batches; custom-model cards enter `nid_claims` until Anki's
    `NoteTypeInfo` defines their true first field.
    """

    nid_owners: dict[int, frozenset[str | None]] = field(default_factory=dict)
    arete_ids: frozenset[str] = frozenset()
    nid_fronts: dict[FrontSlot, tuple[tuple[str, int, Path, int], ...]] = field(
        default_factory=dict
    )
    nid_claims: tuple[NidClaim, ...] = ()


def resolve_vault_claims(
    claims: VaultClaims,
    note_types: Mapping[str, NoteTypeInfo | None | Exception],
) -> VaultClaims:
    """Resolve pending custom-model `nid_claims` into `nid_fronts` using Anki's field order."""
    if not claims.nid_claims:
        return claims
    fronts: dict[FrontSlot, list[tuple[str, int, Path, int]]] = {
        slot: list(holders) for slot, holders in claims.nid_fronts.items()
    }
    remaining: list[NidClaim] = []
    for claim in claims.nid_claims:
        info = note_types.get(claim.model.casefold())
        if not isinstance(info, NoteTypeInfo):
            remaining.append(claim)
            continue
        fkey = first_key(info, claim.fields)
        if fkey:
            slot = (info.name.casefold(), claim.deck.casefold(), fkey)
            entry = (claim.label, claim.nid, claim.path, claim.index)
            holders = fronts.setdefault(slot, [])
            if entry not in holders:
                holders.append(entry)
    return VaultClaims(
        claims.nid_owners,
        claims.arete_ids,
        {k: tuple(v) for k, v in fronts.items()},
        tuple(remaining),
    )


@dataclass(frozen=True)
class CardSpec:
    """Pure sync input for one vault card (no I/O handles or mutable state)."""

    loc: CardLoc
    label: str
    arete_id: str | None
    own_id: str | None
    lookup_id: str | None
    raw_nid: str | None
    model: str
    deck: str
    fields: Mapping[str, str]
    tags: tuple[str, ...]

    @classmethod
    def from_fields(
        cls,
        *,
        source_file: Path,
        source_index: int,
        arete_id: str | None,
        raw_nid: str | None,
        model: str,
        deck: str,
        fields: Mapping[str, str],
        tags: Sequence[str],
    ) -> CardSpec:
        """Build a normalized `CardSpec` from raw card attributes."""
        stripped_id = arete_id.strip() if arete_id and arete_id.strip() else None
        own = stripped_id.casefold() if stripped_id else None
        lookup = arete_id if arete_id and is_arete_id(arete_id) else None
        cleaned_nid = raw_nid.strip() if raw_nid and raw_nid.strip() else None
        return cls(
            loc=(source_file, source_index),
            label=f"{source_file.name} #{source_index}",
            arete_id=arete_id,
            own_id=own,
            lookup_id=lookup,
            raw_nid=cleaned_nid,
            model=model,
            deck=deck,
            fields=dict(fields),
            tags=tuple(tags),
        )


@dataclass(frozen=True)
class AnkiSnapshot:
    """Everything read from Anki needed to compute a complete `SyncPlan` purely."""

    note_types: Mapping[str, NoteTypeInfo | None | Exception] = field(default_factory=dict)
    notes_by_nid: Mapping[int, HeldNote | None | Exception] = field(default_factory=dict)
    notes_by_id: Mapping[str, Sequence[HeldNote] | Exception] = field(default_factory=dict)
    content_index: Mapping[str, Mapping[str, Sequence[tuple[int, frozenset[str]]]] | Exception] = (
        field(default_factory=dict)
    )
    content_notes: Mapping[int, HeldNote | None | Exception] = field(default_factory=dict)


@dataclass(frozen=True)
class SyncRunState:
    """Explicit cross-batch state carried into and out of pure sync planning."""

    claimed_nids: Mapping[int, tuple[CardLoc, str]] = field(default_factory=dict)
    claimed_fronts: Mapping[FrontSlot, tuple[CardLoc, str, int | None]] = field(
        default_factory=dict
    )
    initial_slots: Mapping[FrontSlot, frozenset[int]] = field(default_factory=dict)


@dataclass(frozen=True)
class DuplicateRef:
    """Structured explanation of what blocked a card's first-field slot."""

    holder: FrontHolder
    deck: str
    model: str


@dataclass(frozen=True)
class CardDecision:
    """Pure decision for one card: update, adopt, create, or refuse."""

    loc: CardLoc
    action: Literal["update", "adopt", "create", "refuse"]
    nid: int | None = None
    held: HeldNote | None = None
    new_note: NewNote | None = None
    change: NoteChange | None = None
    error: str | None = None
    duplicate: DuplicateRef | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class SyncPlan:
    """Immutable result of planning a batch (or whole vault) of cards."""

    decisions: tuple[CardDecision, ...]
    needed_decks: frozenset[str]
    next_state: SyncRunState


# ---------------------------------------------------------------------------
# Pure field / tag / deck / change helpers
# ---------------------------------------------------------------------------


def type_fields(info: NoteTypeInfo, fields: Mapping[str, str]) -> dict[str, str]:
    """The vault's fields under the type's names, in the type's order; others dropped.

    A vault field matches a type field by exact name, else ignoring case. Values are
    normalized to NFC to match Anki's text representation.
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


def classify_user_fields(
    info: NoteTypeInfo, fields: Mapping[str, str]
) -> tuple[list[str], list[str]]:
    """Partition user-supplied fields (excluding `_obsidian_source`) into matched vs unknown."""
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


def first_key(info: NoteTypeInfo, fields: Mapping[str, str]) -> str:
    """The content key of the vault card's first field under the note type."""
    mapped = type_fields(info, fields)
    return first_field_key(mapped.get(info.fields[0], "")) if info.fields else ""


def held_first_key(held: HeldNote) -> str:
    """The content key of an Anki note's first field."""
    return first_field_key(next(iter(held.fields.values()), ""))


def arete_ids_of(held: HeldNote) -> set[str]:
    """The note's tags that are valid Arete IDs, casefolded."""
    return {t.casefold() for t in held.tags if is_arete_id(t)}


def tag_change(
    vault: Sequence[str], held: Sequence[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Tags to add and to remove so the note's tags equal the vault's, ignoring case.

    Preserves Anki-owned tags (`leech`, `marked`).
    """
    stored = anki_tags(vault)
    wanted = {t.casefold() for t in stored}
    present = {t.casefold() for t in held}
    add = tuple(t for t in stored if t.casefold() not in present)
    remove = tuple(
        t for t in held if t.casefold() not in wanted and t.casefold() not in ANKI_OWNED_TAGS
    )
    return add, remove


def deck_change(deck: str, held: HeldNote) -> tuple[tuple[int, ...], str] | None:
    """Every card filed under `deck`, unless every card provably already has that home deck."""
    if not held.cards:
        return None
    if all(
        c.home_deck is not None and c.home_deck.casefold() == deck.casefold() for c in held.cards
    ):
        return None
    return tuple(c.cid for c in held.cards), deck


def lookup_note_type(
    note_types: Mapping[str, NoteTypeInfo | None | Exception], name: str
) -> NoteTypeInfo | str:
    """Return the `NoteTypeInfo` for `name`, or an error message explaining why it cannot sync."""
    key = name.casefold()
    info = note_types.get(key)
    if isinstance(info, NoteTypeInfo):
        return info
    if info is None and key in note_types:
        return f"note type '{name}' not found in Anki"
    return f"note type '{name}' could not be read: {info}"


def _plan_retype(
    held: HeldNote,
    info: NoteTypeInfo,
    note_types: Mapping[str, NoteTypeInfo | None | Exception],
) -> tuple[tuple[str, tuple[int, ...]] | None, str | None]:
    """Compute `(retype_spec, error)` when `held.model` differs from `info.name`."""
    if held.model.casefold() == info.name.casefold():
        return None, None
    lost = 0 if info.is_cloze else sum(1 for c in held.cards if c.ord >= info.n_templates)
    if lost:
        return (
            None,
            f"Changing note {held.nid} from {held.model} to {info.name} would delete "
            f"{lost} of its {len(held.cards)} cards and their reviews; not "
            "converting. Split the card in the vault, or change the type in Anki.",
        )
    old = note_types.get(held.model.casefold())
    old_fields = list(old.fields) if isinstance(old, NoteTypeInfo) else list(held.fields)
    return (info.name, tuple(map_note_type_fields(old_fields, list(info.fields)))), None


def _diff_note_fields(
    info: NoteTypeInfo,
    card_fields: Mapping[str, str],
    held_fields: Mapping[str, str],
    *,
    force_write: bool,
) -> dict[str, str] | None:
    """Return full mapped fields if any changed (or `force_write`), else None."""
    fields = type_fields(info, card_fields)
    for name in info.fields:
        if name not in fields and name != SOURCE_FIELD:
            fields[name] = ""
    if not force_write and all(held_fields.get(k, "") == v for k, v in fields.items()):
        return None
    return fields or None


def compute_note_change(
    card: CardSpec,
    held: HeldNote,
    note_types: Mapping[str, NoteTypeInfo | None | Exception],
) -> tuple[NoteChange | None, str | None]:
    """Compute `(NoteChange, None)` to make `held` equal `card`, or `(None, error)` on refusal."""
    info = lookup_note_type(note_types, card.model)
    if not isinstance(info, NoteTypeInfo):
        return None, info
    retype, err = _plan_retype(held, info, note_types)
    if err is not None:
        return None, err
    fields = _diff_note_fields(info, card.fields, held.fields, force_write=retype is not None)
    add, remove = tag_change(card.tags, held.tags)
    return (
        NoteChange(
            held.nid,
            retype=retype,
            fields=fields,
            add_tags=add,
            remove_tags=remove,
            home_deck=deck_change(card.deck, held),
        ),
        None,
    )


def format_duplicate_error(
    card: CardSpec,
    ref: DuplicateRef,
    *,
    is_update: bool,
    outcome_by_loc: Mapping[CardLoc, tuple[int | None, str | None]] | None = None,
) -> str:
    """Format a duplicate-first-field refusal naming the card, file, and conflicting holder."""
    holder = ref.holder
    if isinstance(holder, tuple):
        holder_loc, holder_label, holder_nid = holder
        if outcome_by_loc and holder_loc in outcome_by_loc:
            live_nid, live_err = outcome_by_loc[holder_loc]
            holder_nid = live_nid if live_nid is not None else holder_nid
        else:
            live_err = None
        if holder_nid is not None:
            what = f"note {holder_nid} of {holder_label}"
        elif live_err is not None:
            what = f"{holder_label}, which was not created either ({live_err})"
        else:
            what = f"{holder_label}, which this run creates"
    elif isinstance(holder, (Exception, str)):
        what = str(holder)
    else:
        what = f"note {holder}"
    verb = "Not updated" if is_update else "Not created"
    return (
        f"duplicate first field: {card.label} ({card.loc[0].as_posix()}) has "
        f"the same first field as {what} in deck '{ref.deck}' ({ref.model}). {verb}: change "
        "the card's first field or its deck"
    )


# ---------------------------------------------------------------------------
# Composable pure sync planner (shared by `plan_sync` and lazy `NoteSync`)
# ---------------------------------------------------------------------------


@dataclass
class PlanEntry:
    """Working state of one card while building a `SyncPlan`."""

    spec: CardSpec
    nid: int | None = None
    held: HeldNote | None = None
    how: Literal["update", "adopt", "create"] = "update"
    new_note: NewNote | None = None
    change: NoteChange | None = None
    error: str | None = None
    duplicate: DuplicateRef | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def is_open(self) -> bool:
        return self.error is None and self.nid is None

    def fail(self, error: object) -> None:
        if self.error is None:
            self.error = str(error)


@dataclass
class PlanDraft:
    """Mutable working accumulator for one pure planning pass."""

    entries: list[PlanEntry]
    claims: VaultClaims
    claimed_nids: dict[int, tuple[CardLoc, str]]
    claimed_fronts: dict[FrontSlot, tuple[CardLoc, str, int | None]]
    initial_slots: Mapping[FrontSlot, frozenset[int]]

    def claim_nid(
        self, entry: PlanEntry, nid: int, how: Literal["update", "adopt", "create"]
    ) -> bool:
        holder = self.claimed_nids.get(nid)
        if holder is not None and holder[0] != entry.spec.loc:
            entry.fail(f"note {nid} is already synced by {holder[1]} this run")
            return False
        self.claimed_nids[nid] = (entry.spec.loc, entry.spec.label)
        entry.nid = nid
        entry.how = how
        return True

    def declared_by_another(self, spec: CardSpec, nid: int) -> bool:
        owners = self.claims.nid_owners.get(nid)
        if not owners:
            return False
        if spec.own_id is not None:
            return bool(owners - {spec.own_id})
        return (spec.raw_nid or "") != str(nid)

    def is_free(self, spec: CardSpec, nid: int) -> bool:
        holder = self.claimed_nids.get(nid)
        taken = holder is not None and holder[0] != spec.loc
        return not taken and not self.declared_by_another(spec, nid)


def begin_plan(
    cards: Sequence[CardSpec],
    claims: VaultClaims,
    state: SyncRunState | None = None,
    *,
    shared_nids: dict[int, tuple[CardLoc, str]] | None = None,
    shared_fronts: dict[FrontSlot, tuple[CardLoc, str, int | None]] | None = None,
) -> PlanDraft:
    """Create a fresh `PlanDraft` from `cards`, `claims`, and prior `SyncRunState`."""
    base = state or SyncRunState()
    return PlanDraft(
        entries=[PlanEntry(spec=c) for c in cards],
        claims=claims,
        claimed_nids=shared_nids if shared_nids is not None else dict(base.claimed_nids),
        claimed_fronts=shared_fronts if shared_fronts is not None else dict(base.claimed_fronts),
        initial_slots=base.initial_slots,
    )


def parse_declared_nids(draft: PlanDraft) -> list[tuple[PlanEntry, int]]:
    """Parse numeric `anki.nid` values for open entries; fail non-numeric values."""
    ordered: list[tuple[PlanEntry, int]] = []
    for entry in draft.entries:
        if entry.error is not None:
            continue
        raw = entry.spec.raw_nid
        if not raw:
            continue
        try:
            nid = int(raw)
        except ValueError:
            entry.fail(f"anki.nid {raw!r} is not a note id")
            continue
        ordered.append((entry, nid))
    return ordered


def _handle_foreign_arete_tags(
    draft: PlanDraft, entry: PlanEntry, nid: int, held: HeldNote
) -> bool:
    """Warn on copied vault nid or fail on unknown foreign Arete tag; return True if handled."""
    foreign = sorted(t for t in held.tags if is_arete_id(t) and t.casefold() != entry.spec.own_id)
    if not foreign:
        return False
    if {t.casefold() for t in foreign} & draft.claims.arete_ids:
        entry.warnings.append(
            f"[copied-nid] {entry.spec.label}: nid={nid} is the note of another vault card "
            f"({', '.join(foreign)}); reconciling by ID tag / content"
        )
        return True
    entry.fail(
        f"anki.nid {nid} points at a note carrying Arete id {foreign[0]}, "
        "which no card in the vault declares. Not syncing: if this card's id was "
        "edited, restore it"
    )
    return True


def _check_nid_identity(
    draft: PlanDraft,
    entry: PlanEntry,
    nid: int,
    held: HeldNote | None | Exception,
    note_types: Mapping[str, NoteTypeInfo | None | Exception],
) -> None:
    if isinstance(held, Exception):
        entry.fail(f"reading note {nid} failed: {held}")
        return
    if held is None:
        entry.warnings.append(
            f"[dangling-nid] {entry.spec.label}: nid={nid} not in Anki; "
            "reconciling by ID tag / content"
        )
        return
    tags = {t.casefold() for t in held.tags}
    if entry.spec.own_id and entry.spec.own_id in tags:
        if draft.claim_nid(entry, nid, "update"):
            entry.held = held
        return
    if _handle_foreign_arete_tags(draft, entry, nid, held):
        return
    info = lookup_note_type(note_types, entry.spec.model)
    key = first_key(info, entry.spec.fields) if isinstance(info, NoteTypeInfo) else ""
    if key and key == held_first_key(held):
        if draft.claim_nid(entry, nid, "update"):
            entry.held = held
        return
    entry.fail(
        f"anki.nid {nid} points at a note Arete does not own: it carries no Arete id "
        "and its first field differs. Not syncing"
    )


def plan_nid_resolution(
    draft: PlanDraft,
    note_types: Mapping[str, NoteTypeInfo | None | Exception],
    notes_by_nid: Mapping[int, HeldNote | None | Exception],
) -> None:
    """Stage 1 of sync planning: verify and claim cards that declare an `anki.nid`."""
    for entry, nid in parse_declared_nids(draft):
        _check_nid_identity(draft, entry, nid, notes_by_nid.get(nid), note_types)


def _adopt_by_id(
    draft: PlanDraft,
    entry: PlanEntry,
    candidates: Sequence[HeldNote],
    note_types: Mapping[str, NoteTypeInfo | None | Exception],
) -> None:
    info = lookup_note_type(note_types, entry.spec.model)
    key = first_key(info, entry.spec.fields) if isinstance(info, NoteTypeInfo) else ""
    best, best_matches = 0, False
    available: dict[int, HeldNote] = {}
    for held in candidates:
        if held.nid <= 0:
            entry.fail("Invalid note id in exact tag lookup")
            return
        free = draft.is_free(entry.spec, held.nid)
        matches = bool(key and held_first_key(held) == key)
        if free:
            available[held.nid] = held
        best = choose_tagged(best, best_matches, held.nid, free, matches)
        if best == held.nid:
            best_matches = matches
    if best == 0:
        return
    if best < 0:
        entry.fail(f"Arete id {entry.spec.lookup_id} matches only notes claimed by another card")
        return
    chosen = available[best]
    if len(available) > 1:
        entry.warnings.append(
            f"[heal] tag {entry.spec.lookup_id} is on {len(available)} notes; using nid={best}"
        )
    if draft.claim_nid(entry, chosen.nid, "adopt"):
        entry.held = chosen


def plan_id_resolution(
    draft: PlanDraft,
    note_types: Mapping[str, NoteTypeInfo | None | Exception],
    notes_by_id: Mapping[str, Sequence[HeldNote] | Exception],
) -> None:
    """Stage 2 of sync planning: reconcile open cards by exact Arete ID tag."""
    for entry in draft.entries:
        if not entry.is_open or not entry.spec.lookup_id:
            continue
        result = notes_by_id.get(entry.spec.lookup_id, ())
        if isinstance(result, Exception):
            entry.fail(f"looking up Arete id {entry.spec.lookup_id} failed: {result}")
        else:
            _adopt_by_id(draft, entry, result, note_types)


def _adopt_entry_by_content(
    draft: PlanDraft,
    entry: PlanEntry,
    note_types: Mapping[str, NoteTypeInfo | None | Exception],
    content_index: Mapping[str, Mapping[str, Sequence[tuple[int, frozenset[str]]]] | Exception],
) -> None:
    """Try to claim a free Anki note matching `entry`'s note type and first field."""
    info = lookup_note_type(note_types, entry.spec.model)
    if not isinstance(info, NoteTypeInfo):
        return
    key = first_key(info, entry.spec.fields)
    if not key:
        return
    index = content_index.get(info.name.casefold())
    if isinstance(index, Exception):
        entry.fail(f"matching by content failed, scanning '{info.name}': {index}")
        return
    if index is None:
        return
    for nid, ids in index.get(key, ()):
        if ids <= {entry.spec.own_id} and draft.is_free(entry.spec, nid):
            draft.claim_nid(entry, nid, "adopt")
            return


def plan_content_resolution(
    draft: PlanDraft,
    note_types: Mapping[str, NoteTypeInfo | None | Exception],
    content_index: Mapping[str, Mapping[str, Sequence[tuple[int, frozenset[str]]]] | Exception],
) -> None:
    """Stage 3 of sync planning: reconcile remaining open cards by exact first field."""
    for entry in draft.entries:
        if entry.is_open:
            _adopt_entry_by_content(draft, entry, note_types, content_index)


def _occupies_slot(entry: PlanEntry, slot: FrontSlot) -> bool:
    model_key, deck_key, key = slot
    held = entry.held
    return (
        held is not None
        and held.model.casefold() == model_key
        and held_first_key(held) == key
        and bool(held.cards)
        and all(c.home_deck is not None and c.home_deck.casefold() == deck_key for c in held.cards)
    )


def _reserved_front_holder(
    draft: PlanDraft,
    entry: PlanEntry,
    slot: FrontSlot,
    *,
    earlier_only: bool,
) -> str | None:
    self_loc = entry.spec.loc
    self_order = (self_loc[0].as_posix(), self_loc[1])
    initial_holders = draft.initial_slots.get(slot, frozenset())
    for label, planned_nid, planned_path, planned_idx in draft.claims.nid_fronts.get(slot, ()):
        if (planned_path, planned_idx) == self_loc:
            continue
        if earlier_only:
            staying = planned_nid in initial_holders and planned_nid != entry.nid
            if not staying and (planned_path.as_posix(), planned_idx) >= self_order:
                continue
        return f"note {planned_nid} of {label}"
    return None


def _anki_front_holder(
    entry: PlanEntry,
    slot: FrontSlot,
    content_index: Mapping[str, Mapping[str, Sequence[tuple[int, frozenset[str]]]] | Exception],
    content_notes: Mapping[int, HeldNote | None | Exception],
) -> int | Exception | None:
    model_key, deck_key, key = slot
    index = content_index.get(model_key)
    if not isinstance(index, Mapping):
        return None
    for nid, _ in index.get(key, ()):
        if entry.nid is not None and nid == entry.nid:
            continue
        note = content_notes.get(nid)
        if isinstance(note, Exception):
            return Exception(f"note {nid}, whose decks could not be read: {note}")
        if note and any(c.home_deck and c.home_deck.casefold() == deck_key for c in note.cards):
            return nid
    return None


def _validate_entry_fields(entry: PlanEntry, info: NoteTypeInfo) -> bool:
    """Validate an entry's user fields against `info`; fail the entry and return False on error."""
    matched, unknown = classify_user_fields(info, entry.spec.fields)
    mapped = type_fields(info, entry.spec.fields)
    first_mapped = bool(info.fields and info.fields[0] in mapped)
    if allow_field_write(len(matched), len(unknown), first_mapped):
        return True
    if unknown:
        valid = ", ".join(f for f in info.fields if f != SOURCE_FIELD)
        bad = ", ".join(repr(k) for k in unknown)
        entry.fail(f"unknown field(s) {bad} for note type '{info.name}' (valid fields: {valid})")
    else:
        entry.fail(f"no recognized fields for note type '{info.name}'")
    return False


def _classify_entry_front(
    draft: PlanDraft,
    entry: PlanEntry,
    note_types: Mapping[str, NoteTypeInfo | None | Exception],
) -> tuple[PlanEntry, NoteTypeInfo, FrontSlot] | None:
    """Validate `entry` fields; claim stationary slot or return moving `(entry, info, slot)`."""
    if entry.error is not None:
        return None
    info = lookup_note_type(note_types, entry.spec.model)
    if not isinstance(info, NoteTypeInfo) or not _validate_entry_fields(entry, info):
        return None
    if entry.nid is None:
        return None
    key = first_key(info, entry.spec.fields)
    if not key:
        return None
    slot = (info.name.casefold(), entry.spec.deck.casefold(), key)
    if _occupies_slot(entry, slot):
        if allow_front_assignment(False, True, False, False, False):
            draft.claimed_fronts.setdefault(slot, (entry.spec.loc, entry.spec.label, entry.nid))
        return None
    return entry, info, slot


def _validate_and_collect_moving(
    draft: PlanDraft, note_types: Mapping[str, NoteTypeInfo | None | Exception]
) -> list[tuple[PlanEntry, NoteTypeInfo, FrontSlot]]:
    """Validate user fields, claim stationary front slots, and return moving entries."""
    moving: list[tuple[PlanEntry, NoteTypeInfo, FrontSlot]] = []
    for entry in draft.entries:
        item = _classify_entry_front(draft, entry, note_types)
        if item is not None:
            moving.append(item)
    return moving


def _claim_moving_front(
    draft: PlanDraft, entry: PlanEntry, info: NoteTypeInfo, slot: FrontSlot
) -> None:
    """Claim `slot` for an updating card whose front/deck/model changes, or refuse on duplicate."""
    earlier = draft.claimed_fronts.get(slot)
    slot_claimed = earlier is not None and earlier[0] != entry.spec.loc
    reserved = _reserved_front_holder(draft, entry, slot, earlier_only=True)
    if allow_front_assignment(
        is_create=False,
        same_slot=False,
        slot_claimed_in_run=slot_claimed,
        slot_reserved_by_other=reserved is not None,
        anki_other_holds_slot=False,
    ):
        draft.claimed_fronts[slot] = (entry.spec.loc, entry.spec.label, entry.nid)
        return
    holder: FrontHolder | None = earlier if slot_claimed else reserved
    assert holder is not None
    entry.duplicate = DuplicateRef(holder, entry.spec.deck, info.name)
    entry.fail("duplicate first field")


def plan_fields_and_fronts(
    draft: PlanDraft, note_types: Mapping[str, NoteTypeInfo | None | Exception]
) -> None:
    """Stage 4: validate user fields (`allow_field_write`) and check resolved fronts."""
    for entry, info, slot in _validate_and_collect_moving(draft, note_types):
        _claim_moving_front(draft, entry, info, slot)


def prepare_creates(
    draft: PlanDraft, note_types: Mapping[str, NoteTypeInfo | None | Exception]
) -> list[tuple[PlanEntry, NewNote, str]]:
    """Build candidate `NewNote`s for open entries; return `(entry, new_note, front_key)`."""
    candidates: list[tuple[PlanEntry, NewNote, str]] = []
    for entry in draft.entries:
        if not entry.is_open:
            continue
        info = lookup_note_type(note_types, entry.spec.model)
        if not isinstance(info, NoteTypeInfo):
            entry.fail(info)
            continue
        new = NewNote(
            info.name,
            entry.spec.deck,
            type_fields(info, entry.spec.fields),
            tuple(anki_tags(entry.spec.tags)),
        )
        fkey = first_field_key(new.fields.get(info.fields[0], "")) if info.fields else ""
        candidates.append((entry, new, fkey))
    return candidates


def _reserve_create_front(
    draft: PlanDraft,
    entry: PlanEntry,
    new: NewNote,
    key: str,
    content_index: Mapping[str, Mapping[str, Sequence[tuple[int, frozenset[str]]]] | Exception],
    content_notes: Mapping[int, HeldNote | None | Exception],
) -> bool:
    """Reserve a front slot for a new note; return False and fail `entry` if already occupied."""
    if not key:
        return True
    slot = (new.model.casefold(), new.deck.casefold(), key)
    earlier = draft.claimed_fronts.get(slot)
    reserved = _reserved_front_holder(draft, entry, slot, earlier_only=False)
    anki_holder = _anki_front_holder(entry, slot, content_index, content_notes)
    if allow_front_assignment(
        is_create=True,
        same_slot=False,
        slot_claimed_in_run=earlier is not None,
        slot_reserved_by_other=reserved is not None,
        anki_other_holds_slot=anki_holder is not None,
    ):
        draft.claimed_fronts.setdefault(slot, (entry.spec.loc, entry.spec.label, None))
        return True
    holder: FrontHolder | None = (
        earlier if earlier is not None else (reserved if reserved is not None else anki_holder)
    )
    assert holder is not None
    entry.duplicate = DuplicateRef(holder, new.deck, new.model)
    entry.fail("duplicate first field")
    return False


def plan_creates(
    draft: PlanDraft,
    note_types: Mapping[str, NoteTypeInfo | None | Exception],
    content_index: Mapping[str, Mapping[str, Sequence[tuple[int, frozenset[str]]]] | Exception],
    content_notes: Mapping[int, HeldNote | None | Exception],
    *,
    prepared: Sequence[tuple[PlanEntry, NewNote, str]] | None = None,
) -> None:
    """Stage 5: refuse duplicate-front creates and record accepted `NewNote`s."""
    candidates = prepare_creates(draft, note_types) if prepared is None else prepared
    for entry, new, key in candidates:
        if _reserve_create_front(draft, entry, new, key, content_index, content_notes):
            entry.how = "create"
            entry.new_note = new


def plan_updates(
    draft: PlanDraft, note_types: Mapping[str, NoteTypeInfo | None | Exception]
) -> None:
    """Stage 6: compute `NoteChange` for every resolved non-create entry."""
    for entry in draft.entries:
        if entry.error is not None or entry.held is None or entry.how == "create":
            continue
        change, err = compute_note_change(entry.spec, entry.held, note_types)
        if err is not None:
            entry.fail(err)
        elif change is not None and not change.is_empty:
            entry.change = change


def finalize_plan(draft: PlanDraft) -> SyncPlan:
    """Freeze a `PlanDraft` into an immutable `SyncPlan` with formatted refusal messages."""
    outcome_by_loc = {e.spec.loc: (e.nid, e.error) for e in draft.entries}
    decisions: list[CardDecision] = []
    needed_decks: set[str] = set()
    for entry in draft.entries:
        error = entry.error
        if entry.duplicate is not None:
            error = format_duplicate_error(
                entry.spec,
                entry.duplicate,
                is_update=entry.nid is not None,
                outcome_by_loc=outcome_by_loc,
            )
        if error is not None:
            decisions.append(
                CardDecision(
                    loc=entry.spec.loc,
                    action="refuse",
                    nid=entry.nid,
                    held=entry.held,
                    error=error,
                    duplicate=entry.duplicate,
                    warnings=tuple(entry.warnings),
                )
            )
            continue
        if entry.how == "create" and entry.new_note is not None:
            needed_decks.add(entry.new_note.deck)
        elif entry.change is not None and entry.change.home_deck is not None:
            needed_decks.add(entry.change.home_deck[1])
        decisions.append(
            CardDecision(
                loc=entry.spec.loc,
                action=entry.how,
                nid=entry.nid,
                held=entry.held,
                new_note=entry.new_note,
                change=entry.change,
                warnings=tuple(entry.warnings),
            )
        )
    next_state = SyncRunState(
        claimed_nids=dict(draft.claimed_nids),
        claimed_fronts=dict(draft.claimed_fronts),
        initial_slots=draft.initial_slots,
    )
    return SyncPlan(tuple(decisions), frozenset(needed_decks), next_state)


def plan_sync(
    cards: Sequence[CardSpec],
    claims: VaultClaims,
    snapshot: AnkiSnapshot,
    state: SyncRunState | None = None,
) -> SyncPlan:
    """Pure single-call sync planner composing all six decision stages."""
    draft = begin_plan(cards, resolve_vault_claims(claims, snapshot.note_types), state)
    plan_nid_resolution(draft, snapshot.note_types, snapshot.notes_by_nid)
    plan_id_resolution(draft, snapshot.note_types, snapshot.notes_by_id)
    plan_content_resolution(draft, snapshot.note_types, snapshot.content_index)
    for entry in draft.entries:
        if (
            entry.how == "adopt"
            and entry.error is None
            and entry.nid is not None
            and not (entry.held and entry.held.cards)
        ):
            got = snapshot.content_notes.get(entry.nid, snapshot.notes_by_nid.get(entry.nid))
            if isinstance(got, HeldNote):
                entry.held = got
            elif entry.held is None:
                entry.fail(f"reading adopted note {entry.nid} failed: {got or 'not found'}")
    plan_fields_and_fronts(draft, snapshot.note_types)
    plan_creates(draft, snapshot.note_types, snapshot.content_index, snapshot.content_notes)
    plan_updates(draft, snapshot.note_types)
    return finalize_plan(draft)


# ---------------------------------------------------------------------------
# Pure prune planner (orphans, deck-subtree deletability, digest, permission)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PruneSnapshot:
    """Everything read from Anki and the vault needed to plan prune purely."""

    anki_decks: frozenset[str]
    filtered_decks: frozenset[str]
    default_nids: frozenset[int]
    notes_by_deck: Mapping[str, frozenset[int]]
    note_tags: Mapping[int, Sequence[str]]
    vault_nids: frozenset[str]
    vault_arete_ids: frozenset[str]
    vault_decks: frozenset[str]


@dataclass(frozen=True)
class PrunePlan:
    """Immutable prune decision, including orphan notes, top-level decks, digest, and permission."""

    orphan_notes: tuple[tuple[int, str, str], ...]  # (nid, arete_id, deepest_deck)
    decks: tuple[str, ...]
    empty_decks_not_deleted: tuple[str, ...]
    decks_kept: tuple[str, ...]
    claimed_in_kept_decks: tuple[tuple[str, int], ...]
    digest: str
    authorized: bool


def _is_default_deck(deck: str) -> bool:
    folded = deck.casefold()
    return folded == "default" or folded.startswith("default::")


def prune_digest(orphan_notes: Sequence[tuple[int, str, str]], decks: Sequence[str]) -> str:
    """Canonical SHA-256 digest binding cross-process consent to displayed prune targets."""
    targets = [sorted([nid, aid, deck] for nid, aid, deck in orphan_notes), sorted(decks)]
    return hashlib.sha256(json.dumps(targets).encode()).hexdigest()


def _subtree_is_deletable(
    d_folded: str,
    notes: frozenset[int],
    orphan_nids: set[int],
    candidates: Sequence[str],
    deletable_folded: set[str],
) -> bool:
    """True when every note in `d_folded` is an orphan and every subdeck is already deletable."""
    if not (notes <= orphan_nids):
        return False
    prefix = d_folded + "::"
    return all(
        c.casefold() in deletable_folded for c in candidates if c.casefold().startswith(prefix)
    )


def _top_level_deletable_decks(deletable: set[str], deletable_folded: set[str]) -> tuple[str, ...]:
    """Keep only root decks whose ancestors are not also scheduled for deletion."""
    return tuple(
        sorted(
            d
            for d in deletable
            if not any(p.casefold() in deletable_folded for p in deck_parents(d))
        )
    )


def _plan_deletable_decks(
    candidates: Sequence[str],
    notes_by_deck: Mapping[str, frozenset[int]],
    orphan_nids: set[int],
    protected: set[str],
    claimed_nids: set[int],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[tuple[str, int], ...]]:
    """Bottom-up deck-subtree deletability check returning top-level deletable roots."""
    protected_folded = {d.casefold() for d in protected}
    deletable: set[str] = set()
    deletable_folded: set[str] = set()
    empty: list[str] = []
    kept: list[str] = []
    claimed_warnings: list[tuple[str, int]] = []

    for d in sorted(candidates, key=lambda name: name.count("::"), reverse=True):
        d_folded = d.casefold()
        if d_folded in protected_folded:
            continue
        notes = notes_by_deck.get(d, frozenset())
        if not notes:
            empty.append(d)
            continue
        claimed_count = sum(1 for n in notes if n in claimed_nids)
        if claimed_count:
            claimed_warnings.append((d, claimed_count))
        if _subtree_is_deletable(d_folded, notes, orphan_nids, candidates, deletable_folded):
            deletable.add(d)
            deletable_folded.add(d_folded)
        else:
            kept.append(d)

    top_decks = _top_level_deletable_decks(deletable, deletable_folded)
    return top_decks, tuple(sorted(empty)), tuple(sorted(kept)), tuple(claimed_warnings)


def _protected_decks(snap: PruneSnapshot) -> set[str]:
    """Return vault decks plus ancestors of vault and filtered decks that prune must keep."""
    protected = set(snap.vault_decks)
    for d in snap.vault_decks:
        protected.update(deck_parents(d))
    for d in snap.filtered_decks:
        protected.update(deck_parents(d))
    return protected


def _find_claimed_and_orphans(
    snap: PruneSnapshot, candidates: Sequence[str]
) -> tuple[set[int], dict[int, str]]:
    """Partition candidate-deck note IDs into vault-claimed IDs and Arete-owned orphans."""
    all_nids = sorted(set().union(*(snap.notes_by_deck.get(d, frozenset()) for d in candidates)))
    declared_folded = {aid.casefold() for aid in snap.vault_arete_ids}
    claimed = {
        nid
        for nid in all_nids
        if str(nid) in snap.vault_nids
        or any(
            is_arete_id(t) and t.casefold() in declared_folded for t in snap.note_tags.get(nid, ())
        )
    }
    orphans: dict[int, str] = {}
    for nid in all_nids:
        owner = next((t for t in snap.note_tags.get(nid, ()) if is_arete_id(t)), None)
        if orphan(owner is not None, nid in claimed, nid in snap.default_nids):
            assert owner is not None
            orphans[nid] = owner
    return claimed, orphans


def plan_prune_pure(
    snap: PruneSnapshot,
    *,
    complete: bool = True,
    has_errors: bool = False,
    dry_run: bool = False,
    confirmed: bool | str = False,
) -> PrunePlan:
    """Compute orphan notes, deletable deck subtrees, consent digest, and deletion permission."""
    filtered_folded = {d.casefold() for d in snap.filtered_decks}
    candidates = [
        d
        for d in snap.anki_decks
        if not _is_default_deck(d) and d.casefold() not in filtered_folded
    ]
    if not candidates:
        return PrunePlan((), (), (), (), (), prune_digest((), ()), False)

    protected = _protected_decks(snap)
    claimed, orphans = _find_claimed_and_orphans(snap, candidates)
    decks, empty, kept, claimed_warnings = _plan_deletable_decks(
        candidates, snap.notes_by_deck, set(orphans), protected, claimed
    )

    orphan_notes = tuple(
        (
            nid,
            orphans[nid],
            max((d for d in candidates if nid in snap.notes_by_deck.get(d, frozenset())), key=len),
        )
        for nid in sorted(orphans)
    )
    digest = prune_digest(orphan_notes, decks)
    same_plan = confirmed is True or confirmed == digest
    authorized = bool(orphan_notes or decks) and allow_prune(
        errors=has_errors or not complete,
        dry_run=dry_run,
        confirmed=bool(confirmed),
        same_plan=same_plan,
    )
    return PrunePlan(
        orphan_notes=orphan_notes,
        decks=decks,
        empty_decks_not_deleted=empty,
        decks_kept=kept,
        claimed_in_kept_decks=claimed_warnings,
        digest=digest,
        authorized=authorized,
    )
