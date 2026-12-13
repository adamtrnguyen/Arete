import asyncio
import logging
from pathlib import Path
from typing import Any, cast

import pytest

from arete.application.config import AppConfig
from arete.application.sync.parser import MarkdownParser
from arete.application.sync.pipeline import run_pipeline
from arete.application.sync.vault_service import VaultService
from arete.domain.constants import CONSUMER_BATCH_SIZE
from arete.domain.models import AddonOutdated, AnkiNote
from arete.domain.vault import ScannedFile
from arete.infrastructure.persistence.cache import ContentCache
from tests.fakes.pipeline import (
    FakePipelineBridge,
    FakePipelineCache,
    FakePipelineParser,
    FakePipelineVault,
    note_sync_factory_for,
)

LOG = logging.getLogger("test-pipeline-failures")


@pytest.fixture
def config():
    return AppConfig(vault_root=Path("/v"), anki_media_dir=Path("/m"), root_input=Path("/v"))


def _single_note(index: int = 1) -> AnkiNote:
    return AnkiNote(
        model="Basic",
        deck="Default",
        fields={"Front": f"F{index}", "Back": f"B{index}"},
        tags=[],
        source_file=Path("/v/test.md"),
        source_index=index,
        content_hash=f"h{index}",
    )


def _single_file_vault() -> FakePipelineVault:
    return FakePipelineVault([ScannedFile(path=Path("/v/test.md"), meta={}, is_fresh=True)])


@pytest.mark.asyncio
async def test_pipeline_producer_error(config, caplog):
    vault = _single_file_vault()
    parser = FakePipelineParser(error=Exception("Parser Boom"))
    bridge = FakePipelineBridge()
    cache = FakePipelineCache()

    with caplog.at_level(logging.ERROR, logger=LOG.name):
        stats = await run_pipeline(
            config,
            LOG,
            cast(Any, vault),
            cast(Any, parser),
            cast(Any, bridge),
            cast(Any, cache),
            note_sync_factory=note_sync_factory_for(bridge),
        )

    assert stats.total_errors >= 1
    assert any("Parser Boom" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_pipeline_consumer_error(config, caplog):
    vault = _single_file_vault()
    parser = FakePipelineParser([_single_note()], inventory=[{"nid": None, "deck": "Default"}])
    bridge = FakePipelineBridge(error=Exception("Bridge Boom"))
    cache = FakePipelineCache()

    with caplog.at_level(logging.ERROR, logger=LOG.name):
        stats = await run_pipeline(
            config,
            LOG,
            cast(Any, vault),
            cast(Any, parser),
            cast(Any, bridge),
            cast(Any, cache),
            note_sync_factory=note_sync_factory_for(bridge),
        )

    assert len(bridge.sync_batches) == 1
    assert stats.total_errors >= 1
    assert any("Bridge Boom" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_pipeline_records_unreadable_files_as_errors_and_runs_prune_at_zero_compatible(
    tmp_path,
):
    """Unreadable Arete files fail normal syncs, and 0 compatible files still run Stage 5 prune."""
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    (vault_dir / "broken.md").write_text("---\narete: true\ncards: [\n---\n", encoding="utf-8")

    cfg = AppConfig(
        vault_root=vault_dir,
        anki_media_dir=tmp_path / "media",
        root_input=vault_dir,
        prune=False,
    )
    cache = ContentCache(tmp_path / "c.db")
    vs = VaultService(vault_dir, cache)
    parser = MarkdownParser(vault_dir, tmp_path / "media")
    bridge = FakePipelineBridge(decks=["Default"])

    stats = await run_pipeline(cfg, LOG, vs, parser, cast(Any, bridge), cache)
    assert stats.total_errors == 1

    # With --prune on an unreadable-only vault, prune must be refused rather than skipped (None).
    cfg_prune = AppConfig(
        vault_root=vault_dir,
        anki_media_dir=tmp_path / "media",
        root_input=vault_dir,
        prune=True,
    )
    stats_refused = await run_pipeline(cfg_prune, LOG, vs, parser, cast(Any, bridge), cache)
    assert stats_refused.prune is not None and stats_refused.prune.status == "refused"

    # When the last Arete file is removed cleanly, 0 compatible files still plans/runs prune.
    (vault_dir / "broken.md").unlink()
    stats_clean = await run_pipeline(cfg_prune, LOG, vs, parser, cast(Any, bridge), cache)
    assert stats_clean.total_errors == 0
    assert stats_clean.prune is not None and stats_clean.prune.status == "clean"
    cache.close()


@pytest.mark.asyncio
async def test_pipeline_cancellation_unwinds_active_sync(config):
    """Cancelling run_pipeline cancels and unwinds the active sync batch cleanly."""
    vault = _single_file_vault()
    parser = FakePipelineParser([_single_note()])
    cache = FakePipelineCache()

    entered = asyncio.Event()
    cleaned = False

    async def slow_sync(_batch):
        nonlocal cleaned
        entered.set()
        try:
            await asyncio.sleep(60)
        finally:
            cleaned = True
        return []

    bridge = FakePipelineBridge(sync_handler=slow_sync)
    task = asyncio.create_task(
        run_pipeline(
            config,
            LOG,
            cast(Any, vault),
            cast(Any, parser),
            cast(Any, bridge),
            cast(Any, cache),
            note_sync_factory=note_sync_factory_for(bridge),
        )
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned is True


@pytest.mark.asyncio
async def test_pipeline_addon_outdated_stops_before_later_batches(config):
    """AddonOutdated in batch 1 stops immediately without invoking later batches."""
    vault = _single_file_vault()
    notes = [_single_note(i) for i in range(1, CONSUMER_BATCH_SIZE + 5)]
    parser = FakePipelineParser(notes)
    bridge = FakePipelineBridge(error=AddonOutdated("Update arete_ankiconnect"))
    cache = FakePipelineCache()

    with pytest.raises(AddonOutdated, match="Update arete_ankiconnect"):
        await run_pipeline(
            config,
            LOG,
            cast(Any, vault),
            cast(Any, parser),
            cast(Any, bridge),
            cast(Any, cache),
            note_sync_factory=note_sync_factory_for(bridge),
        )
    assert len(bridge.sync_batches) == 1
