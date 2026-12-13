"""Model conformance on isolated real collections, through both production adapters."""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule, run_state_machine_as_test

from arete.application.sync.vault_service import VaultService
from arete.domain.reconciliation import allow_field_write, allow_queue_card, choose_tagged
from tests.e2e.sync_harness import edit_vault, make_backend, run_sync, sync_config
from tests.verification.model import Inventory, field_write_valid, reconcile, select_queue_cards


@given(st.dictionaries(st.integers(min_value=1), st.tuples(st.booleans(), st.booleans())))
def test_tag_order(rows):
    tagged = set(rows)
    blocked = {n for n, (free, _) in rows.items() if not free}
    matching = {n for n, (_, same) in rows.items() if same}
    expected = reconcile(tagged, blocked, matching)
    for order in (list(rows), reversed(rows)):
        best = 0
        for n in order:
            best = choose_tagged(best, best in matching, n, n not in blocked, n in matching)
        assert best == (expected or 0)


@given(
    st.lists(st.sampled_from(["Front", "Back", "Back Extra", "Hint"]), min_size=1, unique=True),
    st.lists(
        st.sampled_from(["Front", "front", "Back", "Back Extra", "Frnot", "Bcack", "Extra"]),
        max_size=6,
    ),
)
def test_field_write_matches_model(model_fields, user_fields):
    folded = {f.casefold() for f in model_fields}
    matched = sum(1 for f in user_fields if f.casefold() in folded)
    unknown = sum(1 for f in user_fields if f.casefold() not in folded)
    first_mapped = any(f.casefold() == model_fields[0].casefold() for f in user_fields)
    assert allow_field_write(matched, unknown, first_mapped) == field_write_valid(
        tuple(model_fields), user_fields
    )


@given(
    st.lists(
        st.tuples(
            st.integers(min_value=1, max_value=100),
            st.sampled_from(["Math", "Math::Algebra", "Outside", "Physics"]),
        ),
        unique_by=lambda item: item[0],
        max_size=12,
    ),
    st.sampled_from([None, "Math", "Physics"]),
    st.booleans(),
    st.integers(min_value=0, max_value=8),
)
def test_queue_selection_matches_model(cards, scope_deck, cross_deck, max_cards):
    isolated = scope_deck is not None and not cross_deck
    selected: list[int] = []
    for cid, deck in cards:
        in_scope = not isolated or (
            scope_deck is not None and (deck == scope_deck or deck.startswith(f"{scope_deck}::"))
        )
        if allow_queue_card(isolated, in_scope, len(selected), max_cards):
            selected.append(cid)
    assert selected == select_queue_cards(
        cards, scope_deck=scope_deck, cross_deck=cross_deck, max_cards=max_cards
    )


def tag(i):
    return f"arete_01J{i:023d}"


