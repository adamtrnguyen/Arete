"""Composition Root.

Centralizes construction of concrete infrastructure implementations.
Composition root: the only package allowed to import infrastructure adapters.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from arete.application.config import AppConfig, require_vault_root
from arete.domain.constants import DEFAULT_ANKI_CONNECT_URL
from arete.domain.interfaces import AnkiBridge, ContentCache
from arete.domain.stats.ports import StatsRepository

if TYPE_CHECKING:
    from arete.application.stats.service import FsrsStatsService
    from arete.application.sync.vault_service import VaultService
    from arete.infrastructure.adapters.anki_connect import AnkiConnectAdapter
    from arete.infrastructure.adapters.anki_connect_client import AnkiConnectClient
    from arete.infrastructure.adapters.anki_direct import AnkiDirectAdapter
    from arete.infrastructure.adapters.stats.connect_stats import ConnectStatsRepository
    from arete.infrastructure.adapters.stats.direct_stats import DirectStatsRepository

logger = logging.getLogger(__name__)


def _resolve_connect_client_cls() -> type[AnkiConnectClient]:
    if (patched := globals().get("AnkiConnectClient")) is not None:
        return patched
    from arete.infrastructure.adapters.anki_connect_client import AnkiConnectClient as cls

    return cls


def _resolve_connect_adapter_cls() -> type[AnkiConnectAdapter]:
    if (patched := globals().get("AnkiConnectAdapter")) is not None:
        return patched
    from arete.infrastructure.adapters.anki_connect import AnkiConnectAdapter as cls

    return cls


def _resolve_direct_adapter_cls() -> type[AnkiDirectAdapter]:
    if (patched := globals().get("AnkiDirectAdapter")) is not None:
        return patched
    from arete.infrastructure.adapters.anki_direct import AnkiDirectAdapter as cls

    return cls


def _resolve_connect_stats_cls() -> type[ConnectStatsRepository]:
    if (patched := globals().get("ConnectStatsRepository")) is not None:
        return patched
    from arete.infrastructure.adapters.stats.connect_stats import ConnectStatsRepository as cls

    return cls


def _resolve_direct_stats_cls() -> type[DirectStatsRepository]:
    if (patched := globals().get("DirectStatsRepository")) is not None:
        return patched
    from arete.infrastructure.adapters.stats.direct_stats import DirectStatsRepository as cls

    return cls


def __getattr__(name: str) -> Any:
    """Lazy access for adapter classes so importing factory avoids loading anki/httpx."""
    resolvers = {
        "AnkiConnectClient": _resolve_connect_client_cls,
        "AnkiConnectAdapter": _resolve_connect_adapter_cls,
        "AnkiDirectAdapter": _resolve_direct_adapter_cls,
        "ConnectStatsRepository": _resolve_connect_stats_cls,
        "DirectStatsRepository": _resolve_direct_stats_cls,
    }
    if name in resolvers:
        return resolvers[name]()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


async def _ankiconnect_client_for(config: AppConfig) -> AnkiConnectClient | None:
    """The AnkiConnect transport client when this run reaches Anki over AnkiConnect, else None.

    `ankiconnect` always, `direct` never, `auto` when the add-on answers: while Anki is
    open it holds the collection, so the direct backend could not open it. The sync, the
    queue and the stats all decide here, so they cannot disagree.
    """
    if config.backend == "direct":
        return None
    client_cls = _resolve_connect_client_cls()
    url = config.anki_connect_url or DEFAULT_ANKI_CONNECT_URL
    api_key = config.anki_connect_api_key
    client = client_cls(url=url, api_key=api_key) if api_key else client_cls(url=url)
    if config.backend == "ankiconnect":
        return client
    try:
        responsive = await client.is_responsive()
    except Exception:
        await client.close()
        raise
    if responsive:
        return client
    await client.close()
    return None


async def get_anki_bridge(config: AppConfig) -> AnkiBridge:
    """Return the appropriate AnkiBridge implementation based on config and responsiveness."""
    client = await _ankiconnect_client_for(config)
    if config.backend == "auto":
        logger.info("Backend: %s", "AnkiConnect" if client else "AnkiDirect")
    if client is not None:
        return _resolve_connect_adapter_cls()(client=client)
    return _resolve_direct_adapter_cls()(
        anki_base=config.anki_base,
        anki_connect_url=config.anki_connect_url or DEFAULT_ANKI_CONNECT_URL,
        anki_connect_api_key=config.anki_connect_api_key,
    )


@asynccontextmanager
async def opened_anki_bridge(config: AppConfig) -> AsyncGenerator[AnkiBridge, None]:
    """An AnkiBridge for the block; its resources are closed when the block ends."""
    bridge = await get_anki_bridge(config)
    try:
        yield bridge
    finally:
        await bridge.close()


@contextmanager
def opened_cache(db_path: Path | None = None) -> Generator[ContentCache, None, None]:
    """A ContentCache for the block; its database is closed when the block ends."""
    from arete.infrastructure.persistence.cache import ContentCache as _CacheImpl

    cache = _CacheImpl(db_path=db_path)
    try:
        yield cache
    finally:
        cache.close()


@contextmanager
def opened_vault_service(config: AppConfig) -> Generator[VaultService, None, None]:
    """A VaultService for the block whose underlying cache connection closes on exit."""
    from arete.application.sync.vault_service import VaultService

    vault_root = require_vault_root(config)
    db_path = Path(config.cache_db) if config.cache_db else None
    with opened_cache(db_path) as cache:
        if config.clear_cache:
            cache.clear()
        yield VaultService(config.root_input or vault_root, cache, ignore_cache=config.force)


async def get_stats_repo(config: AppConfig) -> StatsRepository:
    """The stats repository over the backend `get_anki_bridge` would choose."""
    client = await _ankiconnect_client_for(config)
    if client is None:
        return _resolve_direct_stats_cls()(anki_base=config.anki_base)
    return _resolve_connect_stats_cls()(client=client)


async def get_stats_service(config: AppConfig) -> FsrsStatsService:
    """Return a fully wired FsrsStatsService instance."""
    from arete.application.stats.metrics_calculator import MetricsCalculator
    from arete.application.stats.service import FsrsStatsService

    repo = await get_stats_repo(config)
    return FsrsStatsService(repo=repo, calculator=MetricsCalculator())


@asynccontextmanager
async def opened_stats_service(config: AppConfig) -> AsyncGenerator[FsrsStatsService, None]:
    """An FsrsStatsService for the block; its repository is closed when the block ends."""
    service = await get_stats_service(config)
    try:
        yield service
    finally:
        await service.close()
