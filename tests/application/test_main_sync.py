"""Tests for the main entry point (Success Logic)."""

import logging
from unittest.mock import AsyncMock, patch

import pytest

from arete.application.sync.pipeline import RunStats
from arete.application.sync.prune import OrphanNote, PruneReport
from arete.composition.orchestrator import execute_sync, run_sync_logic
from tests.factories import make_config


@pytest.fixture
def sync_cfg(tmp_path):
    """Create a validated AppConfig pointed inside tmp_path using the direct backend."""
    vault = tmp_path / "vault"
    vault.mkdir()
    return make_config(vault, backend="direct")


@pytest.mark.asyncio
@patch("arete.composition.orchestrator.run_pipeline", new_callable=AsyncMock)
@patch("arete.composition.orchestrator.setup_logging")
async def test_run_sync_logic_success(mock_setup_logging, mock_run_pipeline, sync_cfg, tmp_path):
    """Test successful execution of run_sync_logic."""
    run_logger = logging.getLogger("test.arete.run")
    mock_setup_logging.return_value = (run_logger, tmp_path / "log.txt", "run-123")
    mock_run_pipeline.return_value = RunStats(total_generated=25, total_imported=25, total_errors=0)

    await run_sync_logic(sync_cfg)

    mock_setup_logging.assert_called_once_with(sync_cfg.log_dir, sync_cfg.verbose)
    mock_run_pipeline.assert_called_once()
    call_args = mock_run_pipeline.call_args.args
    assert call_args[0] == sync_cfg
    assert call_args[1] is run_logger


@pytest.mark.asyncio
@patch("arete.composition.orchestrator.run_pipeline", new_callable=AsyncMock)
@patch("arete.composition.orchestrator.setup_logging")
async def test_summary_output(mock_setup_logging, mock_run_pipeline, sync_cfg, tmp_path, caplog):
    """Test that summary is logged after pipeline execution."""
    mock_setup_logging.return_value = (
        logging.getLogger("test.arete.summary"),
        tmp_path / "log.txt",
        "run-123",
    )
    mock_run_pipeline.return_value = RunStats(total_generated=27, total_imported=25, total_errors=0)

    with caplog.at_level(logging.INFO, logger="arete.main"):
        await run_sync_logic(sync_cfg)

    summaries = [r.getMessage() for r in caplog.records if "=== summary ===" in r.getMessage()]
    assert len(summaries) == 1
    assert "generated=27" in summaries[0]
    assert "updated/added=25" in summaries[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("report", "said"),
    [
        (
            PruneReport("deleted", notes=[OrphanNote(1, "arete_x", "D")]),
            "deleted 1 notes and 0 decks",
        ),
        (PruneReport("unconfirmed", decks=["D"]), "not confirmed, deleted nothing"),
        (
            PruneReport("withheld", notes=[OrphanNote(1, "arete_x", "D")]),
            "withheld, the run had errors",
        ),
    ],
)
@patch("arete.composition.orchestrator.run_pipeline", new_callable=AsyncMock)
@patch("arete.composition.orchestrator.setup_logging")
async def test_the_summary_line_states_the_prune_outcome(
    mock_setup_logging, mock_run_pipeline, sync_cfg, tmp_path, caplog, report, said
):
    mock_setup_logging.return_value = (
        logging.getLogger("test.arete.prune"),
        tmp_path / "log.txt",
        "run-123",
    )
    mock_run_pipeline.return_value = RunStats(3, 3, 0, prune=report)

    with caplog.at_level(logging.INFO, logger="arete.main"):
        await run_sync_logic(sync_cfg)

    [line] = [r.getMessage() for r in caplog.records if "=== summary ===" in r.getMessage()]
    assert f"prune: {said}" in line


@pytest.mark.asyncio
@patch("arete.composition.orchestrator.run_pipeline", new_callable=AsyncMock)
@patch("arete.composition.orchestrator.setup_logging")
async def test_memory_cache_db_skips_lockfile(
    mock_setup_logging, mock_run_pipeline, sync_cfg, tmp_path, monkeypatch
):
    """cache_db=':memory:' runs without creating a ':memory:.lock' file in CWD."""
    work = tmp_path / "cwd"
    work.mkdir()
    monkeypatch.chdir(work)
    sync_cfg.cache_db = ":memory:"
    mock_setup_logging.return_value = (
        logging.getLogger("test.arete.mem"),
        tmp_path / "log.txt",
        "run-mem",
    )
    mock_run_pipeline.return_value = RunStats(0, 0, 0)

    stats = await execute_sync(sync_cfg)
    assert stats.total_errors == 0
    assert not (work / ":memory:.lock").exists()
