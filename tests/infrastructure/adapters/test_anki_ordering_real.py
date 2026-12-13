"""Real-collection tests for AnkiDirectAdapter filtered-deck topological ordering."""

from pathlib import Path

import pytest
from anki.collection import Collection

from arete.infrastructure.adapters.anki_direct import AnkiDirectAdapter
from tests.e2e.conftest import PROFILE, make_anki_base


class TestAnkiOrderingReal:
    @pytest.fixture
    def anki_base(self, tmp_path: Path) -> Path:
        return make_anki_base(tmp_path / "anki")

    @pytest.fixture
    def setup_anki_data(self, anki_base: Path):
        """Prepare 3 notes/cards and close the collection so the adapter can open it."""
        col_path = anki_base / PROFILE / "collection.anki2"
        col = Collection(str(col_path))
        try:
            model = col.models.by_name("Basic")
            assert model is not None
            deck = col.decks.id("Default")
            assert deck is not None

            cids = []
            for i in range(3):
                note = col.new_note(model)
                note.fields[0] = f"Front {i}"
                note.fields[1] = f"Back {i}"
                note.tags = [f"arete_{i}"]
                col.add_note(note, deck)
                cids.append(col.find_cards(f"nid:{note.id}")[0])
        finally:
            col.close()

        return col_path, cids

    @pytest.fixture
    def adapter(self, anki_base: Path) -> AnkiDirectAdapter:
        return AnkiDirectAdapter(anki_base=anki_base)

    @pytest.mark.asyncio
    async def test_create_topo_deck_ordering(self, setup_anki_data, adapter: AnkiDirectAdapter):
        col_path, cids = setup_anki_data
        target_order_cids = [cids[2], cids[0], cids[1]]

        success = await adapter.create_topo_deck("Target Queue", target_order_cids, reschedule=True)
        assert success is True

        col = Collection(str(col_path))
        try:
            did = col.decks.id("Target Queue")
            assert did is not None
            deck_conf = col.decks.get(did)
            assert deck_conf is not None
            assert deck_conf["dyn"] == 1
            assert deck_conf["resched"]

            c2 = col.get_card(cids[2])
            c0 = col.get_card(cids[0])
            c1 = col.get_card(cids[1])

            assert c2.did == did and c0.did == did and c1.did == did
            assert c2.due == -200_000
            assert c0.due == -199_999
            assert c1.due == -199_998
        finally:
            col.close()

    @pytest.mark.asyncio
    async def test_rebuild_empties_stale_cards(self, setup_anki_data, adapter: AnkiDirectAdapter):
        """Rebuilding a filtered deck should empty stale cards first."""
        col_path, cids = setup_anki_data

        assert await adapter.create_topo_deck("Queue", cids, reschedule=True) is True
        assert await adapter.create_topo_deck("Queue", cids[:2], reschedule=True) is True

        col = Collection(str(col_path))
        try:
            did = col.decks.id("Queue", create=False)
            assert did is not None

            c0 = col.get_card(cids[0])
            c1 = col.get_card(cids[1])
            c2 = col.get_card(cids[2])

            assert c0.did == did and c1.did == did
            assert c2.did != did, "Stale card should have been returned to home deck"
            assert c0.due == -200_000 and c1.due == -199_999
        finally:
            col.close()

    @pytest.mark.asyncio
    async def test_rebuild_reorders_existing_deck(
        self, setup_anki_data, adapter: AnkiDirectAdapter
    ):
        """Rebuilding with a different order should update due values."""
        col_path, cids = setup_anki_data

        await adapter.create_topo_deck("Queue", cids)
        assert await adapter.create_topo_deck("Queue", list(reversed(cids))) is True

        col = Collection(str(col_path))
        try:
            assert col.get_card(cids[2]).due == -200_000
            assert col.get_card(cids[1]).due == -199_999
            assert col.get_card(cids[0]).due == -199_998
        finally:
            col.close()

    @pytest.mark.asyncio
    async def test_review_cards_remain_studyable_in_young_collection_and_restore_on_empty(
        self, setup_anki_data, adapter: AnkiDirectAdapter
    ):
        """Review cards in a collection < 1000 days old stay studyable and keep original due."""
        col_path, cids = setup_anki_data
        col = Collection(str(col_path))
        try:
            col.crt -= 100 * 86400
            for cid, orig_due in zip(cids, (50, 80, 100), strict=True):
                c = col.get_card(cid)
                c.type, c.queue, c.due, c.ivl = 2, 2, orig_due, 10
                col.update_card(c)
        finally:
            col.close()

        wanted = [cids[2], cids[0], cids[1]]
        assert await adapter.create_topo_deck("Review Queue", wanted, reschedule=True) is True

        col = Collection(str(col_path))
        try:
            did = col.decks.id("Review Queue", create=False)
            assert did is not None
            col.decks.select(did)
            assert col.sched.counts() == (0, 0, 3)
            queued = [item.card.id for item in col.sched.get_queued_cards(fetch_limit=10).cards]
            assert queued == wanted

            col.sched.empty_filtered_deck(did)
            assert [col.get_card(cid).due for cid in cids] == [50, 80, 100]
        finally:
            col.close()

    @pytest.mark.asyncio
    async def test_day_zero_due_card_is_not_corrupted_on_empty(
        self, setup_anki_data, adapter: AnkiDirectAdapter
    ):
        """A review card with due=0 (odue=0 after rebuild) keeps due=0 when emptied."""
        col_path, cids = setup_anki_data
        col = Collection(str(col_path))
        try:
            c = col.get_card(cids[0])
            c.type, c.queue, c.due, c.ivl = 2, 2, 0, 5
            col.update_card(c)
        finally:
            col.close()

        assert await adapter.create_topo_deck("Day0 Queue", [cids[0]], reschedule=True) is True

        col = Collection(str(col_path))
        try:
            did = col.decks.id("Day0 Queue", create=False)
            assert did is not None
            col.decks.select(did)
            assert col.sched.counts() == (0, 0, 1)
            col.sched.empty_filtered_deck(did)
            assert col.get_card(cids[0]).due == 0
        finally:
            col.close()

    @pytest.mark.asyncio
    async def test_create_topo_deck_handles_over_1000_cids(
        self, setup_anki_data, adapter: AnkiDirectAdapter
    ):
        """Passing > 1000 CIDs must not hit SQLite SQLITE_MAX_EXPR_DEPTH."""
        _, cids = setup_anki_data
        many_cids = list(cids) + [900_000_000 + i for i in range(1050)]
        assert await adapter.create_topo_deck("Large Queue", many_cids, reschedule=False) is True
