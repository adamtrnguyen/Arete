import httpx


def test_tag_sync(tmp_path, anki_url, setup_anki, run_arete, test_deck):
    """Verify adding/removing tags works."""
    md_file = tmp_path / "tags.md"
    md_file.write_text(
        f"""---
deck: {test_deck}
arete: true
tags: [tag_v1]
cards:
  - Front: Tag Test
    Back: Content
---
""",
        encoding="utf-8",
    )

    run_arete(tmp_path, anki_url)

    # Check tags
    resp = httpx.post(
        anki_url,
        json={
            "action": "findNotes",
            "version": 6,
            "params": {"query": f'"deck:{test_deck}" "tag:tag_v1"'},
        },
    )
    assert len(resp.json()["result"]) == 1
    nid = resp.json()["result"][0]

    # Change tags; the card keeps the id and anki block the first sync wrote
    from arete.application.utils.text import parse_frontmatter, rebuild_markdown_with_frontmatter

    meta, body = parse_frontmatter(md_file.read_text(encoding="utf-8"))
    assert str(meta["cards"][0]["anki"]["nid"]) == str(nid)
    meta["tags"] = ["tag_v2", "tag_complex_👍"]
    md_file.write_text(rebuild_markdown_with_frontmatter(meta, body), encoding="utf-8")

    run_arete(tmp_path, anki_url)

    # Check old tag gone
    resp_old = httpx.post(
        anki_url,
        json={
            "action": "findNotes",
            "version": 6,
            "params": {"query": f'"deck:{test_deck}" "tag:tag_v1"'},
        },
    )
    assert len(resp_old.json()["result"]) == 0

    # Check new tag
    resp_new = httpx.post(
        anki_url,
        json={
            "action": "findNotes",
            "version": 6,
            "params": {"query": f'"deck:{test_deck}" "tag:tag_v2"'},
        },
    )
    assert len(resp_new.json()["result"]) == 1
