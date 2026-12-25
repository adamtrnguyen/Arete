"""Tests for arete.composition.factory — adapter selection logic."""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import respx

from arete.application.config import AppConfig
from arete.composition.factory import (
    get_anki_bridge,
    get_stats_repo,
    opened_anki_bridge,
    opened_stats_service,
    opened_vault_service,
)
from arete.infrastructure.adapters.anki_connect import AnkiConnectAdapter
from arete.infrastructure.adapters.anki_connect_client import AnkiConnectAuthError
from arete.infrastructure.adapters.anki_direct import AnkiDirectAdapter
from arete.infrastructure.adapters.stats import ConnectStatsRepository, DirectStatsRepository
from arete.infrastructure.persistence.cache import ContentCache


class _ClosableFake:
    """Minimal typed async-closable resource double."""

    def __init__(self) -> None:
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


def _make_config(**overrides) -> AppConfig:
    """Create a real AppConfig with deterministic defaults."""
    defaults = {
        "backend": "auto",
        "anki_connect_url": "http://127.0.0.1:8765",
        "anki_connect_api_key": None,
        "anki_base": Path("/fake/anki"),
        "vault_root": Path("/fake/vault"),
        "root_input": Path("/fake/vault/note.md"),
        "clear_cache": False,
        "cache_db": None,
        "force": False,
    }
    defaults.update(overrides)
    return AppConfig(**defaults)


def _mock_ankiconnect_version(url: str, *, responsive: bool) -> respx.Route:
    if responsive:
        return respx.post(url).mock(
            return_value=httpx.Response(200, json={"result": 6, "error": None})
        )
    return respx.post(url).mock(side_effect=httpx.ConnectError("Connection refused"))


# ---------- get_anki_bridge ----------


@pytest.mark.asyncio
async def test_get_anki_bridge_manual_ankiconnect():
    """When backend='ankiconnect', returns AnkiConnectAdapter without checking responsiveness."""
    bridge = await get_anki_bridge(_make_config(backend="ankiconnect"))
    try:
        assert isinstance(bridge, AnkiConnectAdapter)
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_get_anki_bridge_manual_direct():
    """When backend='direct', returns AnkiDirectAdapter without checking responsiveness."""
    bridge = await get_anki_bridge(_make_config(backend="direct"))
    try:
        assert isinstance(bridge, AnkiDirectAdapter)
    finally:
        await bridge.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_anki_bridge_auto_ankiconnect_responsive():
    """When backend='auto' and AnkiConnect is responsive, returns AnkiConnectAdapter."""
    route = _mock_ankiconnect_version("http://127.0.0.1:8765", responsive=True)
    bridge = await get_anki_bridge(_make_config(backend="auto"))
    try:
        assert isinstance(bridge, AnkiConnectAdapter)
        assert route.call_count == 1
    finally:
        await bridge.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_anki_bridge_auto_ankiconnect_not_responsive():
    """When backend='auto' and AnkiConnect is NOT responsive, falls back to AnkiDirectAdapter."""
    _mock_ankiconnect_version("http://127.0.0.1:8765", responsive=False)
    bridge = await get_anki_bridge(_make_config(backend="auto"))
    try:
        assert isinstance(bridge, AnkiDirectAdapter)
    finally:
        await bridge.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_anki_bridge_auto_uses_configured_url():
    """Auto mode creates AnkiConnectAdapter with the configured URL."""
    url = "http://10.0.0.1:9999"
    route = _mock_ankiconnect_version(url, responsive=True)
    bridge = await get_anki_bridge(_make_config(backend="auto", anki_connect_url=url))
    try:
        assert isinstance(bridge, AnkiConnectAdapter)
        assert bridge.url == url
        assert route.call_count == 1
    finally:
        await bridge.close()


@pytest.mark.asyncio
async def test_get_anki_bridge_direct_uses_anki_base():
    """Direct mode passes anki_base from config to the adapter."""
    anki_base = Path("/custom/anki/base")
    bridge = await get_anki_bridge(_make_config(backend="direct", anki_base=anki_base))
    try:
        assert isinstance(bridge, AnkiDirectAdapter)
        assert bridge.anki_base == anki_base
    finally:
        await bridge.close()


# ---------- get_stats_repo ----------


