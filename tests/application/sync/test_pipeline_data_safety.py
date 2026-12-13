"""The sync pipeline must never lose a note, a card, or its review history.

Each test drives the real `run_pipeline` with an in-memory Anki that stands in for the
run's NoteSync (`tests/fakes/pipeline.py`) and for the bridge prune reads. The fake
mirrors the direct backend's prune view (`get_notes_in_deck` -> set[int]).
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, cast

import pytest

from arete.application.config import AppConfig
from arete.application.sync.parser import MarkdownParser
from arete.application.sync.pipeline import run_pipeline
from arete.application.sync.vault_service import VaultService
from arete.domain.interfaces import AnkiBridge
from arete.domain.models import UpdateItem
from arete.infrastructure.persistence.cache import ContentCache
from tests.fakes.pipeline import note_sync_factory_for

LOG = logging.getLogger("test-data-safety")


class FakeAnki:
    def __init__(self) -> None:
        """Start empty and succeeding; set `fail` to make every sync_notes call fail."""
        self.notes: dict[int, str] = {}  # nid -> deck
        self.tags: dict[int, list[str]] = {}
        self.sent: list[tuple[str, int]] = []
        self.fail = False
        self.dry_run = False  # set by the pipeline's NoteSync(...) for the run
        self._next = 1000

    async def prefetch(self, nids, models):
        """The run's one read of every vault note; nothing to do in memory."""

    async def sync_notes(self, batch):
        out = []
        for wi in batch:
            note = wi.note
            self.sent.append((wi.source_file.name, wi.source_index))
            if self.dry_run:
                out.append(UpdateItem(wi.source_file, wi.source_index, note.nid, None, True))
                continue
            if self.fail:
                out.append(
                    UpdateItem(
                        source_file=wi.source_file,
                        source_index=wi.source_index,
                        new_nid=None,
                        new_cid=None,
                        ok=False,
                        error="anki unavailable",
                        note=note,
                    )
                )
                continue
            nid = int(note.nid) if note.nid and int(note.nid) in self.notes else None
            if nid is None and note.arete_id:  # the sync finds a card's note by its Arete id
                nid = next((n for n, tags in self.tags.items() if note.arete_id in tags), None)
            if nid is None:
                self._next += 1
                nid = self._next
            self.notes[nid] = note.deck
            self.tags[nid] = list(note.tags)
            out.append(
                UpdateItem(
                    source_file=wi.source_file,
                    source_index=wi.source_index,
                    new_nid=str(nid),
                    new_cid=str(nid),
                    ok=True,
                    note=note,
                )
            )
        return out

    async def get_deck_names(self):
        return sorted(set(self.notes.values()) | {"Default"})

    async def get_filtered_deck_names(self):
        return set()

    async def get_notes_in_deck(self, deck):
        return {nid for nid, d in self.notes.items() if d == deck}

    async def get_note_tags(self, nids):
        return {n: self.tags.get(n, []) for n in nids if n in self.notes}

    async def delete_notes(self, ids):
        for i in ids:
            self.notes.pop(i, None)
        return True

    async def delete_decks(self, names):
        return True


# Well-formed Arete ids (`arete_` + 26 ULID characters): prune acts only on these.
ID_A1, ID_A2, ID_B1 = (f"arete_{n:026d}" for n in (1, 2, 3))


def card(cid: str, front: str = "q", back: str = "a") -> str:
    return f"- id: {cid}\n  Front: {front}\n  Back: {back}\n"


def note_file(*cards: str, deck: str = "D") -> str:
    return f"---\narete: true\ndeck: {deck}\ncards:\n{''.join(cards)}---\n"


def edit(path: Path, card_id: str) -> None:
    """Change one card's Back by a different number of bytes, as a real edit does."""
    text = path.read_text()
    head, tail = text.split(f"id: {card_id}\n", 1)
    path.write_text(head + f"id: {card_id}\n" + tail.replace("Back: a\n", "Back: a edited\n", 1))


def sync(root: Path, anki: FakeAnki, cache: ContentCache, **overrides) -> None:
    fields: dict[str, Any] = {
        "root_input": root,
        "vault_root": root,
        "anki_media_dir": root / "media",
        "dry_run": False,
        "workers": 1,
        "queue_size": 10,
        "prune": False,
        "force": True,
    }
    fields.update(overrides)
    config = AppConfig.model_construct(**fields)
    vault = VaultService(root, cache, ignore_cache=False)
    parser = MarkdownParser(root, root / "media", ignore_cache=False, logger=LOG)
    bridge = cast(AnkiBridge, anki)
    # Confirmed, so a prune test proves what prune keeps, not that it was never asked.
    asyncio.run(
        run_pipeline(
            config,
            LOG,
            vault,
            parser,
            bridge,
            cache,
            confirm_prune=True,
            note_sync_factory=note_sync_factory_for(anki),
        )
    )


