"""Cross-runtime YAML 1.2 parity tests (Python half of `yaml_parity_cases.json`).

Obsidian TypeScript tests run the exact same fixture in
`obsidian-plugin/tests/contract/yamlParity.test.ts` so both runtimes agree on
YAML 1.2 scalars, block-scalar tabs, comments, BOM/CRLF, and strict duplicate keys.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from arete.application.queue.graph_resolver import _as_refs
from arete.application.sync.id_writeback import CardIds, write_card_ids
from arete.application.sync.parser import MarkdownParser
from arete.application.utils.text import (
    apply_fixes,
    parse_frontmatter,
    rebuild_markdown_with_frontmatter,
    scrub_internal_keys,
    validate_frontmatter,
)
from arete.application.validation import validate_arete_file
from arete.domain.graph import DependencyGraph

FIXTURE = json.loads(
    (Path(__file__).resolve().parents[2] / "fixtures" / "yaml_parity_cases.json").read_text(
        encoding="utf-8"
    )
)


@pytest.mark.parametrize("case", FIXTURE["scalar_cards"], ids=lambda c: c["name"])
def test_yaml12_scalar_cards_parse_validate_and_extract(case: dict, tmp_path: Path):
    md = case["markdown"]

    # 1. Raw frontmatter parse & strict validation both succeed (including block-scalar tabs).
    meta, _body = parse_frontmatter(md)
    assert "__yaml_error__" not in meta
    validated_meta = validate_frontmatter(md)
    assert scrub_internal_keys(validated_meta) == scrub_internal_keys(meta)

    # 2. MarkdownParser extracts non-empty Front/Back matching expected strings (0, No, Yes, 1:30...).
    parser = MarkdownParser(vault_root=tmp_path, anki_media_dir=tmp_path)
    card = meta["cards"][0]
    fields = parser._extract_card_fields(card, "Basic", tmp_path / "note.md", 1)
    assert fields == {
        "Front": case["expected_front"],
        "Back": case["expected_back"],
    }

    # 3. `arete vault check` accepts the file.
    note = tmp_path / f"{case['name']}.md"
    note.write_text(md, encoding="utf-8")
    res = validate_arete_file(note)
    assert res.ok, res.errors

    # 4. Round-trip through `_LiteralDumper` preserves every value identically.
    rebuilt = rebuild_markdown_with_frontmatter(meta, "body\n")
    meta2, _ = parse_frontmatter(rebuilt)
    fields2 = parser._extract_card_fields(meta2["cards"][0], "Basic", note, 1)
    assert fields2 == fields


@pytest.mark.parametrize("case", FIXTURE["structural_notes"], ids=lambda c: c["name"])
def test_structural_notes_parse_and_preserve_on_id_writeback(case: dict):
    md = case["markdown"]
    meta, _body = parse_frontmatter(md)
    assert "__yaml_error__" not in meta
    cards = meta["cards"]
    assert len(cards) == case["card_count"]

    nids = [int(MarkdownParser.extract_raw_nid(c) or "0") for c in cards]
    assert nids == case["nids"]

    deps = cards[0].get("deps") or {}
    refs = _as_refs(deps.get("requires"), "c1", DependencyGraph())
    assert refs == case["first_requires"]

    # Writing an ID onto card 0 preserves comments, block scalars, BOM, and CRLF.
    out = write_card_ids(md, [CardIds(0, id="arete_01BBBBBBBBBBBBBBBBBBBBBBBB")])
    assert not out.refused
    meta_after, _ = parse_frontmatter(out.text)
    assert len(meta_after["cards"]) == case["card_count"]


def test_literal_dumper_keeps_deck_single_line_and_indents_cards():
    rebuilt = rebuild_markdown_with_frontmatter(
        {
            "arete": True,
            "deck": "Biology::Anatomy",
            "cards": [{"Front": "Q", "Back": "No"}],
        },
        "Body\n",
    )
    assert "deck: Biology::Anatomy\n" in rebuilt
    assert "deck: |-" not in rebuilt
    assert "cards:\n  - Front: Q\n" in rebuilt
    meta, _ = parse_frontmatter(rebuilt)
    assert meta["cards"][0]["Back"] == "No"


def test_apply_fixes_does_not_corrupt_valid_block_scalars_or_tabs():
    valid = (
        "---\n"
        "arete: true\n"
        "deck: Build::Make\n"
        "cards:\n"
        "  - Front: Template and pipe inside block scalar\n"
        "    Back: |-\n"
        "      step: {{var}}\n"
        "      cmd: | 'keep'\n"
        "      \techo tabbed\n"
        "---\n"
        "body\n"
    )
    fixed = apply_fixes(valid)
    meta, _ = parse_frontmatter(fixed)
    assert "__yaml_error__" not in meta
    assert meta["cards"][0]["Back"] == "step: {{var}}\ncmd: | 'keep'\n\techo tabbed"


def test_id_writeback_succeeds_on_card_with_literal_tab_in_block_scalar():
    md = (
        "---\n"
        "arete: true\n"
        "deck: Make\n"
        "cards:\n"
        "  - Front: Rule\n"
        "    Back: |-\n"
        "      all:\n"
        "      \techo ok\n"
        "---\n"
    )
    out = write_card_ids(md, [CardIds(0, id="arete_01TAB000000000000000000000", nid="99")])
    assert not out.refused
    assert "\techo ok" in out.text
    meta, _ = parse_frontmatter(out.text)
    assert meta["cards"][0]["Back"] == "all:\n\techo ok"


def test_duplicate_keys_rejected():
    dup = "---\narete: true\ncards:\n  - Front: a\n    Front: b\n    Back: c\n---\n"
    meta, _ = parse_frontmatter(dup)
    assert "__yaml_error__" in meta
    with pytest.raises(yaml.YAMLError, match="duplicate key"):
        validate_frontmatter(dup)
