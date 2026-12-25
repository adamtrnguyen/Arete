import logging
from unittest.mock import patch

import pytest

from arete.application.utils.media import (
    _copy_to_anki_media,
    _media_target,
    _resolve_candidate_paths,
    build_filename_index,
    media_deps_fresh,
    transform_images_in_text,
)


@pytest.fixture
def logger():
    return logging.getLogger("test_media")


def test_media_target_falls_back_to_a_unique_name_when_files_cannot_be_compared(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    src = tmp_path / "img.png"
    src.write_text("content")

    cand = dest / "img.png"
    cand.touch()

    # Mock exists to return True, but stat to fail
    with patch("pathlib.Path.exists", return_value=True):
        with patch("pathlib.Path.stat", side_effect=Exception("stat error")):
            res, present = _media_target(dest, src)
            assert "img_" in res
            assert not present


def test_copy_to_anki_media_success(tmp_path, logger):
    src = tmp_path / "src.png"
    src.write_text("data")
    dest_dir = tmp_path / "anki_media"

    res = _copy_to_anki_media(src, dest_dir, logger)
    assert res == "src.png"
    assert (dest_dir / "src.png").exists()


def test_copy_to_anki_media_mkdir_exception(tmp_path, logger):
    src = tmp_path / "src.png"
    src.touch()
    dest_dir = tmp_path / "protected"
    dest_dir.touch()  # Make it a file so mkdir fails

    res = _copy_to_anki_media(src, dest_dir, logger)
    assert res is None


def test_copy_to_anki_media_copy_fails(tmp_path, logger):
    src = tmp_path / "src.png"
    src.touch()
    dest_dir = tmp_path / "anki_media"

    with patch("shutil.copy2", side_effect=Exception("copy error")):
        res = _copy_to_anki_media(src, dest_dir, logger)
        assert res is None


def test_build_filename_index(tmp_path, logger):
    vault = tmp_path / "vault"
    vault.mkdir()
    assets = vault / "assets"
    assets.mkdir()
    (assets / "pic.png").write_text("data")

    # Nested
    sub = assets / "sub"
    sub.mkdir()
    (sub / "nested.jpg").write_text("data")

    idx = build_filename_index(vault, logger)
    assert "pic.png" in idx
    assert "nested.jpg" in idx
    assert len(idx["pic.png"]) == 1


def test_resolve_candidate_paths(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    md_path = vault / "note.md"

    # Relative to MD
    (vault / "img.png").touch()

    # name index
    (vault / "assets").mkdir()
    pic = vault / "assets" / "pic.png"
    pic.touch()
    idx = {"pic.png": [pic]}

    # 1. Simple relative
    res = _resolve_candidate_paths(md_path, vault, "img.png")
    assert vault / "img.png" in res

    # 2. With pipe (Obsidian alt text)
    res = _resolve_candidate_paths(md_path, vault, "img.png|100")
    assert vault / "img.png" in res

    # 3. From index
    res = _resolve_candidate_paths(md_path, vault, "pic.png", name_index=idx)
    assert pic in res


def test_transform_images_in_text(tmp_path, logger):
    vault = tmp_path / "vault"
    vault.mkdir()
    md_path = vault / "note.md"
    anki_media = tmp_path / "anki_media"

    img = vault / "img.png"
    img.write_text("data")

    text = "![[img.png]] ![](img.png) ![](https://remote.com/a.png)"
    res = transform_images_in_text(text, md_path, vault, anki_media, logger)

    assert "![](img.png)" in res
    assert "https://remote.com/a.png" in res
    assert (anki_media / "img.png").exists()


def test_transform_markdown_images_missing_logging(tmp_path, logger):
    vault = tmp_path / "vault"
    vault.mkdir()
    md_path = vault / "note.md"
    anki_media = tmp_path / "anki_media"

    text = "![](nonexistent.png)"
    # Should just return original text if not found
    res = transform_images_in_text(text, md_path, vault, anki_media, logger)
    assert res == "![](nonexistent.png)"


def test_only_an_embed_that_names_a_file_is_recorded_as_unresolved(tmp_path, logger):
    """An unresolved embed is never fresh; a URL or an inline image needs no file."""

    def deps_of(text: str) -> list[dict]:
        deps: list[dict] = []
        media = tmp_path / "media"
        out = transform_images_in_text(text, tmp_path / "n.md", tmp_path, media, logger, deps=deps)
        assert out == text
        return deps

    for text in ("![[late.png]]", "![alt](late.png)"):
        deps = deps_of(text)
        assert deps == [{"unresolved": "late.png"}]
        assert not media_deps_fresh(deps, tmp_path / "media")

    inline = "data:image/png;base64," + "A" * 400  # longer than a file name may be
    for text in ("![](https://example.org/a.png)", f"![]({inline})"):
        assert deps_of(text) == []


def test_transform_images_copy_fails_logging(tmp_path, logger):
    vault = tmp_path / "vault"
    vault.mkdir()
    md_path = vault / "note.md"
    anki_media = tmp_path / "anki_media"

    (vault / "img.png").touch()

    with patch("arete.application.utils.media._copy_to_anki_media", return_value=None):
        with patch.object(logger, "warning") as mock_warn:
            text = "![[img.png]]"
            transform_images_in_text(text, md_path, vault, anki_media, logger)
            found = any(
                "Copy failed" in call.args[0] or "missing file" in call.args[0]
                for call in mock_warn.call_args_list
            )
            assert found


def test_resolve_candidate_paths_blocks_traversal_and_absolute_paths(tmp_path, logger):
    vault = tmp_path / "vault"
    vault.mkdir()
    secret = tmp_path / "secret.png"
    secret.write_bytes(b"secret")
    md_path = vault / "sub" / "note.md"
    md_path.parent.mkdir(parents=True)
    anki_media = tmp_path / "anki_media"

    # Relative traversal and absolute paths outside vault must not resolve or copy.
    assert _resolve_candidate_paths(md_path, vault, "../../secret.png") == []
    assert _resolve_candidate_paths(md_path, vault, str(secret)) == []

    text = f"![[../../secret.png]] ![]({secret})"
    out = transform_images_in_text(text, md_path, vault, anki_media, logger)
    assert out == text
    assert not anki_media.exists()


def test_filename_index_matches_nfd_disk_from_nfc_yaml(tmp_path, logger):
    import unicodedata

    vault = tmp_path / "vault"
    assets = vault / "assets"
    assets.mkdir(parents=True)
    nfd_name = unicodedata.normalize("NFD", "Cramér.png")
    nfc_name = unicodedata.normalize("NFC", "Cramér.png")
    (assets / nfd_name).write_bytes(b"img")

    idx = build_filename_index(vault, logger)
    cands = _resolve_candidate_paths(vault / "note.md", vault, nfc_name, name_index=idx)
    assert any(c.exists() and c.parent == assets.resolve() for c in cands)


def test_transform_markdown_img_preserves_alt_text_when_uniquified(tmp_path, logger):
    vault = tmp_path / "vault"
    vault.mkdir()
    anki_media = tmp_path / "anki_media"
    anki_media.mkdir()
    (vault / "diagram.png").write_bytes(b"new-bytes")
    (anki_media / "diagram.png").write_bytes(b"existing-different-bytes")

    out = transform_images_in_text(
        "![diagram.png](diagram.png)", vault / "note.md", vault, anki_media, logger
    )
    assert out.startswith("![diagram.png](diagram_")
    assert out.endswith(".png)")


def test_transform_wikilinks_skips_inline_and_fenced_code():
    from arete.application.utils.media import transform_wikilinks_to_uri

    src = (
        "See [[RealNote]] and `arr[[0]]` and ``x[[1]]``.\n"
        "```python\n"
        "matrix = [[1, 2], [3, 4]]\n"
        "```\n"
        "~~~\n"
        "[[NotALink]]\n"
        "~~~\n"
        "And [[Second|Alias]].\n"
    )
    out = transform_wikilinks_to_uri(src, "MyVault")
    assert "[RealNote](obsidian://open?vault=MyVault&file=RealNote)" in out
    assert "[Alias](obsidian://open?vault=MyVault&file=Second)" in out
    assert "`arr[[0]]`" in out
    assert "``x[[1]]``" in out
    assert "matrix = [[1, 2], [3, 4]]" in out
    assert "[[NotALink]]" in out


def test_media_target_nfc_normalizes_nfd_filename(tmp_path):
    import unicodedata

    dest = tmp_path / "dest"
    dest.mkdir()
    nfd_name = unicodedata.normalize("NFD", "Cramér.png")
    nfc_name = unicodedata.normalize("NFC", "Cramér.png")
    src = tmp_path / nfd_name
    src.write_bytes(b"png-bytes")

    target_name, already = _media_target(dest, src)
    assert target_name == nfc_name
    assert unicodedata.is_normalized("NFC", target_name)
    assert not already


def test_transform_images_skips_code_and_handles_markdown_titles(tmp_path, logger):
    vault = tmp_path / "vault"
    vault.mkdir()
    md_path = vault / "note.md"
    anki_media = tmp_path / "anki_media"
    (vault / "real.png").write_bytes(b"real-img")
    (vault / "titled.png").write_bytes(b"titled-img")

    src = (
        "```![[real.png]]```\n"
        "Inline `![[real.png]]` and `![a](titled.png)`.\n"
        "```markdown\n"
        "![[real.png]]\n"
        "![x](titled.png)\n"
        "```\n"
        'Visible: ![[real.png]] and ![cap](titled.png "My Title")'
    )
    out = transform_images_in_text(src, md_path, vault, anki_media, logger)

    # Code blocks and inline spans (including 3-backtick span at line start) stay untouched
    assert "```![[real.png]]```" in out
    assert "`![[real.png]]`" in out
    assert "`![a](titled.png)`" in out
    assert "```markdown\n![[real.png]]\n![x](titled.png)\n```" in out
    # Outside code, both images are copied and optional title is preserved
    assert 'Visible: ![](real.png) and ![cap](titled.png "My Title")' in out
    assert (anki_media / "real.png").exists()
    assert (anki_media / "titled.png").exists()


def test_wikilink_image_is_not_reprocessed_as_markdown_image(tmp_path, logger):
    """Regression: ![[sub/a.png]] must not be hijacked by a conflicting vault/a.png."""
    vault = tmp_path / "vault"
    sub = vault / "sub"
    sub.mkdir(parents=True)
    md_path = vault / "note.md"
    anki_media = tmp_path / "anki_media"

    (vault / "a.png").write_bytes(b"root-image-bytes")
    (sub / "a.png").write_bytes(b"subdir-image-bytes")

    out = transform_images_in_text("![[sub/a.png]]", md_path, vault, anki_media, logger)

    assert out == "![](a.png)"
    assert (anki_media / "a.png").read_bytes() == b"subdir-image-bytes"
    assert list(anki_media.iterdir()) == [anki_media / "a.png"]


def test_markdown_image_handles_parentheses_and_angle_brackets(tmp_path, logger):
    vault = tmp_path / "vault"
    sub = vault / "sub"
    sub.mkdir(parents=True)
    md_path = vault / "note.md"
    anki_media = tmp_path / "anki_media"

    (vault / "fig (1).png").write_bytes(b"fig1")
    (sub / "plot (2).png").write_bytes(b"plot2")

    src = '![first](fig (1).png) and ![second](<sub/plot (2).png> "Chart (v2)")'
    out = transform_images_in_text(src, md_path, vault, anki_media, logger)

    assert out == '![first](fig (1).png) and ![second](plot (2).png "Chart (v2)")'
    assert (anki_media / "fig (1).png").read_bytes() == b"fig1"
    assert (anki_media / "plot (2).png").read_bytes() == b"plot2"


def test_media_target_collision_is_idempotent_without_repeated_copies(tmp_path, logger):
    dest = tmp_path / "anki_media"
    dest.mkdir()
    (dest / "diagram.png").write_bytes(b"older-other-note-bytes")

    src = tmp_path / "diagram.png"
    src.write_bytes(b"current-note-bytes")

    first_name = _copy_to_anki_media(src, dest, logger)
    assert first_name is not None and first_name.startswith("diagram_")
    assert (dest / first_name).read_bytes() == b"current-note-bytes"

    # Second run must recognize the hashed file is already present and skip shutil.copy2.
    target_name, already_present = _media_target(dest, src)
    assert target_name == first_name
    assert already_present is True
    with patch(
        "shutil.copy2", side_effect=AssertionError("should not recopy identical hashed file")
    ):
        assert _copy_to_anki_media(src, dest, logger) == first_name


def test_media_properties_traversal_collision_idempotence_and_dry_run_purity(
    tmp_path_factory, logger
):
    from hypothesis import given, settings
    from hypothesis import strategies as st

    @settings(max_examples=40, deadline=None)
    @given(
        st.lists(
            st.tuples(
                st.sampled_from(["a.png", "b.jpg", "fig 1.png"]),
                st.binary(min_size=1, max_size=32),
            ),
            min_size=1,
            max_size=5,
        ),
        st.booleans(),
    )
    def check(files, dry_run):
        base = tmp_path_factory.mktemp("media_prop")
        vault = base / "vault"
        vault.mkdir()
        anki_media = base / "anki_media"
        outside = base / "outside.png"
        outside.write_bytes(b"outside-secret")

        expected_names: dict[int, str] = {}
        for i, (fname, payload) in enumerate(files):
            folder = vault / f"d{i}"
            folder.mkdir()
            (folder / fname).write_bytes(payload)
            out = transform_images_in_text(
                f"![[{fname}]] ![[../../outside.png]] ![]({outside})",
                folder / "note.md",
                vault,
                anki_media,
                logger,
                build_filename_index(vault, logger),
                dry_run=dry_run,
            )
            assert "![[../../outside.png]]" in out
            assert f"![]({outside})" in out
            assert not (anki_media / "outside.png").exists()
            if dry_run:
                assert not anki_media.exists()
            else:
                rewritten = out.split("![](", 1)[1].split(")", 1)[0]
                assert (anki_media / rewritten).read_bytes() == payload
                expected_names[i] = rewritten

        if not dry_run:
            # Re-copying every file must produce the exact same target name with zero copy2 calls.
            with patch("shutil.copy2", side_effect=AssertionError("re-copied unchanged media")):
                for i, (fname, _payload) in enumerate(files):
                    src = vault / f"d{i}" / fname
                    assert _copy_to_anki_media(src, anki_media, logger) == expected_names[i]

    check()