@pytest.fixture
def vault(tmp_path):
    root = (tmp_path / "vault").resolve()
    root.mkdir()
    return root, ContentCache(tmp_path / "cache.db"), FakeAnki()


def test_prune_keeps_notes_created_in_the_same_run(vault):
    """A card created in this run is inventoried with its new nid, so prune keeps it."""
    root, cache, anki = vault
    (root / "a.md").write_text(note_file(card(ID_A1)))
    sync(root, anki, cache, prune=True)
    assert len(anki.notes) == 1


def test_prune_keeps_the_note_of_a_card_that_fails_validation(vault):
    """Emptying a Back skips the card; its existing note must survive a prune."""
    root, cache, anki = vault
    (root / "a.md").write_text(note_file(card(ID_A1), card(ID_A2, back="answer two")))
    sync(root, anki, cache)
    assert len(anki.notes) == 2

    text = (root / "a.md").read_text().replace("Back: answer two", "Back: ''")
    (root / "a.md").write_text(text)
    sync(root, anki, cache, prune=True)
    assert len(anki.notes) == 2


def test_two_cards_in_one_file_with_one_id_are_refused(vault):
    """An id differing only in case is the same Anki tag, so it is the same id."""
    root, cache, anki = vault
    lower = "01jabcdefghjkmnpqrstvwxyz0"
    (root / "a.md").write_text(
        note_file(card(f"arete_{lower}"), card(f"arete_{lower.upper()}", front="other"))
    )
    (root / "b.md").write_text(note_file(card(ID_B1)))
    sync(root, anki, cache)
    assert anki.sent == [("b.md", 1)]


def test_prune_refuses_while_a_file_cannot_be_read(vault):
    """A YAML error hides a file's note ids, so nothing can be proven orphaned."""
    root, cache, anki = vault
    (root / "a.md").write_text(note_file(card(ID_A1)))
    (root / "b.md").write_text(note_file(card(ID_B1)))
    sync(root, anki, cache)
    assert len(anki.notes) == 2

    broken = (root / "b.md").read_text().replace("deck: D", "deck: D\ndeck: E")
    (root / "b.md").write_text(broken)
    sync(root, anki, cache, prune=True)
    assert len(anki.notes) == 2


def test_a_failed_sync_is_retried_next_run(vault):
    """A card is cached only once its sync succeeded, so a failed card is sent again next run."""
    root, cache, anki = vault
    (root / "a.md").write_text(note_file(card("arete_A1"), card("arete_A2")))
    anki.fail = True
    sync(root, anki, cache)
    anki.fail = False
    # an edit to card 2 makes the file fresh, so the per-card hash decides what is sent
    edit(root / "a.md", "arete_A2")
    sync(root, anki, cache)
    assert len(anki.notes) == 2


def test_a_dry_run_leaves_every_card_pending(vault):
    """--dry-run filled the hash cache, so the next real run skipped the previewed cards."""
    root, cache, anki = vault
    (root / "a.md").write_text(note_file(card("arete_A1"), card("arete_A2")))
    sync(root, anki, cache, dry_run=True)
    assert anki.notes == {}
    edit(root / "a.md", "arete_A2")
    sync(root, anki, cache)
    assert len(anki.notes) == 2


def test_write_back_matches_the_card_by_id_not_position(vault):
    """A card inserted above during a sync must not receive the other card's nid."""
    import yaml

    from arete.domain.models import AnkiNote

    root, cache, _ = vault
    path = root / "a.md"
    # parsed while arete_A was card #1 ...
    note = AnkiNote(
        model="Basic",
        deck="D",
        fields={},
        tags=[],
        source_file=path,
        source_index=1,
        arete_id="arete_A",
    )
    # ... then the user inserted a card at the top before the write-back ran
    path.write_text(note_file(card("arete_NEW"), card("arete_A")))
    VaultService(root, cache).apply_updates(
        [
            UpdateItem(
                source_file=path, source_index=1, new_nid="555", new_cid="556", ok=True, note=note
            )
        ]
    )
    cards = yaml.safe_load(path.read_text().split("---")[1])["cards"]
    by_id = {c["id"]: c for c in cards}
    assert str(by_id["arete_A"]["anki"]["nid"]) == "555"
    assert "anki" not in by_id["arete_NEW"]


