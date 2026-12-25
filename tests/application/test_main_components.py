"""Tests for the main entry point (Components & Cache Clearing)."""

import logging
from pathlib import Path

import pytest

from arete.application.sync.parser import MarkdownParser
from arete.application.sync.pipeline import RunStats
from arete.application.sync.vault_service import VaultService
from arete.composition.orchestrator import run_sync_logic
from arete.infrastructure.persistence.cache import ContentCache
from tests.factories import make_config


@pytest.fixture
def sync_cfg(tmp_path):
    """Create a validated AppConfig pointed inside tmp_path using the direct backend."""
    vault = tmp_path / "vault"
    vault.mkdir()
    return make_config(vault, backend="direct")


def _capture_pipeline(monkeypatch, tmp_path) -> list[tuple]:
    captured: list[tuple] = []

    def fake_setup_logging(_log_dir, _verbose):
        return logging.getLogger("test.arete.components"), tmp_path / "log.txt", "run-123"

    async def fake_run_pipeline(*args, **_kwargs) -> RunStats:
        captured.append(args)
        return RunStats(0, 0, 0)

    monkeypatch.setattr("arete.composition.orchestrator.setup_logging", fake_setup_logging)
    monkeypatch.setattr("arete.composition.orchestrator.run_pipeline", fake_run_pipeline)
    return captured


@pytest.mark.asyncio
async def test_cache_clearing(monkeypatch, tmp_path, sync_cfg):
    """Test that clear_cache=True wipes pre-existing cache entries before running the pipeline."""
    captured = _capture_pipeline(monkeypatch, tmp_path)

    assert sync_cfg.cache_db is not None
    seeded = ContentCache(db_path=Path(sync_cfg.cache_db))
    seeded.set_notes([(Path("/v/note.md"), 1, "hash123", "{}")])
    assert seeded.get_note(Path("/v/note.md"), 1) == ("hash123", "{}")
    seeded.close()

    sync_cfg.clear_cache = True
    await run_sync_logic(sync_cfg)

    call_args = captured[0]
    assert len(call_args) == 6
    assert isinstance(call_args[5], ContentCache)
    check_cache = ContentCache(db_path=Path(sync_cfg.cache_db))
    try:
        assert check_cache.get_note(Path("/v/note.md"), 1) is None
    finally:
        check_cache.close()


@pytest.mark.asyncio
async def test_services_initialization(monkeypatch, tmp_path, sync_cfg):
    """Test that all services are properly initialized and passed to run_pipeline."""
    captured = _capture_pipeline(monkeypatch, tmp_path)

    await run_sync_logic(sync_cfg)

    call_args = captured[0]
    assert len(call_args) == 6
    assert isinstance(call_args[2], VaultService)
    assert isinstance(call_args[3], MarkdownParser)
    assert isinstance(call_args[5], ContentCache)
