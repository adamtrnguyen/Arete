"""Tests for the main entry point (Backend Selection)."""

import logging

import httpx
import pytest
import respx

from arete.application.sync.pipeline import RunStats
from arete.composition.orchestrator import run_sync_logic
from arete.infrastructure.adapters.anki_connect import AnkiConnectAdapter
from arete.infrastructure.adapters.anki_direct import AnkiDirectAdapter
from tests.factories import make_config


@pytest.fixture
def sync_cfg(tmp_path):
    """Create a validated AppConfig pointed inside tmp_path."""
    vault = tmp_path / "vault"
    vault.mkdir()
    return make_config(vault, backend="auto")


def _capture_pipeline(monkeypatch, tmp_path) -> list[tuple]:
    captured: list[tuple] = []

    def fake_setup_logging(_log_dir, _verbose):
        return logging.getLogger("test.arete.backend"), tmp_path / "log.txt", "run-123"

    async def fake_run_pipeline(*args, **_kwargs) -> RunStats:
        captured.append(args)
        return RunStats(0, 0, 0)

    monkeypatch.setattr("arete.composition.orchestrator.setup_logging", fake_setup_logging)
    monkeypatch.setattr("arete.composition.orchestrator.run_pipeline", fake_run_pipeline)
    return captured


@pytest.mark.asyncio
@respx.mock
async def test_backend_selection_ankiconnect(monkeypatch, tmp_path, sync_cfg):
    """Test that AnkiConnect is selected when available."""
    route = respx.post("http://127.0.0.1:8765").mock(
        return_value=httpx.Response(200, json={"result": 6, "error": None})
    )
    captured = _capture_pipeline(monkeypatch, tmp_path)

    sync_cfg.backend = "auto"
    await run_sync_logic(sync_cfg)

    assert route.call_count == 1
    assert isinstance(captured[0][4], AnkiConnectAdapter)


@pytest.mark.asyncio
@respx.mock
async def test_backend_selection_direct_fallback(monkeypatch, tmp_path, sync_cfg):
    """Test fallback to AnkiDirectAdapter when AnkiConnect is unavailable."""
    route = respx.post("http://127.0.0.1:8765").mock(
        side_effect=httpx.ConnectError("Connection refused")
    )
    captured = _capture_pipeline(monkeypatch, tmp_path)

    sync_cfg.backend = "auto"
    await run_sync_logic(sync_cfg)

    assert route.call_count == 1
    assert isinstance(captured[0][4], AnkiDirectAdapter)


@pytest.mark.asyncio
@respx.mock
async def test_backend_manual_ankiconnect_and_fallback(monkeypatch, tmp_path, sync_cfg):
    """Test manual selection of AnkiConnect backend and auto fallback to direct."""
    captured = _capture_pipeline(monkeypatch, tmp_path)

    # 1. Force AnkiConnect (no responsiveness probe required)
    sync_cfg.backend = "ankiconnect"
    await run_sync_logic(sync_cfg)
    assert isinstance(captured[0][4], AnkiConnectAdapter)

    # 2. Auto fallback when AnkiConnect is unresponsive
    respx.post("http://127.0.0.1:8765").mock(side_effect=httpx.ConnectError("Connection refused"))
    sync_cfg.backend = "auto"
    await run_sync_logic(sync_cfg)
    assert isinstance(captured[1][4], AnkiDirectAdapter)


@pytest.mark.asyncio
async def test_backend_manual_direct(monkeypatch, tmp_path, sync_cfg):
    """Test manual selection of direct backend."""
    captured = _capture_pipeline(monkeypatch, tmp_path)

    sync_cfg.backend = "direct"
    await run_sync_logic(sync_cfg)

    assert isinstance(captured[0][4], AnkiDirectAdapter)
