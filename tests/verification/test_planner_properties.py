"""High-volume Hypothesis property tests directly over pure domain planners and vault schema."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from arete.application.validation import validate_meta
from arete.domain.identity import ANKI_OWNED_TAGS, anki_tags, first_field_key
from arete.domain.models import HeldCard, HeldNote, NoteTypeInfo, deck_parents
from arete.domain.ownership import is_arete_id
from arete.domain.planner import (
    AnkiSnapshot,
    CardSpec,
    PruneSnapshot,
    SyncRunState,
    VaultClaims,
    arete_ids_of,
    classify_user_fields,
    held_first_key,
    plan_prune_pure,
    plan_sync,
    tag_change,
    type_fields,
)
from arete.domain.reconciliation import allow_field_write
from arete.domain.vault import classify_frontmatter, extract_card_fields

STOCK_TYPES: dict[str, NoteTypeInfo] = {
    "basic": NoteTypeInfo("Basic", ("Front", "Back"), False, 1),
    "basic with extra": NoteTypeInfo("Basic with Extra", ("Front", "Back", "Back Extra"), False, 1),
    "basic (and reversed card)": NoteTypeInfo(
        "Basic (and reversed card)", ("Front", "Back"), False, 2
    ),
    "cloze": NoteTypeInfo("Cloze", ("Text", "Back Extra"), True, 1),
}

DECKS = ["Math", "Math::Algebra", "Physics", "Lab"]
MODELS = ["Basic", "Basic with Extra", "Basic (and reversed card)", "Cloze"]
FRONTS = ["alpha", "beta", "gamma", "delta", "epsilon"]
BACKS = ["ans1", "ans2", "ans3"]
REGULAR_TAGS = ["topic", "Review", "week 1", "important"]


def _aid(i: int) -> str:
    return f"arete_01P{i:023d}"


def _build_snapshot(notes: dict[int, HeldNote]) -> AnkiSnapshot:
    by_id: dict[str, list[HeldNote]] = {}
    content_index: dict[str, dict[str, list[tuple[int, frozenset[str]]]]] = {}
    for nid, note in sorted(notes.items()):
        ids = frozenset(arete_ids_of(note))
        for t in note.tags:
            if is_arete_id(t):
                by_id.setdefault(t, []).append(note)
                if t.casefold() != t:
                    by_id.setdefault(t.casefold(), []).append(note)
        mkey = note.model.casefold()
        fkey = held_first_key(note)
        if fkey:
            content_index.setdefault(mkey, {}).setdefault(fkey, []).append((nid, ids))
    return AnkiSnapshot(
        note_types=STOCK_TYPES,
        notes_by_nid=dict(notes),
        notes_by_id=by_id,
        content_index=content_index,
        content_notes=dict(notes),
    )


def _apply_note_change(cur: HeldNote, change: Any) -> HeldNote:
    model = cur.model
    fields = dict(cur.fields)
    tags = list(cur.tags)
    cards = list(cur.cards)
    if change.retype is not None:
        new_model, mapping = change.retype
        old_vals = list(fields.values())
        new_info = STOCK_TYPES[new_model.casefold()]
        fields = {
            name: old_vals[idx] if 0 <= idx < len(old_vals) else ""
            for name, idx in zip(new_info.fields, mapping, strict=True)
        }
        model = new_model
        if not new_info.is_cloze and new_info.n_templates > len(cards):
            for o in range(len(cards), new_info.n_templates):
                cards.append(HeldCard(cur.nid * 10 + o, o, cards[0].home_deck if cards else "Lab"))
    if change.fields is not None:
        fields.update(change.fields)
    rem_folded = {t.casefold() for t in change.remove_tags}
    tags = [t for t in tags if t.casefold() not in rem_folded]
    present = {t.casefold() for t in tags}
    for t in change.add_tags:
        if t.casefold() not in present:
            tags.append(t)
            present.add(t.casefold())
    if change.home_deck is not None:
        _cids, target_deck = change.home_deck
        cards = [HeldCard(c.cid, c.ord, target_deck, c.in_filtered) for c in cards]
    return HeldNote(cur.nid, model, fields, tuple(tags), tuple(cards))


def _apply_plan(
    notes: dict[int, HeldNote],
    decisions: Any,
    next_nid_start: int = 1000,
) -> tuple[dict[int, HeldNote], dict[tuple[Path, int], int]]:
    """Pure in-memory Anki executor for checking convergence and idempotence."""
    after = dict(notes)
    next_nid = max(after, default=next_nid_start) + 1
    assigned: dict[tuple[Path, int], int] = {}

    for dec in decisions:
        if dec.action == "refuse":
            continue
        if dec.action == "create":
            assert dec.new_note is not None
            info = STOCK_TYPES[dec.new_note.model.casefold()]
            n_cards = 1 if info.is_cloze else info.n_templates
            nid = next_nid
            next_nid += 1
            cards = tuple(HeldCard(nid * 10 + o, o, dec.new_note.deck) for o in range(n_cards))
            full_fields = {f: dec.new_note.fields.get(f, "") for f in info.fields}
            after[nid] = HeldNote(nid, info.name, full_fields, dec.new_note.tags, cards)
            assigned[dec.loc] = nid
            continue

        assert dec.nid is not None
        assigned[dec.loc] = dec.nid
        if dec.change is not None and not dec.change.is_empty:
            after[dec.nid] = _apply_note_change(after[dec.nid], dec.change)
    return after, assigned


def _slot_counts(notes: dict[int, HeldNote]) -> dict[tuple[str, str, str], int]:
    counts: dict[tuple[str, str, str], int] = {}
    for note in notes.values():
        fkey = held_first_key(note)
        if not fkey:
            continue
        decks = {c.home_deck.casefold() for c in note.cards if c.home_deck}
        for d in decks:
            slot = (note.model.casefold(), d, fkey)
            counts[slot] = counts.get(slot, 0) + 1
    return counts


def _draw_existing_notes(draw: Any) -> dict[int, HeldNote]:
    n_existing = draw(st.integers(min_value=0, max_value=4))
    notes: dict[int, HeldNote] = {}
    used_slots: set[tuple[str, str, str]] = set()
    for idx in range(n_existing):
        nid = 100 + idx
        info = STOCK_TYPES[draw(st.sampled_from(MODELS)).casefold()]
        deck = draw(st.sampled_from(DECKS))
        front = draw(st.sampled_from(FRONTS))
        slot = (info.name.casefold(), deck.casefold(), first_field_key(front))
        if slot in used_slots:
            front = f"{front}-{idx}"
            slot = (info.name.casefold(), deck.casefold(), first_field_key(front))
        used_slots.add(slot)
        fields = {
            f: (front if j == 0 else draw(st.sampled_from(BACKS)))
            for j, f in enumerate(info.fields)
        }
        tag_kind = draw(st.sampled_from(["own", "foreign", "untagged"]))
        tags: list[str] = []
        if tag_kind == "own":
            tags.append(_aid(idx))
        elif tag_kind == "foreign":
            tags.append(_aid(90 + idx))
        if draw(st.booleans()):
            tags.append("leech")
        if draw(st.booleans()):
            tags.append("Marked")
        n_cards = (
            2
            if info.name == "Basic (and reversed card)"
            else (draw(st.integers(1, 2)) if info.is_cloze else 1)
        )
        cards = tuple(HeldCard(nid * 10 + o, o, deck) for o in range(n_cards))
        notes[nid] = HeldNote(nid, info.name, fields, tuple(tags), cards)
    return notes


def _draw_vault_card(draw: Any, idx: int, existing_nids: list[int]) -> CardSpec:
    aid = _aid(idx)
    model = draw(st.sampled_from(MODELS))
    info = STOCK_TYPES[model.casefold()]
    deck = draw(st.sampled_from(DECKS))
    typo_mode = draw(st.sampled_from(["normal", "normal", "normal", "typo"]))
    if typo_mode == "typo":
        fields = {"Frnot": "oops", "Bcack": "typo"}
    else:
        fields = {info.fields[0]: draw(st.sampled_from(FRONTS))}
        if len(info.fields) > 1 and draw(st.booleans()):
            fields[info.fields[1]] = draw(st.sampled_from(BACKS))
    nid_choice = draw(st.sampled_from(["none", "own", "any_existing", "dangling"]))
    raw_nid: str | None = None
    if nid_choice == "own" and (100 + idx) in existing_nids:
        raw_nid = str(100 + idx)
    elif nid_choice == "any_existing" and existing_nids:
        raw_nid = str(draw(st.sampled_from(existing_nids)))
    elif nid_choice == "dangling":
        raw_nid = "99999"
    tags = draw(st.lists(st.sampled_from(REGULAR_TAGS), max_size=2)) + [aid]
    return CardSpec.from_fields(
        source_file=Path("vault/deck.md"),
        source_index=idx + 1,
        arete_id=aid,
        raw_nid=raw_nid,
        model=model,
        deck=deck,
        fields=fields,
        tags=tags,
    )


def _claims_and_state(
    notes: dict[int, HeldNote], specs: list[CardSpec]
) -> tuple[VaultClaims, SyncRunState]:
    nid_owners: dict[int, set[str | None]] = {}
    arete_ids: set[str] = set()
    nid_fronts: dict[tuple[str, str, str], list[tuple[str, int, Path, int]]] = {}
    for spec in specs:
        if spec.own_id:
            arete_ids.add(spec.own_id)
        if spec.raw_nid and spec.raw_nid.isdigit():
            nid_int = int(spec.raw_nid)
            nid_owners.setdefault(nid_int, set()).add(spec.own_id)
            info = STOCK_TYPES[spec.model.casefold()]
            mapped = type_fields(info, spec.fields)
            fkey = first_field_key(mapped.get(info.fields[0], "")) if info.fields else ""
            if fkey:
                nid_fronts.setdefault(
                    (info.name.casefold(), spec.deck.casefold(), fkey), []
                ).append((spec.label, nid_int, spec.loc[0], spec.loc[1]))
    claims = VaultClaims(
        {k: frozenset(v) for k, v in nid_owners.items()},
        frozenset(arete_ids),
        {k: tuple(v) for k, v in nid_fronts.items()},
    )
    initial_slots: dict[tuple[str, str, str], set[int]] = {}
    for nid, note in notes.items():
        fkey = held_first_key(note)
        if not fkey:
            continue
        for c in note.cards:
            if c.home_deck:
                initial_slots.setdefault(
                    (note.model.casefold(), c.home_deck.casefold(), fkey), set()
                ).add(nid)
    return claims, SyncRunState(initial_slots={k: frozenset(v) for k, v in initial_slots.items()})


@st.composite
def _sync_scenario(draw: Any):
    notes = _draw_existing_notes(draw)
    existing_nids = sorted(notes)
    n_cards = draw(st.integers(min_value=1, max_value=5))
    specs = [_draw_vault_card(draw, i, existing_nids) for i in range(n_cards)]
    claims, state = _claims_and_state(notes, specs)
    return notes, specs, claims, state


def _assert_decision_safety(
    notes: dict[int, HeldNote],
    specs: list[CardSpec],
    claims: VaultClaims,
    snap: AnkiSnapshot,
    decisions: Any,
) -> None:
    claimed_existing = [d.nid for d in decisions if d.action != "refuse" and d.nid is not None]
    assert len(claimed_existing) == len(set(claimed_existing))

    for spec, dec in zip(specs, decisions, strict=True):
        info = STOCK_TYPES[spec.model.casefold()]
        matched, unknown = classify_user_fields(info, spec.fields)
        mapped = type_fields(info, spec.fields)
        first_mapped = bool(info.fields and info.fields[0] in mapped)
        if not allow_field_write(len(matched), len(unknown), first_mapped):
            assert dec.action == "refuse"
        if spec.lookup_id and spec.lookup_id in snap.notes_by_id:
            assert dec.action != "create", "exact Arete-ID hit must never fall back to create"
        if dec.action != "refuse" and dec.nid is not None and dec.nid in notes:
            foreign = arete_ids_of(notes[dec.nid]) - claims.arete_ids
            assert not foreign, "foreign Arete-owned note must never be adopted or modified"
        if dec.change and dec.change.retype and dec.held:
            target = STOCK_TYPES[dec.change.retype[0].casefold()]
            if not target.is_cloze:
                assert all(c.ord < target.n_templates for c in dec.held.cards)


def _assert_post_state_invariants(
    notes: dict[int, HeldNote],
    after: dict[int, HeldNote],
    specs: list[CardSpec],
    decisions: Any,
    assigned: dict[tuple[Path, int], int],
) -> None:
    for nid, before_note in notes.items():
        before_owned = {t.casefold() for t in before_note.tags if t.casefold() in ANKI_OWNED_TAGS}
        after_owned = {t.casefold() for t in after[nid].tags if t.casefold() in ANKI_OWNED_TAGS}
        assert before_owned <= after_owned

    assert max(_slot_counts(notes).values(), default=0) <= 1
    accepted_slots: set[tuple[str, str, str]] = set()
    for spec, dec in zip(specs, decisions, strict=True):
        if dec.action == "refuse":
            continue
        held = after[assigned[spec.loc]]
        info = STOCK_TYPES[spec.model.casefold()]
        assert held.model.casefold() == info.name.casefold()
        assert all(
            c.home_deck and c.home_deck.casefold() == spec.deck.casefold() for c in held.cards
        )
        expected_fields = {f: type_fields(info, spec.fields).get(f, "") for f in info.fields}
        assert held.fields == expected_fields
        vault_tags_cf = {t.casefold() for t in anki_tags(spec.tags)}
        held_regular_cf = {t.casefold() for t in held.tags if t.casefold() not in ANKI_OWNED_TAGS}
        assert held_regular_cf == vault_tags_cf
        fkey = held_first_key(held)
        if fkey:
            slot = (held.model.casefold(), spec.deck.casefold(), fkey)
            assert slot not in accepted_slots, f"duplicate front slot across accepted cards: {slot}"
            accepted_slots.add(slot)


@settings(max_examples=80, deadline=None)
@given(_sync_scenario())
def test_plan_sync_idempotence_convergence_and_uniqueness(scenario):
    notes, specs, claims, state = scenario
    snap = _build_snapshot(notes)
    plan = plan_sync(specs, claims, snap, state)

    _assert_decision_safety(notes, specs, claims, snap, plan.decisions)
    after, assigned = _apply_plan(notes, plan.decisions)
    _assert_post_state_invariants(notes, after, specs, plan.decisions, assigned)

    accepted_specs = [
        CardSpec.from_fields(
            source_file=spec.loc[0],
            source_index=spec.loc[1],
            arete_id=spec.arete_id,
            raw_nid=str(assigned[spec.loc]),
            model=spec.model,
            deck=spec.deck,
            fields=spec.fields,
            tags=spec.tags,
        )
        for spec, dec in zip(specs, plan.decisions, strict=True)
        if dec.action != "refuse"
    ]
    if accepted_specs:
        claims2 = VaultClaims(
            {int(s.raw_nid or "0"): frozenset({s.own_id}) for s in accepted_specs},
            frozenset(s.own_id for s in accepted_specs if s.own_id),
        )
        plan2 = plan_sync(accepted_specs, claims2, _build_snapshot(after))
        assert all(
            d.action == "update" and d.change is None and d.error is None for d in plan2.decisions
        )


PRUNE_DECK_UNIVERSE = [
    "Default",
    "Default::Sub",
    "A",
    "A::B",
    "A::B::C",
    "A::D",
    "X",
    "X::Y",
    "Arete::Queue",
]


def _build_prune_snapshot(
    note_specs: list[tuple[str, str]], vault_decks: set[str], has_queue: bool
) -> tuple[PruneSnapshot, set[int]]:
    filtered_decks = frozenset({"Arete::Queue"}) if has_queue else frozenset()
    anki_decks = frozenset(d for d in PRUNE_DECK_UNIVERSE if d != "Arete::Queue" or has_queue)
    direct_notes: dict[str, set[int]] = {d: set() for d in anki_decks}
    note_tags: dict[int, tuple[str, ...]] = {}
    vault_nids: set[str] = set()
    vault_arete_ids: set[str] = set()
    manual_or_claimed: set[int] = set()

    for idx, (deck, kind) in enumerate(note_specs, start=1):
        direct_notes[deck].add(idx)
        if kind == "manual":
            note_tags[idx] = ("hand_made",)
            manual_or_claimed.add(idx)
        elif kind == "claimed_nid":
            note_tags[idx] = (_aid(idx),)
            vault_nids.add(str(idx))
            manual_or_claimed.add(idx)
        elif kind == "claimed_tag":
            aid = _aid(idx)
            note_tags[idx] = (aid,)
            vault_arete_ids.add(aid.upper())
            manual_or_claimed.add(idx)
        else:
            note_tags[idx] = (_aid(idx),)

    notes_by_deck = {
        d: frozenset(
            set(direct_notes[d])
            | {n for other, ns in direct_notes.items() if other.startswith(f"{d}::") for n in ns}
        )
        for d in anki_decks
    }
    snap = PruneSnapshot(
        anki_decks=anki_decks,
        filtered_decks=filtered_decks,
        default_nids=notes_by_deck["Default"],
        notes_by_deck=notes_by_deck,
        note_tags=note_tags,
        vault_nids=frozenset(vault_nids),
        vault_arete_ids=frozenset(vault_arete_ids),
        vault_decks=frozenset(vault_decks),
    )
    return snap, manual_or_claimed


def _assert_prune_plan_invariants(
    snap: PruneSnapshot, plan: Any, manual_or_claimed: set[int]
) -> None:
    orphan_nids = {nid for nid, _, _ in plan.orphan_notes}
    assert not (orphan_nids & manual_or_claimed)
    assert not (orphan_nids & snap.default_nids)
    for nid, aid, _deck in plan.orphan_notes:
        assert is_arete_id(aid)
        assert aid in snap.note_tags[nid]

    protected = set(snap.vault_decks) | set(snap.filtered_decks)
    for d in list(protected):
        protected.update(deck_parents(d))
    protected_cf = {d.casefold() for d in protected}

    for d in plan.decks:
        assert not d.casefold().startswith("default")
        assert d.casefold() not in protected_cf
        assert snap.notes_by_deck[d], "empty decks must never be deleted"
        assert snap.notes_by_deck[d] <= orphan_nids, "deleted deck cannot contain any non-orphan"
        for sub in snap.anki_decks:
            if sub.casefold().startswith(f"{d.casefold()}::"):
                assert sub.casefold() not in protected_cf
                assert snap.notes_by_deck[sub], "deleted parent cannot contain an empty subdeck"
        assert not any(p in plan.decks for p in deck_parents(d))


@settings(max_examples=100, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from(
                ["Default", "Default::Sub", "A", "A::B", "A::B::C", "A::D", "X", "X::Y"]
            ),
            st.sampled_from(["manual", "claimed_nid", "claimed_tag", "orphan"]),
        ),
        max_size=12,
    ),
    st.sets(st.sampled_from(["A", "A::B", "A::B::C", "A::D", "X", "X::Y"]), max_size=3),
    st.booleans(),
    st.booleans(),
    st.booleans(),
    st.booleans(),
    st.sampled_from(["false", "true", "match", "stale"]),
)
def test_plan_prune_pure_subtree_and_safety_invariants(
    note_specs, vault_decks, has_queue, complete, has_errors, dry_run, confirm_mode
):
    snap, manual_or_claimed = _build_prune_snapshot(note_specs, vault_decks, has_queue)
    preview = plan_prune_pure(snap, complete=complete, has_errors=has_errors, dry_run=dry_run)
    confirmed: bool | str = {
        "false": False,
        "true": True,
        "match": preview.digest,
        "stale": "0" * 64,
    }[confirm_mode]
    plan = plan_prune_pure(
        snap, complete=complete, has_errors=has_errors, dry_run=dry_run, confirmed=confirmed
    )

    _assert_prune_plan_invariants(snap, plan, manual_or_claimed)

    has_targets = bool(plan.orphan_notes or plan.decks)
    expected_auth = (
        has_targets
        and complete
        and not has_errors
        and not dry_run
        and (confirmed is True or confirmed == plan.digest)
    )
    assert plan.authorized == expected_auth


@settings(max_examples=100, deadline=None)
@given(
    st.lists(
        st.sampled_from(["alpha", "Alpha", "beta gamma", "leech", "Marked", "tag-1"]), max_size=5
    ),
    st.lists(
        st.sampled_from(["alpha", "BETA", "gamma", "leech", "marked", "anki_only"]), max_size=5
    ),
)
def test_tag_change_properties(vault_tags, held_tags):
    add, remove = tag_change(vault_tags, held_tags)
    add_cf = {t.casefold() for t in add}
    rem_cf = {t.casefold() for t in remove}
    assert add_cf.isdisjoint(rem_cf)
    assert rem_cf.isdisjoint(ANKI_OWNED_TAGS)

    after = [t for t in held_tags if t.casefold() not in rem_cf] + list(add)
    after_cf = {t.casefold() for t in after}
    held_owned = {t.casefold() for t in held_tags if t.casefold() in ANKI_OWNED_TAGS}
    wanted_cf = {t.casefold() for t in anki_tags(vault_tags)}
    assert held_owned <= after_cf
    assert (after_cf - ANKI_OWNED_TAGS) == (wanted_cf - ANKI_OWNED_TAGS)
    assert tag_change(vault_tags, after) == ((), ())


def _advance_batch_state(
    chunk: list[CardSpec],
    plan: Any,
    cur_notes: dict[int, HeldNote],
    chunk_assigned: dict[tuple[Path, int], int],
) -> SyncRunState:
    next_claimed = dict(plan.next_state.claimed_nids)
    next_fronts = dict(plan.next_state.claimed_fronts)
    for spec, dec in zip(chunk, plan.decisions, strict=True):
        if dec.action != "create":
            continue
        nid = chunk_assigned[spec.loc]
        next_claimed[nid] = (spec.loc, spec.label)
        fkey = held_first_key(cur_notes[nid])
        if fkey:
            slot = (cur_notes[nid].model.casefold(), spec.deck.casefold(), fkey)
            next_fronts[slot] = (spec.loc, spec.label, nid)
    return SyncRunState(
        claimed_nids=next_claimed,
        claimed_fronts=next_fronts,
        initial_slots=plan.next_state.initial_slots,
    )


@settings(max_examples=80, deadline=None)
@given(_sync_scenario(), st.integers(min_value=1, max_value=3))
def test_plan_sync_multi_batch_threading_preserves_invariants_and_idempotence(scenario, batch_size):
    """Chunking a vault across batches with `SyncRunState` preserves all sync invariants."""
    notes, specs, claims, state = scenario
    cur_notes = dict(notes)
    cur_state = state
    all_decisions = []
    assigned: dict[tuple[Path, int], int] = {}

    for start in range(0, len(specs), batch_size):
        chunk = specs[start : start + batch_size]
        snap = _build_snapshot(cur_notes)
        plan = plan_sync(chunk, claims, snap, cur_state)
        _assert_decision_safety(cur_notes, chunk, claims, snap, plan.decisions)
        cur_notes, chunk_assigned = _apply_plan(cur_notes, plan.decisions)
        assigned.update(chunk_assigned)
        all_decisions.extend(plan.decisions)
        cur_state = _advance_batch_state(chunk, plan, cur_notes, chunk_assigned)

    accepted_nids = [
        assigned[s.loc] for s, d in zip(specs, all_decisions, strict=True) if d.action != "refuse"
    ]
    assert len(accepted_nids) == len(set(accepted_nids))
    _assert_post_state_invariants(notes, cur_notes, specs, all_decisions, assigned)

    accepted_specs = [
        CardSpec.from_fields(
            source_file=spec.loc[0],
            source_index=spec.loc[1],
            arete_id=spec.arete_id,
            raw_nid=str(assigned[spec.loc]),
            model=spec.model,
            deck=spec.deck,
            fields=spec.fields,
            tags=spec.tags,
        )
        for spec, dec in zip(specs, all_decisions, strict=True)
        if dec.action != "refuse"
    ]
    if accepted_specs:
        claims2 = VaultClaims(
            {int(s.raw_nid or "0"): frozenset({s.own_id}) for s in accepted_specs},
            frozenset(s.own_id for s in accepted_specs if s.own_id),
        )
        plan2 = plan_sync(accepted_specs, claims2, _build_snapshot(cur_notes))
        assert all(
            d.action == "update" and d.change is None and d.error is None for d in plan2.decisions
        )


@settings(max_examples=80, deadline=None)
@given(
    st.sampled_from(["Basic", "Cloze", "Basic with Extra"]),
    st.dictionaries(
        st.sampled_from(["Front", "Back", "Text", "Back Extra", "Custom", "id", "deck", "tags"]),
        st.sampled_from(["", "  ", "value", "other"]),
        max_size=5,
    ),
)
def test_vault_schema_parity_between_validator_and_extractor(model, card_dict):
    fields, reason = extract_card_fields(card_dict, model)
    meta: dict[str, Any] = {"arete": True, "deck": "D", "model": model, "cards": [card_dict]}
    assert classify_frontmatter(meta) == "valid"
    res = validate_meta(meta)
    # Whenever `extract_card_fields` rejects a card, `validate_meta` must reject it too.
    if fields is None:
        assert reason is not None
        assert not res.ok
