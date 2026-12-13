"""Tests for arete.composition.factory — adapter selection logic."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from arete.application.config import AppConfig
from arete.composition.factory import (
    get_anki_bridge,
    get_stats_repo,
    opened_anki_bridge,
    opened_stats_service,
    opened_vault_service,
)
from arete.infrastructure.adapters.anki_connect import AnkiConnectAdapter
from arete.infrastructure.adapters.anki_connect_client import AnkiConnectClient
from arete.infrastructure.adapters.anki_direct import AnkiDirectAdapter
from arete.infrastructure.adapters.stats import ConnectStatsRepository, DirectStatsRepository
from arete.infrastructure.persistence.cache import ContentCache


def _make_config(**overrides) -> MagicMock:
    """Create a mock AppConfig with sensible defaults."""
    config = MagicMock(spec=AppConfig)
    config.backend = overrides.get("backend", "auto")
    config.anki_connect_url = overrides.get("anki_connect_url", "http://127.0.0.1:8765")
    config.anki_connect_api_key = overrides.get("anki_connect_api_key", None)
    config.anki_base = overrides.get("anki_base", Path("/fake/anki"))
    config.vault_root = overrides.get("vault_root", Path("/fake/vault"))
    config.root_input = overrides.get("root_input", Path("/fake/vault/note.md"))
    config.clear_cache = overrides.get("clear_cache", False)
    config.cache_db = overrides.get("cache_db", None)
    config.force = overrides.get("force", False)
    return config


# ---------- get_anki_bridge ----------


@pytest.mark.asyncio
async def test_get_anki_bridge_manual_ankiconnect():
    """When backend='ankiconnect', returns AnkiConnectAdapter without checking responsiveness."""
    config = _make_config(backend="ankiconnect")
    bridge = await get_anki_bridge(config)
    assert isinstance(bridge, AnkiConnectAdapter)


@pytest.mark.asyncio
async def test_get_anki_bridge_manual_direct():
    """When backend='direct', returns AnkiDirectAdapter without checking responsiveness."""
    config = _make_config(backend="direct")
    bridge = await get_anki_bridge(config)
    assert isinstance(bridge, AnkiDirectAdapter)


@pytest.mark.asyncio
async def test_get_anki_bridge_auto_ankiconnect_responsive():
    """When backend='auto' and AnkiConnect is responsive, returns AnkiConnectAdapter."""
    config = _make_config(backend="auto")

    with patch.object(
        AnkiConnectClient, "is_responsive", new_callable=AsyncMock, return_value=True
    ):
        bridge = await get_anki_bridge(config)
        assert isinstance(bridge, AnkiConnectAdapter)


@pytest.mark.asyncio
async def test_get_anki_bridge_auto_ankiconnect_not_responsive():
    """When backend='auto' and AnkiConnect is NOT responsive, falls back to AnkiDirectAdapter."""
    config = _make_config(backend="auto")

    with patch.object(
        AnkiConnectClient, "is_responsive", new_callable=AsyncMock, return_value=False
    ):
        bridge = await get_anki_bridge(config)
        assert isinstance(bridge, AnkiDirectAdapter)


@pytest.mark.asyncio
async def test_get_anki_bridge_auto_uses_configured_url():
    """Auto mode creates AnkiConnectAdapter with the configured URL."""
    config = _make_config(backend="auto", anki_connect_url="http://10.0.0.1:9999")

    with patch.object(
        AnkiConnectClient, "is_responsive", new_callable=AsyncMock, return_value=True
    ) as mock_resp:
        bridge = await get_anki_bridge(config)
        assert isinstance(bridge, AnkiConnectAdapter)
        assert bridge.url == "http://10.0.0.1:9999"
        mock_resp.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_anki_bridge_direct_uses_anki_base():
    """Direct mode passes anki_base from config to the adapter."""
    anki_base = Path("/custom/anki/base")
    config = _make_config(backend="direct", anki_base=anki_base)

    bridge = await get_anki_bridge(config)
    assert isinstance(bridge, AnkiDirectAdapter)
    assert bridge.anki_base == anki_base


# ---------- get_stats_repo ----------


@pytest.mark.asyncio
async def test_get_stats_repo_ankiconnect():
    """When backend='ankiconnect', returns ConnectStatsRepository."""
    config = _make_config(backend="ankiconnect", anki_connect_url="http://127.0.0.1:8765")
    repo = await get_stats_repo(config)
    assert isinstance(repo, ConnectStatsRepository)
    assert repo.url == "http://127.0.0.1:8765"


@pytest.mark.asyncio
async def test_get_stats_repo_direct():
    """When backend='direct', returns DirectStatsRepository."""
    config = _make_config(backend="direct", anki_base=Path("/fake/anki"))
    repo = await get_stats_repo(config)
    assert isinstance(repo, DirectStatsRepository)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "expected"), [(True, ConnectStatsRepository), (False, DirectStatsRepository)]
)
async def test_get_stats_repo_auto_uses_ankiconnect_when_anki_answers(answers, expected):
    """With Anki open the collection is held, so auto must go through the add-on."""
    config = _make_config(backend="auto")
    with patch.object(
        AnkiConnectClient, "is_responsive", new_callable=AsyncMock, return_value=answers
    ):
        repo = await get_stats_repo(config)
    assert isinstance(repo, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["auto", "ankiconnect", "direct"])
@pytest.mark.parametrize("answers", [True, False])
async def test_the_stats_reach_anki_the_way_the_bridge_does(backend, answers):
    config = _make_config(backend=backend)
    with patch.object(
        AnkiConnectClient, "is_responsive", new_callable=AsyncMock, return_value=answers
    ):
        bridge = await get_anki_bridge(config)
        repo = await get_stats_repo(config)
    over_connect = isinstance(bridge, AnkiConnectAdapter)
    assert isinstance(repo, ConnectStatsRepository) == over_connect


@pytest.mark.asyncio
async def test_get_stats_repo_ankiconnect_none_url_uses_default():
    """When backend='ankiconnect' and URL is None, uses shared 127.0.0.1 default."""
    config = _make_config(backend="ankiconnect", anki_connect_url=None)
    repo = await get_stats_repo(config)
    assert isinstance(repo, ConnectStatsRepository)
    assert repo.url == "http://127.0.0.1:8765"


# ---------- opened_vault_service ----------


def test_opened_vault_service_success(tmp_path):
    """VaultService uses the same cache as the sync pipeline."""
    config = _make_config(vault_root=tmp_path, clear_cache=False, cache_db=str(tmp_path / "c.db"))
    with opened_vault_service(config) as vs:
        assert vs is not None
        assert Path(vs.cache.db_path) == tmp_path / "c.db"
        assert not (tmp_path / ".arete.db").exists()


def test_opened_vault_service_none_vault_root():
    """Raises VaultRootUnknown, a ValueError, when vault_root is None."""
    config = _make_config(vault_root=None)
    with pytest.raises(ValueError, match="Cannot tell which vault"):
        with opened_vault_service(config):
            pass


def test_opened_vault_service_clear_cache(tmp_path):
    """clear_cache wipes the cache; force (not clear_cache) is what makes the service ignore it."""
    db = tmp_path / "c.db"
    seeded = ContentCache(db_path=db)
    seeded.set_notes([(Path("/v/a.md"), 1, "h1", "{}")])
    assert seeded.get_note(Path("/v/a.md"), 1) == ("h1", "{}")
    seeded.close()

    config = _make_config(vault_root=tmp_path, clear_cache=True, force=False, cache_db=str(db))
    with opened_vault_service(config) as vs:
        assert vs.ignore_cache is False
        assert vs.cache.get_note(Path("/v/a.md"), 1) is None  # wiped

    config = _make_config(vault_root=tmp_path, clear_cache=False, force=True, cache_db=str(db))
    with opened_vault_service(config) as vs:
        assert vs.ignore_cache is True


def test_opened_vault_service_uses_root_input_and_closes_cache(tmp_path):
    import sqlite3

    single = tmp_path / "one.md"
    single.write_text("# x\n", encoding="utf-8")
    db = tmp_path / "c.db"
    config = _make_config(vault_root=tmp_path, root_input=single, cache_db=str(db))
    with opened_vault_service(config) as vs:
        assert vs.root == single
        cache = vs.cache
    with pytest.raises(sqlite3.ProgrammingError):
        cache.get_note(single, 1)


@pytest.mark.asyncio
async def test_get_stats_repo_reuses_probed_client_without_double_probe():
    """Auto mode probes once and hands the same AnkiConnectClient to ConnectStatsRepository."""
    config = _make_config(backend="auto", anki_connect_url="http://127.0.0.1:8765")
    with (
        patch.object(
            AnkiConnectClient, "is_responsive", new_callable=AsyncMock, return_value=True
        ) as mock_probe,
        patch.object(AnkiConnectClient, "close", new_callable=AsyncMock) as mock_close,
    ):
        repo = await get_stats_repo(config)
        assert isinstance(repo, ConnectStatsRepository)
        mock_probe.assert_awaited_once()
        mock_close.assert_not_awaited()
    await repo.close()


@pytest.mark.asyncio
async def test_opened_anki_bridge_closes_on_exit():
    config = _make_config(backend="direct")
    fake_bridge = MagicMock()
    fake_bridge.close = AsyncMock()
    with patch("arete.composition.factory.get_anki_bridge", AsyncMock(return_value=fake_bridge)):
        async with opened_anki_bridge(config) as bridge:
            assert bridge is fake_bridge
            fake_bridge.close.assert_not_awaited()
    fake_bridge.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_opened_stats_service_closes_on_exit():
    config = _make_config(backend="direct")
    fake_service = MagicMock()
    fake_service.close = AsyncMock()
    with patch("arete.composition.factory.get_stats_service", AsyncMock(return_value=fake_service)):
        async with opened_stats_service(config) as service:
            assert service is fake_service
            fake_service.close.assert_not_awaited()
    fake_service.close.assert_awaited_once()


def test_cli_and_factory_defer_heavy_imports():
    """Fresh CLI/factory imports must not eagerly load anki, httpx, yaml, or networkx."""
    import json
    import subprocess
    import sys

    def imported(target: str, forbidden: tuple[str, ...]) -> list[str]:
        code = (
            f"import {target}, json, sys; "
            f"print(json.dumps([m for m in {forbidden!r} if m in sys.modules]))"
        )
        out = subprocess.check_output([sys.executable, "-c", code], text=True).strip()
        return json.loads(out)

    assert imported("arete.interface.cli", ("anki", "httpx", "yaml", "networkx")) == []
    assert imported("arete.composition.factory", ("anki", "httpx", "yaml", "networkx")) == []


@pytest.mark.asyncio
async def test_get_anki_bridge_auto_raises_on_auth_error_instead_of_falling_back_to_direct():
    """Auto mode must fail loudly on AnkiConnect API key rejection instead of opening SQLite."""
    from arete.infrastructure.adapters.anki_connect_client import AnkiConnectAuthError

    config = _make_config(backend="auto")

    async def reject_auth(_self, _payload, *, timeout=None):
        return {"result": None, "error": "valid api key must be provided"}

    with (
        patch.object(AnkiConnectClient, "_http_request", new=reject_auth),
        patch.object(AnkiConnectClient, "close", new_callable=AsyncMock) as mock_close,
    ):
        with pytest.raises(AnkiConnectAuthError, match="api key"):
            await get_anki_bridge(config)
        mock_close.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_anki_bridge_passes_api_key_to_client():
    """Configured anki_connect_api_key is forwarded to AnkiConnectClient."""
    config = AppConfig(backend="ankiconnect", anki_connect_api_key="s3cr3t")
    bridge = await get_anki_bridge(config)
    assert isinstance(bridge, AnkiConnectAdapter)
    assert bridge.client.api_key == "s3cr3t"
    await bridge.close()
