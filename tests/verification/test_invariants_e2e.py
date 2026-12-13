"""End-to-end invariant regressions for all 10 audit scenarios across direct and addon backends."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from arete.application.queue.service import build_study_queue
from arete.application.sync.vault_service import VaultService
from tests.e2e.sync_harness import edit_vault, make_backend, run_sync, sync_config
from tests.e2e.test_dry_run import CARD, ID

pytestmark = pytest.mark.asyncio


@pytest.fixture(params=["direct", "addon"])
def world(request, tmp_path):
    v = tmp_path / "vault"
    (v / "section").mkdir(parents=True)
    p = v / "section" / "card.md"
    p.write_text(CARD, encoding="utf-8")
    b = make_backend(request.param, tmp_path)

    async def sync(**kw):
        cfg = sync_config(tmp_path, v, b, **kw)
        stats, _ = await run_sync(b, cfg)
        return stats

    try:
        yield v, p, b, sync
    finally:
        b.close()


@pytest.mark.parametrize("fault", ["folder", "list_dash"])
async def test_incomplete_scan_refuses_prune(world, fault):
    _v, p, b, sync = world
    assert (await sync()).total_errors == 0 and len(b.notes()) == 1
    scan = os.scandir

    def deny(path):
        if str(path).endswith("/section"):
            raise PermissionError("simulated")
        return scan(path)

    if fault == "list_dash":
        edit_vault(p, lambda s: s.replace("cards:\n- id:", "cards:\n  id:"))
    with patch.object(os, "scandir", deny if fault == "folder" else scan):
        report = (await sync(prune=True)).prune
    assert report is not None and report.status in {"refused", "withheld"}, report


async def test_unknown_fields_preserve_values(world):
    _v, p, b, sync = world
    p.write_text(CARD.replace("model: Basic", "model: Basic with Extra"), encoding="utf-8")
    assert (await sync()).total_errors == 0
    original = b.notes()[0].fields
    edit_vault(p, lambda s: s.replace("Front:", "Frnot:").replace("Back:", "Bcack:"))
    result = await sync()
    assert result.total_errors > 0
    assert b.notes()[0].fields == original, result


@pytest.mark.parametrize("kind", ["swap", "copy", "equal_fronts"])
async def test_conflicts(world, kind):
    _v, p, b, sync = world
    p.write_text(
        CARD.replace(
            "\n---\n\nBody.",
            f"\n- id: {ID[:-1]}2\n  Front: Second\n  Back: Example\n---\n\nBody.",
        ),
        encoding="utf-8",
    )
    assert (await sync()).total_errors == 0
    a, c = [str(n.nid) for n in b.notes()]

    def change(s: str) -> str:
        s = s.replace("What does a dry run write?", "Edited").replace(
            "Second", "Edited" if kind == "equal_fronts" else "Other"
        )
        if kind == "copy":
            return s.replace(c, a)
        if kind == "swap":
            return s.replace(a, "TMP").replace(c, a).replace("TMP", c)
        return s

    edit_vault(p, change)
    result = await sync()
    assert result.total_errors > 0
    assert len(b.notes()) == 2, result
    assert len({n.fields["Front"] for n in b.notes()}) == 2, result


async def test_concurrent_edit_reaches_anki_next_sync(world):
    _v, p, b, sync = world
    assert (await sync()).total_errors == 0
    edit_vault(p, lambda s: s.replace("Nothing.", "Before"))
    record = VaultService.record_synced

    def change(vault, paths):
        edit_vault(p, lambda s: s.replace("Before", "After"))
        return record(vault, paths)

    with patch.object(VaultService, "record_synced", change):
        await sync()
    assert "After" in p.read_text(encoding="utf-8")
    await sync()
    assert "After" in b.notes()[0].fields["Back"]


@pytest.mark.parametrize("kind", ["dry", "image_only"])
async def test_media(world, kind):
    v, p, _b, sync = world
    pic = p.parent / "figure.png"
    pic.write_bytes(b"first")
    p.write_text(CARD.replace("Nothing.", '"![[figure.png]]"'), encoding="utf-8")
    assert (await sync(dry_run=kind == "dry")).total_errors == 0
    media = v.parent / "media"
    if kind == "dry":
        assert not (media / "figure.png").exists()
    else:
        assert (media / "figure.png").read_bytes() == b"first"
        pic.write_bytes(b"new")
        await sync()
        assert b"new" in [f.read_bytes() for f in media.glob("*.png")]


async def test_queue_isolation(world):
    v, p, b, sync = world
    p.write_text(CARD.replace("model: Basic", "model: Basic (and reversed card)"), encoding="utf-8")
    assert (await sync()).total_errors == 0
    b.move_card(b.notes()[0].cards[1].cid, "Outside")
    bridge = b.bridge()
    try:
        result = await build_study_queue(bridge, v, deck="Dry::Home", include_new=True, max_cards=1)
    finally:
        await bridge.close()
    assert result.deck_card_count == 1
    assert [c.deck for c in b.notes()[0].cards] == ["Arete::Queue", "Outside"], result
