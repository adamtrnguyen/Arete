import json
import logging
from pathlib import Path
from typing import Any, cast

import pytest

from arete.application.config import AppConfig
from arete.application.sync.pipeline import UpdateItem, run_pipeline
from arete.application.utils.text import card_content_hash
from arete.domain.models import AnkiNote
from arete.domain.vault import ScannedFile
from tests.fakes.pipeline import (
    FakePipelineBridge,
    FakePipelineCache,
    FakePipelineParser,
    FakePipelineVault,
    note_sync_factory_for,
)

LOG = logging.getLogger("test-pipeline-flow")


def _pipeline_fakes() -> tuple[
    FakePipelineVault, FakePipelineParser, FakePipelineBridge, FakePipelineCache, AnkiNote
]:
    path = Path("/vault/test.md")
    note = AnkiNote(
        model="Basic",
        deck="Default",
        fields={"Front": "Q", "Back": "A"},
        tags=[],
        source_file=path,
        source_index=1,
    )
    vault = FakePipelineVault([ScannedFile(path=path, meta={"deck": "Default"}, is_fresh=True)])
    parser = FakePipelineParser([note], inventory=[{"deck": "Default"}])
    bridge = FakePipelineBridge(
        [
            UpdateItem(
                source_file=path,
                source_index=1,
                new_nid="123",
                new_cid="456",
                ok=True,
                note=note,
            )
        ]
    )
    cache = FakePipelineCache()
    return vault, parser, bridge, cache, note


@pytest.mark.asyncio
async def test_run_pipeline_success(tmp_path):
    vault, parser, bridge, cache, _note = _pipeline_fakes()
    config = AppConfig.model_construct(vault_root=tmp_path, queue_size=10, workers=1, prune=False)

    stats = await run_pipeline(
        config=config,
        logger=LOG,
        vault_service=cast(Any, vault),
        parser=cast(Any, parser),
        anki_bridge=cast(Any, bridge),
        cache=cast(Any, cache),
        note_sync_factory=note_sync_factory_for(bridge),
    )

    assert (stats.total_generated, stats.total_imported, stats.total_errors) == (1, 1, 0)
    assert len(bridge.sync_batches) == 1
    assert len(vault.apply_calls) == 1
    assert vault.apply_calls[0][1] is False


@pytest.mark.asyncio
async def test_run_pipeline_no_files(tmp_path):
    _vault, parser, bridge, cache, _note = _pipeline_fakes()
    empty_vault = FakePipelineVault([])
    config = AppConfig.model_construct(vault_root=tmp_path, queue_size=10, workers=1, prune=False)

    stats = await run_pipeline(
        config,
        LOG,
        cast(Any, empty_vault),
        cast(Any, parser),
        cast(Any, bridge),
        cast(Any, cache),
        note_sync_factory=note_sync_factory_for(bridge),
    )
    assert stats.total_generated == 0
    assert bridge.sync_batches == []


@pytest.mark.asyncio
async def test_run_pipeline_dry_run_never_writes(tmp_path):
    """--dry-run plans through a read-only NoteSync, mutates no cache, persists no nid."""
    vault, parser, bridge, cache, _note = _pipeline_fakes()
    config = AppConfig.model_construct(
        vault_root=tmp_path, queue_size=10, workers=1, prune=False, dry_run=True
    )

    stats = await run_pipeline(
        config,
        LOG,
        cast(Any, vault),
        cast(Any, parser),
        cast(Any, bridge),
        cast(Any, cache),
        note_sync_factory=note_sync_factory_for(bridge),
    )

    assert (stats.total_generated, stats.total_errors) == (1, 0)
    assert bridge.dry_run is True, "the run's NoteSync is built read-only"
    assert cache.batches == []
    assert len(vault.apply_calls) == 1
    assert vault.apply_calls[0][1] is True


@pytest.mark.asyncio
async def test_run_pipeline_refreshes_hot_cache_with_nid(tmp_path):
    """After a real sync the cached note carries the nid Anki assigned."""
    vault, parser, bridge, cache, note = _pipeline_fakes()
    note.content_hash = "abc123"
    config = AppConfig.model_construct(vault_root=tmp_path, queue_size=10, workers=1, prune=False)

    await run_pipeline(
        config,
        LOG,
        cast(Any, vault),
        cast(Any, parser),
        cast(Any, bridge),
        cast(Any, cache),
        note_sync_factory=note_sync_factory_for(bridge),
    )

    assert len(cache.batches) == 1
    [(path, idx, content_hash, note_json)] = cache.batches[0]
    expected_hash = card_content_hash(note.model, note.deck, note.tags, note.fields, "123", "456")
    assert (path, idx, content_hash) == (Path("/vault/test.md"), 1, expected_hash)
    assert json.loads(note_json)["nid"] == "123"


@pytest.mark.asyncio
async def test_run_pipeline_partial_sync_failure(tmp_path):
    vault, parser, _bridge, cache, note = _pipeline_fakes()
    failing_bridge = FakePipelineBridge(
        [
            UpdateItem(
                source_file=Path("/vault/test.md"),
                source_index=1,
                new_nid=None,
                new_cid=None,
                ok=False,
                error="Sync Failed",
                note=note,
            )
        ]
    )
    config = AppConfig.model_construct(vault_root=tmp_path, queue_size=10, workers=1, prune=False)

    stats = await run_pipeline(
        config,
        LOG,
        cast(Any, vault),
        cast(Any, parser),
        cast(Any, failing_bridge),
        cast(Any, cache),
        note_sync_factory=note_sync_factory_for(failing_bridge),
    )

    assert (stats.total_generated, stats.total_imported, stats.total_errors) == (1, 0, 1)