def test_an_unchanged_vault_is_compared_every_sync_and_creates_nothing(vault):
    """Every card of an unchanged vault reaches the sync, so an Anki edit is overwritten."""
    root, cache, anki = vault
    (root / "a.md").write_text(note_file(card("arete_A1"), card("arete_A2")))
    sync(root, anki, cache)
    notes = dict(anki.notes)
    sync(root, anki, cache, force=False)
    sync(root, anki, cache, force=False)
    assert anki.sent == [("a.md", 1), ("a.md", 2)] * 3
    assert anki.notes == notes


def test_a_card_tag_edit_reaches_anki(vault):
    """Card-level tags are in the content hash, so a tag edit is sent."""
    root, cache, anki = vault
    (root / "a.md").write_text(note_file(card("arete_A1")))
    sync(root, anki, cache)
    text = (root / "a.md").read_text().replace("  Back: a\n", "  Back: a\n  tags: [newtag]\n", 1)
    (root / "a.md").write_text(text)
    before = len(anki.sent)
    sync(root, anki, cache)
    assert len(anki.sent) == before + 1


def test_an_empty_card_deck_falls_back_to_the_file_deck(tmp_path):
    """`deck: ''` on a card takes the file's deck, not Default."""
    from arete.application.utils.text import parse_frontmatter

    md = tmp_path / "a.md"
    md.write_text(
        "---\ndeck: Physics\ncards:\n- id: arete_A\n  deck: ''\n  Front: q\n  Back: a\n---\n"
    )
    meta, _ = parse_frontmatter(md.read_text())
    parser = MarkdownParser(tmp_path, tmp_path / "media", ignore_cache=True, logger=LOG)
    notes, _, _ = parser.parse_file(md, meta, ContentCache(tmp_path / "c.db"))
    assert notes[0].deck == "Physics"


@pytest.mark.asyncio
async def test_cross_batch_duplicate_front_pre_reserved_by_existing_nid(tmp_path):
    """A new card in batch 1 is refused if an existing nid card in batch 2 owns the same front."""
    from arete.application.sync.note_sync import NoteSync
    from arete.application.sync.pipeline import vault_claims
    from arete.application.utils.text import parse_frontmatter
    from tests.fakes.note_store import FakeNoteStore

    store = FakeNoteStore()
    existing_nid = store.add(
        model="Basic",
        deck="Math",
        fields={"Front": "OldQ", "Back": "OldA"},
        tags=[ID_A2],
    )
    new_md = tmp_path / "a_new.md"
    existing_md = tmp_path / "b_existing.md"
    new_md.write_text(
        f"---\narete: true\ndeck: Math\ncards:\n  - id: {ID_A1}\n    Front: SameQ\n    Back: A1\n---\n"
    )
    existing_md.write_text(
        f"---\narete: true\ndeck: Math\ncards:\n  - id: {ID_A2}\n"
        f"    Front: SameQ\n    Back: A2\n    anki:\n      nid: {existing_nid}\n---\n"
    )
    parser = MarkdownParser(tmp_path, tmp_path / "media", ignore_cache=True, logger=LOG)
    cache = ContentCache(tmp_path / "c.db")
    meta_new, _ = parse_frontmatter(new_md.read_text())
    meta_existing, _ = parse_frontmatter(existing_md.read_text())
    compatible = [(new_md, meta_new, True), (existing_md, meta_existing, True)]
    notes_new, _, _ = parser.parse_file(new_md, meta_new, cache)
    notes_existing, _, _ = parser.parse_file(existing_md, meta_existing, cache)
    from arete.domain.models import WorkItem

    parsed = [
        WorkItem(note=notes_new[0], source_file=new_md, source_index=1),
        WorkItem(note=notes_existing[0], source_file=existing_md, source_index=1),
    ]
    claims = vault_claims(compatible, parser, parsed_items=parsed)
    ns = NoteSync(store, claims=claims)

    [res] = await ns.sync_notes([parsed[0]])
    assert not res.ok
    assert "duplicate first field" in (res.error or "")
    assert "b_existing.md #1" in (res.error or "")


