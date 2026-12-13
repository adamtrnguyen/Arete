"""Property-based tests for ID generation, and for the sync giving cards their ids."""

import copy
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from arete.application.sync.id_writeback import CardIds, generate_arete_id, write_card_ids
from arete.application.sync.vault_service import VaultService
from arete.application.utils.common import sanitize
from arete.application.utils.text import parse_frontmatter, scrub_internal_keys, split_frontmatter

ARETE_ID_RE = re.compile(r"^arete_[0-9A-Z]{26}$")


@given(st.integers(min_value=0, max_value=100))
@settings(max_examples=50)
def test_ids_always_match_format(_n):
    """generate_arete_id() always matches arete_[A-Z0-9]{26}."""
    aid = generate_arete_id()
    assert ARETE_ID_RE.match(aid), f"Bad ID format: {aid}"


def test_ids_unique():
    """100 generated IDs are all distinct."""
    ids = {generate_arete_id() for _ in range(100)}
    assert len(ids) == 100


def _note(tmp_path: Path, cards: str) -> Path:
    path = tmp_path / "n.md"
    path.write_bytes(f"---\narete: true\ndeck: D\ncards:\n{cards}---\nbody\n".encode())
    return path


def _ids(path: Path) -> list[object]:
    meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
    return [c.get("id") if isinstance(c, dict) else None for c in meta["cards"]]


@given(n_with=st.integers(0, 3), n_without=st.integers(0, 3))
@settings(max_examples=30)
def test_assign_ids_gives_an_id_to_each_card_without_one(tmp_path_factory, n_with, n_without):
    assume(n_with + n_without > 0)
    path = _note(
        tmp_path_factory.mktemp("ids"),
        "".join(f"- id: {generate_arete_id()}\n  Front: q\n" for _ in range(n_with))
        + "".join("- Front: q\n" for _ in range(n_without)),
    )
    held = _ids(path)[:n_with]
    service = VaultService(path.parent, MagicMock())

    assigned, meta, refused = service.assign_ids(path)

    assert (assigned, refused) == (n_without, {})
    ids = _ids(path)
    assert ids[:n_with] == held, "an existing id is kept"
    assert all(ARETE_ID_RE.match(str(i)) for i in ids)
    assert [c["id"] for c in meta["cards"]] == ids
    assert service.assign_ids(path)[0] == 0, "a second run assigns nothing"


def test_assign_ids_skips_cards_that_are_not_mappings(tmp_path: Path):
    path = _note(tmp_path, "- not a mapping\n- Front: q\n")
    assigned, _meta, refused = VaultService(tmp_path, MagicMock()).assign_ids(path)
    assert (assigned, refused) == (1, {})
    assert _ids(path)[0] is None


def test_assign_ids_on_a_dry_run_writes_nothing_and_returns_the_ids(tmp_path: Path):
    path = _note(tmp_path, "- Front: q\n")
    before = path.read_bytes()
    assigned, meta, _ = VaultService(tmp_path, MagicMock()).assign_ids(path, dry_run=True)
    assert path.read_bytes() == before
    assert assigned == 1 and ARETE_ID_RE.match(meta["cards"][0]["id"])


def test_assign_ids_refuses_a_flow_card_and_writes_nothing(tmp_path: Path):
    path = _note(tmp_path, "- Front: q\n- {Front: r}\n")
    before = path.read_bytes()
    assigned, _meta, refused = VaultService(tmp_path, MagicMock()).assign_ids(path)
    assert path.read_bytes() == before
    assert assigned == 0 and list(refused) == [1]


def _aid(i: int) -> str:
    return f"arete_01W{i:023d}"


def _render_anki_lines(draw: Any, idx: int) -> list[str]:
    anki_style = draw(st.sampled_from(["none", "empty", "nid_only", "both", "extra_key"]))
    if anki_style == "empty":
        return ["    anki:"]
    if anki_style == "nid_only":
        return ["    anki:", f"      nid: '{200 + idx}' # keep-nid-comment-{idx}"]
    if anki_style == "both":
        return ["    anki:", f"      nid: '{200 + idx}'", f'      cid: "{300 + idx}"']
    if anki_style == "extra_key":
        return ["    anki:", "      custom_note: keep_me", f"      nid: {200 + idx}"]
    return []


def _render_card_yaml(draw: Any, idx: int, *, allow_uneditable: bool) -> tuple[list[str], bool]:
    """Render one YAML card block and report whether it is structurally editable."""
    kind = (
        draw(st.sampled_from(["block", "block", "block", "flow_card", "flow_anki"]))
        if allow_uneditable
        else "block"
    )
    if kind == "flow_card":
        return [f"  - {{Front: q{idx}, Back: a{idx}}}"], False

    id_templates = {
        "none": [],
        "plain": [f"  - id: {_aid(50 + idx)}"],
        "single": [f"  - id: '{_aid(50 + idx)}'"],
        "double": [f'  - id: "{_aid(50 + idx)}"'],
        "empty": ["  - id:"],
    }
    lines = list(id_templates[draw(st.sampled_from(list(id_templates)))])
    prefix = "    " if lines else "  - "
    front_templates = {
        "plain": [f"{prefix}Front: Question {idx} # keep-comment-{idx}"],
        "quoted": [f'{prefix}Front: "What is {idx}: x + y?"'],
        "unicode": [f"{prefix}Front: Cramér α→β {idx}"],
        "block_scalar": [f"{prefix}Front: |", f"      Line one {idx}", f"      Line two {idx}"],
    }
    lines.extend(front_templates[draw(st.sampled_from(list(front_templates)))])
    lines.append(f"    Back: Answer {idx}")
    if draw(st.booleans()):
        lines.append(f"    # card comment {idx}")

    if kind == "flow_anki":
        lines.append("    anki: {nid: '111'}")
        return lines, False
    lines.extend(_render_anki_lines(draw, idx))
    return lines, True


