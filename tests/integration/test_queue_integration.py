"""Queue integration tests — sync a vault with deps, then test queue building."""

import pytest

from arete.application.queue.service import build_study_queue
from arete.composition.orchestrator import execute_sync

PREREQ_ID = "arete_01ARZ3NDEKTSV4RRFFQ69G5FAV"
MAIN_ID = "arete_01ARZ3NDEKTSV4RRFFQ69G5FAW"


@pytest.fixture
def deps_vault(vault_factory):
    """Vault with dependency relationships between cards."""
    return vault_factory(
        {
            "prereq.md": f"""\
---
deck: IntegrationTest
arete: true
cards:
  - id: {PREREQ_ID}
    Front: Prerequisite Concept
    Back: Foundation knowledge
---
""",
            "main.md": f"""\
---
deck: IntegrationTest
arete: true
cards:
  - id: {MAIN_ID}
    Front: Main Concept
    Back: Builds on prerequisite
    deps:
      requires:
        - {PREREQ_ID}
---
""",
        }
    )


async def _sync_vault(vault, sync_config):
    """Sync a vault and return stats."""
    config = sync_config(vault_root=vault)
    return await execute_sync(config)


@pytest.mark.asyncio
async def test_queue_empty_deck(anki_bridge, deps_vault, sync_config, setup_anki):
    """No due cards in a fresh deck → empty queue result."""
    # Sync to create cards (they'll be new, not due)
    await _sync_vault(deps_vault, sync_config)

    result = await build_study_queue(
        anki_bridge,
        deps_vault,
        deck="IntegrationTest",
        include_new=False,
        dry_run=True,
        enrich=False,
    )
    # New cards are not due by default
    assert result.due_count == 0 or result.total_queued == 0


@pytest.mark.asyncio
async def test_queue_with_deps(anki_bridge, deps_vault, sync_config, setup_anki):
    """Queue respects deps.requires ordering (prereq before main)."""
    await _sync_vault(deps_vault, sync_config)

    result = await build_study_queue(
        anki_bridge,
        deps_vault,
        deck="IntegrationTest",
        include_new=True,
        cross_deck=True,
        depth=2,
        dry_run=True,
        enrich=False,
    )

    assert result.total_queued >= 2
    assert result.build_result is not None
    queue = result.build_result.prereq_queue + result.build_result.main_queue
    assert PREREQ_ID in queue and MAIN_ID in queue
    assert queue.index(PREREQ_ID) < queue.index(MAIN_ID), (
        "Prerequisite should come before main card"
    )


@pytest.mark.asyncio
async def test_queue_dry_run(anki_bridge, deps_vault, sync_config, setup_anki):
    """dry_run=True skips deck creation."""
    await _sync_vault(deps_vault, sync_config)

    result = await build_study_queue(
        anki_bridge,
        deps_vault,
        deck="IntegrationTest",
        include_new=True,
        dry_run=True,
        enrich=False,
    )
    assert not result.deck_created


@pytest.mark.asyncio
async def test_queue_creates_filtered_deck(anki_bridge, deps_vault, sync_config, setup_anki):
    """Filtered deck created in Anki when dry_run=False."""
    await _sync_vault(deps_vault, sync_config)

    result = await build_study_queue(
        anki_bridge,
        deps_vault,
        deck="IntegrationTest",
        include_new=True,
        dry_run=False,
        enrich=False,
    )

    assert result.total_queued >= 2
    assert result.deck_created, "Filtered deck should have been created"
    assert result.deck_name == "Arete::Queue"