@pytest.mark.asyncio
async def test_get_stats_repo_ankiconnect():
    """When backend='ankiconnect', returns ConnectStatsRepository."""
    repo = await get_stats_repo(
        _make_config(backend="ankiconnect", anki_connect_url="http://127.0.0.1:8765")
    )
    try:
        assert isinstance(repo, ConnectStatsRepository)
        assert repo.url == "http://127.0.0.1:8765"
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_get_stats_repo_direct():
    """When backend='direct', returns DirectStatsRepository."""
    repo = await get_stats_repo(_make_config(backend="direct", anki_base=Path("/fake/anki")))
    try:
        assert isinstance(repo, DirectStatsRepository)
    finally:
        await repo.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "expected"), [(True, ConnectStatsRepository), (False, DirectStatsRepository)]
)
@respx.mock
async def test_get_stats_repo_auto_uses_ankiconnect_when_anki_answers(answers, expected):
    """With Anki open the collection is held, so auto must go through the add-on."""
    _mock_ankiconnect_version("http://127.0.0.1:8765", responsive=answers)
    repo = await get_stats_repo(_make_config(backend="auto"))
    try:
        assert isinstance(repo, expected)
    finally:
        await repo.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["auto", "ankiconnect", "direct"])
@pytest.mark.parametrize("answers", [True, False])
@respx.mock
async def test_the_stats_reach_anki_the_way_the_bridge_does(backend, answers):
    _mock_ankiconnect_version("http://127.0.0.1:8765", responsive=answers)
    config = _make_config(backend=backend)
    bridge = await get_anki_bridge(config)
    repo = await get_stats_repo(config)
    try:
        over_connect = isinstance(bridge, AnkiConnectAdapter)
        assert isinstance(repo, ConnectStatsRepository) == over_connect
    finally:
        await bridge.close()
        await repo.close()


@pytest.mark.asyncio
async def test_get_stats_repo_ankiconnect_none_url_uses_default():
    """When backend='ankiconnect' and URL is None, uses shared 127.0.0.1 default."""
    config = _make_config(backend="ankiconnect")
    config.anki_connect_url = None  # type: ignore[assignment]
    repo = await get_stats_repo(config)
    try:
        assert isinstance(repo, ConnectStatsRepository)
        assert repo.url == "http://127.0.0.1:8765"
    finally:
        await repo.close()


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
@respx.mock
async def test_get_stats_repo_reuses_probed_client_without_double_probe():
    """Auto mode probes once and hands the same open AnkiConnectClient to ConnectStatsRepository."""
    route = _mock_ankiconnect_version("http://127.0.0.1:8765", responsive=True)
    repo = await get_stats_repo(
        _make_config(backend="auto", anki_connect_url="http://127.0.0.1:8765")
    )
    try:
        assert isinstance(repo, ConnectStatsRepository)
        assert route.call_count == 1
        assert repo.client._client is not None
        assert not repo.client._client.is_closed
    finally:
        await repo.close()
    assert repo.client._client is None


@pytest.mark.asyncio
async def test_opened_anki_bridge_closes_on_exit(monkeypatch):
    config = _make_config(backend="direct")
    fake_bridge = _ClosableFake()

    async def fake_get_bridge(_cfg: AppConfig):
        return fake_bridge

    monkeypatch.setattr("arete.composition.factory.get_anki_bridge", fake_get_bridge)
    async with opened_anki_bridge(config) as bridge:
        assert bridge is fake_bridge
        assert fake_bridge.closed == 0
    assert fake_bridge.closed == 1


@pytest.mark.asyncio
async def test_opened_stats_service_closes_on_exit(monkeypatch):
    config = _make_config(backend="direct")
    fake_service = _ClosableFake()

    async def fake_get_stats(_cfg: AppConfig):
        return fake_service

    monkeypatch.setattr("arete.composition.factory.get_stats_service", fake_get_stats)
    async with opened_stats_service(config) as service:
        assert service is fake_service
        assert fake_service.closed == 0
    assert fake_service.closed == 1


def test_cli_and_factory_defer_heavy_imports():
    """Fresh CLI/factory imports must not eagerly load anki, httpx, yaml, or networkx."""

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
@respx.mock
async def test_get_anki_bridge_auto_raises_on_auth_error_instead_of_falling_back_to_direct():
    """Auto mode must fail loudly on AnkiConnect API key rejection instead of opening SQLite."""
    respx.post("http://127.0.0.1:8765").mock(
        return_value=httpx.Response(
            200, json={"result": None, "error": "valid api key must be provided"}
        )
    )
    with pytest.raises(AnkiConnectAuthError, match="api key"):
        await get_anki_bridge(_make_config(backend="auto"))


@pytest.mark.asyncio
async def test_get_anki_bridge_passes_api_key_to_client():
    """Configured anki_connect_api_key is forwarded to AnkiConnectClient."""
    config = AppConfig(backend="ankiconnect", anki_connect_api_key="s3cr3t")
    bridge = await get_anki_bridge(config)
    try:
        assert isinstance(bridge, AnkiConnectAdapter)
        assert bridge.client.api_key == "s3cr3t"
    finally:
        await bridge.close()