class SyncMachine(RuleBasedStateMachine):
    """Each run has a private vault, cache, media directory and collection."""

    def __init__(self, backend):
        """Seed three managed notes and two protected controls."""
        super().__init__()
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = self.root / "vault"
        self.folder = self.vault / "section"
        self.folder.mkdir(parents=True)
        self.path = self.folder / "cards.md"
        self.db = make_backend(backend, self.root)
        self.ids = {
            i: self.db.add_note("Basic", "Lab", {"Front": f"old-{i}", "Back": "a"}, [tag(i)])
            for i in range(3)
        }
        self.manual = self.db.add_note("Basic", "Lab", {"Front": "manual"}, [])
        self.default = self.db.add_note("Basic", "Default", {"Front": "protected"}, [tag(9)])
        self.approval = None
        self.digest = None
        self.claims = {0, 1}
        self.revision = 0
        self.next_id = 10

    def teardown(self):
        self.db.close()
        self.tmp.cleanup()

    def write(self, fault):
        self.revision += 1
        cards = []
        for i in sorted(self.claims):
            nid = self.ids.get(i)
            if fault == "swap" and i < 2:
                nid = self.ids[1 - i]
            if fault == "copy" and i == 1:
                nid = self.ids[0]
            link = "" if nid is None or fault == "detach" else f"  anki:\n    nid: '{nid}'\n"
            front = (
                f"rev-{self.revision}-same"
                if (fault == "dupfront" and i < 2)
                else f"rev-{self.revision}-{i}"
            )
            cards.append(f"- id: {tag(i)}\n  Front: {front}\n  Back: a\n{link}")
        body = "".join(cards) or "  []\n"
        if fault == "shape":
            body = f"  id: {tag(0)}\n"
        text = f"---\narete: true\ndeck: Lab\ncards:\n{body}---\n"
        if self.path.exists():
            edit_vault(self.path, lambda _: text)
        else:
            self.path.write_text(text)

    @rule()
    def create_then_retry(self):
        """Drop the written links and edit the fronts before retrying."""
        self.claims.add(self.next_id)
        self.next_id += 1
        self.step("normal", False, False)
        self.step("detach", False, False)

    @rule(i=st.integers(0, 2))
    def toggle(self, i):
        if i in self.ids:
            self.claims.symmetric_difference_update({i})

    @rule()
    def preview(self):
        self.step("normal", False, False)

    @rule()
    def confirm(self):
        self.step("normal", True, False)

    @rule()
    def concurrent_edit_then_sync(self):
        """Mutate the vault during record_synced and confirm the next ordinary sync catches up."""
        if not self.claims:
            return
        self.write("normal")
        self.revision += 1
        next_rev = self.revision
        real_record = VaultService.record_synced

        def mutate(vault, paths):
            edit_vault(self.path, lambda s: s.replace("Back: a", f"Back: mid-{next_rev}"))
            return real_record(vault, paths)

        cfg = sync_config(self.root, self.vault, self.db, prune=False, dry_run=False)
        with patch.object(VaultService, "record_synced", mutate):
            stats1, _ = asyncio.run(run_sync(self.db, cfg))
        assert stats1.total_errors == 0
        stats2, _ = asyncio.run(run_sync(self.db, cfg))
        assert stats2.total_errors == 0
        by_id = {n.nid: n for n in self.db.notes()}
        for i in self.claims:
            if i in self.ids:
                assert f"mid-{next_rev}" in by_id[self.ids[i]].fields["Back"]

    @rule(
        fault=st.sampled_from(["folder", "shape", "swap", "copy", "dupfront", "detach", "normal"]),
        confirm=st.booleans(),
        dry=st.booleans(),
    )
    def vary(self, fault, confirm, dry):
        self.step(fault, confirm, dry)

    def _record_created(self, before, after) -> set[int]:
        before_ids = {n.nid for n in before}
        created: set[int] = set()
        for i in self.claims - self.ids.keys():
            [new] = [n.nid for n in after if tag(i) in n.tags]
            assert new not in before_ids
            created.add(new)
            self.ids[i] = new
        return created

    def _check_outcome(self, stats, inventory, after, *, complete, conflict, dry) -> None:
        report = stats.prune
        assert report is not None
        if not complete:
            assert report.status == "refused"
            return
        if conflict:
            assert stats.total_errors > 0
            return
        assert stats.total_errors == 0
        assert {n.nid for n in report.notes} == inventory.plan
        if not dry:
            by_id = {n.nid: n for n in after}
            for i in self.claims:
                assert f"rev-{self.revision}-{i}" in by_id[self.ids[i]].fields["Front"]
        if report.status == "unconfirmed":
            self.approval = inventory.plan
            self.digest = report.to_dict()["plan_digest"]

    def step(self, fault, confirm, dry):
        if fault in {"swap", "copy", "dupfront"} and not {0, 1} <= self.claims:
            fault = "normal"
        self.write(fault)
        inventory = Inventory(
            frozenset(self.ids.values()) | {self.default},
            frozenset({self.default}),
            frozenset(self.ids[i] for i in self.claims if i in self.ids),
        )
        complete = fault not in {"folder", "shape"}
        conflict = fault in {"swap", "copy", "dupfront"}
        intended = self.approval if confirm else None
        expected = inventory.applied(intended, complete=complete, dry=dry, errors=conflict)
        before = self.db.notes()
        cfg = sync_config(self.root, self.vault, self.db, prune=True, dry_run=dry)
        real_scan = os.scandir

        def scan(path):
            if fault == "folder" and str(path) == str(self.folder.resolve()):
                raise PermissionError("simulated unreadable directory")
            return real_scan(path)

        with patch.object(os, "scandir", scan):
            stats, _ = asyncio.run(
                run_sync(
                    self.db, cfg, confirm_prune=self.digest if confirm and self.digest else False
                )
            )
        after = self.db.notes()
        created = self._record_created(before, after)
        assert {n.nid for n in after} == ({n.nid for n in before} - expected) | created
        if dry or not complete:
            assert before == after
        if fault == "dupfront":
            by_id = {n.nid: n for n in after}
            assert len({by_id[self.ids[i]].fields["Front"] for i in (0, 1)}) == 2
        self._check_outcome(stats, inventory, after, complete=complete, conflict=conflict, dry=dry)
        self.ids = {i: n for i, n in self.ids.items() if n not in expected}


@pytest.mark.parametrize("backend", ["direct", "addon"])
def test_state_machine(backend):
    run_state_machine_as_test(
        lambda: SyncMachine(backend),
        settings=settings(max_examples=12, stateful_step_count=7, deadline=None),
    )


@pytest.mark.parametrize("backend", ["direct", "addon"])
def test_regression_trace(backend):
    m = SyncMachine(backend)
    try:
        m.create_then_retry()
        m.concurrent_edit_then_sync()
        m.preview()
        for fault in ("swap", "copy", "dupfront", "shape", "folder"):
            m.step(fault, True, False)
        m.toggle(1)
        m.confirm()  # changed plan
        m.preview()
        m.step("detach", True, True)
        m.confirm()  # exact plan
        m.confirm()  # retry
    finally:
        m.teardown()


def _normalized_notes(db) -> list[tuple[str, dict[str, str], tuple[str, ...], tuple[str, ...]]]:
    """Compare Anki state across backends ignoring assigned note/card ids and source path prefix."""
    out = []
    for n in db.notes():
        fields = {k: v for k, v in n.fields.items() if k != "_obsidian_source"}
        tags = tuple(sorted(n.tags))
        decks = tuple(c.home_deck for c in n.cards)
        out.append((n.model, fields, tags, decks))
    return sorted(out, key=lambda item: (item[2], item[1].get("Front", ""), item[0]))


@settings(max_examples=8, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from(["normal", "swap", "copy", "dupfront", "detach", "shape", "folder"]),
            st.booleans(),
            st.booleans(),
            st.sampled_from([None, 0, 1, 2]),
        ),
        min_size=2,
        max_size=6,
    )
)
def test_randomized_direct_addon_equivalence(actions):
    """Invariant 3: direct and addon produce identical Anki states for randomized fault traces."""
    direct = SyncMachine("direct")
    addon = SyncMachine("addon")
    try:
        for fault, confirm, dry, toggle_idx in actions:
            if toggle_idx is not None:
                direct.toggle(toggle_idx)
                addon.toggle(toggle_idx)
            direct.step(fault, confirm, dry)
            addon.step(fault, confirm, dry)
            assert _normalized_notes(direct.db) == _normalized_notes(addon.db)
    finally:
        direct.teardown()
        addon.teardown()
