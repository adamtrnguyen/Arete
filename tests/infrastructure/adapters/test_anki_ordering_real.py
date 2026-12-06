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
            assert c2.due == 1000
            assert c0.due == 1001
            assert c1.due == 1002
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
            assert c0.due == 1000 and c1.due == 1001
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
            assert col.get_card(cids[2]).due == 1000
            assert col.get_card(cids[1]).due == 1001
            assert col.get_card(cids[0]).due == 1002
        finally:
            col.close()