@st.composite
def _writeback_scenario(draw: Any):
    eol = draw(st.sampled_from(["\n", "\r\n"]))
    bom = draw(st.sampled_from(["", "\ufeff"]))
    n_cards = draw(st.integers(min_value=1, max_value=4))
    allow_uneditable = draw(st.booleans())

    fm_lines = ["---", "# top file comment", "arete: true", "deck: Math::Calc", "cards:"]
    editable_flags: list[bool] = []
    for i in range(n_cards):
        card_lines, editable = _render_card_yaml(draw, i, allow_uneditable=allow_uneditable)
        fm_lines.extend(card_lines)
        editable_flags.append(editable)
    fm_lines.append("---")

    body_lines = draw(
        st.lists(
            st.sampled_from(
                [
                    "# Heading — α",
                    "Body text with --- horizontal rule inside",
                    "```yaml",
                    "cards: [not frontmatter]",
                    "```",
                    "",
                ]
            ),
            min_size=1,
            max_size=4,
        )
    )
    text = bom + eol.join([*fm_lines, *body_lines]) + eol

    edits: list[CardIds] = []
    for i in range(n_cards):
        if draw(st.booleans()):
            edits.append(
                CardIds(
                    index=i,
                    id=_aid(i) if draw(st.booleans()) else None,
                    nid=str(1000 + i) if draw(st.booleans()) else None,
                    cid=str(2000 + i) if draw(st.booleans()) else None,
                )
            )
    if draw(st.booleans()):
        edits.reverse()
    return text, edits, eol, bom, editable_flags


def _normalize_meta(meta: dict[str, Any]) -> dict[str, Any]:
    clean = scrub_internal_keys(copy.deepcopy(meta))
    for card in clean.get("cards") or []:
        if not isinstance(card, dict):
            continue
        if "id" in card:
            card["id"] = sanitize(card["id"]).strip()
        if isinstance(card.get("anki"), dict):
            for k in ("nid", "cid"):
                if k in card["anki"]:
                    card["anki"][k] = sanitize(card["anki"][k]).strip()
    return clean


def _expected_meta(meta: dict[str, Any], edits: list[CardIds]) -> dict[str, Any]:
    out = copy.deepcopy(meta)
    for e in edits:
        if not (e.id or e.nid or e.cid):
            continue
        card = out["cards"][e.index]
        if e.id:
            card["id"] = e.id
        if e.nid or e.cid:
            if not isinstance(card.get("anki"), dict):
                card["anki"] = {}
            if e.nid:
                card["anki"]["nid"] = e.nid
            if e.cid:
                card["anki"]["cid"] = e.cid
    return _normalize_meta(out)


@settings(max_examples=120, deadline=None)
@given(_writeback_scenario())
def test_write_card_ids_preserves_bytes_comments_eol_and_is_idempotent(scenario):
    text, edits, eol, bom, editable_flags = scenario
    orig_meta, _orig_body = parse_frontmatter(text)
    orig_split = split_frontmatter(text[len(bom) :])
    assert orig_split is not None
    orig_lines, orig_end = orig_split
    orig_body_raw = "\n".join(orig_lines[orig_end + 1 :])
    orig_comments = [line for line in orig_lines[1:orig_end] if "#" in line]

    res = write_card_ids(text, edits)

    # 1. All-or-nothing refusal atomicity, and editable block cards must never be refused.
    active = [e for e in edits if e.id or e.nid or e.cid]
    if all(editable_flags[e.index] for e in active):
        assert not res.refused, f"unexpected refusal on editable cards: {res.refused}"
    if res.refused:
        assert res.text == text
        return

    # 2. BOM, line-ending style, raw body bytes, and every frontmatter comment survive intact.
    assert res.text.startswith(bom)
    if eol == "\r\n":
        assert "\n" not in res.text.replace("\r\n", "")
    else:
        assert "\r" not in res.text

    new_split = split_frontmatter(res.text[len(bom) :])
    assert new_split is not None
    new_lines, new_end = new_split
    assert "\n".join(new_lines[new_end + 1 :]) == orig_body_raw
    new_fm_text = "\n".join(new_lines[1:new_end])
    for comment_line in orig_comments:
        comment_text = comment_line[comment_line.index("#") :].rstrip("\r")
        assert comment_text in new_fm_text

    # 3. Semantic round-trip: re-parsed frontmatter equals original + requested IDs only.
    new_meta, _ = parse_frontmatter(res.text)
    assert _normalize_meta(new_meta) == _expected_meta(orig_meta, edits)

    # 4. Strict idempotence: applying the same edits again changes zero bytes.
    again = write_card_ids(res.text, edits)
    assert not again.refused
    assert again.text == res.text