@pytest.mark.asyncio
async def test_vault_claims_matches_wikilink_fronts_and_null_models(tmp_path):
    """Wikilinks and explicit `model: null` in YAML resolve identically in vault_claims and parser."""
    from arete.application.sync.note_sync import NoteSync
    from arete.application.sync.pipeline import vault_claims, vault_models
    from arete.application.utils.text import parse_frontmatter
    from arete.domain.models import WorkItem
    from tests.fakes.note_store import FakeNoteStore

    store = FakeNoteStore()
    existing_nid = store.add(
        model="Basic",
        deck="Math",
        fields={"Front": "OldQ", "Back": "OldA"},
        tags=[ID_A2],
    )
    new_md = tmp_path / "a_new.md"
    existing_md = tmp_path / "b_existing.md"
    new_md.write_text(
        f"---\narete: true\ndeck: Math\nmodel:\ncards:\n"
        f"  - id: {ID_A1}\n    model:\n    Front: See [[Linear Algebra|LA]]\n    Back: A1\n---\n"
    )
    existing_md.write_text(
        f"---\narete: true\ndeck: Math\nmodel:\ncards:\n"
        f"  - id: {ID_A2}\n    model:\n    Front: See [[Linear Algebra|LA]]\n    Back: A2\n"
        f"    anki:\n      nid: {existing_nid}\n---\n"
    )
    parser = MarkdownParser(tmp_path, tmp_path / "media", ignore_cache=True, logger=LOG)
    cache = ContentCache(tmp_path / "c.db")
    meta_new, _ = parse_frontmatter(new_md.read_text())
    meta_existing, _ = parse_frontmatter(existing_md.read_text())
    compatible = [(new_md, meta_new, True), (existing_md, meta_existing, True)]

    assert vault_models(compatible) == {"Basic"}
    notes_new, _, _ = parser.parse_file(new_md, meta_new, cache)
    notes_existing, _, _ = parser.parse_file(existing_md, meta_existing, cache)
    assert notes_new[0].model == "Basic"
    parsed = [
        WorkItem(note=notes_new[0], source_file=new_md, source_index=1),
        WorkItem(note=notes_existing[0], source_file=existing_md, source_index=1),
    ]
    claims = vault_claims(compatible, parser, parsed_items=parsed)

    ns = NoteSync(store, claims=claims)
    [res] = await ns.sync_notes([parsed[0]])
    assert not res.ok
    assert "duplicate first field" in (res.error or "")
    assert "b_existing.md #1" in (res.error or "")


def test_vault_claims_reads_parsed_notes_without_rerendering_and_skips_duplicate_nids(tmp_path):
    """Single-pass parsing supplies rendered fronts to `vault_claims`; duplicate NIDs are dropped."""
    from arete.application.sync.pipeline import vault_claims
    from arete.application.utils.text import parse_frontmatter
    from arete.domain.models import WorkItem

    md = tmp_path / "warm.md"
    md.write_text(
        f"---\narete: true\ndeck: Math\nmodel: Basic\ncards:\n"
        f"  - id: {ID_A1}\n    Front: Cached Q\n    Back: A\n    anki:\n      nid: 100\n---\n"
    )
    dup_md = tmp_path / "dup.md"
    dup_md.write_text(
        f"---\narete: true\ndeck: Math\nmodel: Basic\ncards:\n"
        f"  - id: {ID_A2}\n    Front: Same Q\n    Back: A1\n    anki:\n      nid: 200\n"
        f"  - id: arete_01J000000000000000000000A3\n    Front: Same Q\n    Back: A2\n    anki:\n      nid: 200\n---\n"
    )
    parser = MarkdownParser(tmp_path, tmp_path / "media", ignore_cache=False, logger=LOG)
    cache = ContentCache(tmp_path / "c.db")
    meta_warm, _ = parse_frontmatter(md.read_text())
    meta_dup, _ = parse_frontmatter(dup_md.read_text())
    notes_warm, _, _ = parser.parse_file(md, meta_warm, cache, is_fresh=True)
    notes_dup, _, _ = parser.parse_file(dup_md, meta_dup, cache, is_fresh=True)
    parsed = [
        *(WorkItem(note=n, source_file=md, source_index=n.source_index) for n in notes_warm),
        *(WorkItem(note=n, source_file=dup_md, source_index=n.source_index) for n in notes_dup),
    ]
    claims = vault_claims(
        [(md, meta_warm, False), (dup_md, meta_dup, True)], parser, parsed_items=parsed
    )

    assert any(entries[0][1] == 100 for entries in claims.nid_fronts.values())
    assert not any(e[1] == 200 for entries in claims.nid_fronts.values() for e in entries)
