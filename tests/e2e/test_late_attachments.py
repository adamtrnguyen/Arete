"""An attachment that arrives after its note reaches Anki on the next sync.

A sync client can deliver the note first. The note's text never changes again, so the
unchanged-file cache alone must not keep the card on its broken embed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.e2e.sync_harness import BACKENDS, make_backend, run_sync, sync_config

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


@pytest.fixture(params=BACKENDS)
def world(request, tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    backend = make_backend(request.param, tmp_path)
    yield tmp_path, vault, backend
    backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("folder", [".", "attachments"])
@pytest.mark.parametrize("embed", ["![[late.png]]", "![](late.png)"])
async def test_an_attachment_added_after_the_first_sync_reaches_anki(world, embed, folder):
    root, vault, backend = world
    (vault / "note.md").write_text(
        f"---\narete: true\ndeck: Media\ncards:\n- Front: Q\n  Back: |-\n    see {embed}\n---\n",
        encoding="utf-8",
    )
    config = sync_config(root, vault, backend)
    copied = root / "media" / "late.png"

    await run_sync(backend, config)
    assert len(backend.notes()) == 1 and not copied.exists()

    (vault / folder).mkdir(exist_ok=True)
    (vault / folder / "late.png").write_bytes(PNG)
    await run_sync(backend, config)

    [note] = backend.notes()
    assert '<img alt="" src="late.png" />' in note.fields["Back"]
    assert copied.read_bytes() == PNG

    stats, _ = await run_sync(backend, config)
    assert stats.total_errors == 0 and stats.total_imported == 0, "nothing is left to send"
