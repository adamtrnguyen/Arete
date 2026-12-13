"""Property-based verification of vault frontmatter validation and auto-fix."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from arete.application.utils.common import sanitize
from arete.application.utils.text import validate_frontmatter
from arete.application.validation import (
    fix_arete_file,
    humanize_error,
    validate_arete_file,
    validate_meta,
)
from arete.domain.ownership import group_duplicate_ids
from arete.domain.vault import classify_frontmatter, extract_card_fields

_SCALAR_KEYS = st.one_of(
    st.sampled_from(
        ["Front", "Back", "Text", "Back Extra", "model", "deck", "id", "tags", "Extra"]
    ),
    st.text(alphabet="abcde_-12 ", min_size=1, max_size=8),
    st.integers(min_value=0, max_value=5),
    st.booleans(),
    st.none(),
)

_SCALAR_VALS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10, max_value=10),
    st.text(alphabet="abcde \n\t", max_size=12),
    st.lists(st.text(alphabet="abc", max_size=5), max_size=3),
)

_ARBITRARY_CARD = st.one_of(
    st.dictionaries(_SCALAR_KEYS, _SCALAR_VALS, max_size=6),
    st.integers(),
    st.text(max_size=8),
    st.none(),
    st.lists(st.integers(), max_size=3),
)

_ARBITRARY_META = st.fixed_dictionaries(
    {},
    optional={
        "arete": st.one_of(st.booleans(), st.none(), st.text(max_size=5)),
        "deck": _SCALAR_VALS,
        "model": st.one_of(
            st.sampled_from(["Basic", "Cloze", "CustomModel", "", "   "]),
            st.none(),
            st.integers(),
        ),
        "cards": st.one_of(
            st.lists(_ARBITRARY_CARD, max_size=5),
            st.none(),
            st.integers(),
            st.text(max_size=8),
            st.dictionaries(st.text(max_size=5), st.text(max_size=5), max_size=2),
        ),
        "card": st.lists(_ARBITRARY_CARD, max_size=2),
    },
)


@settings(max_examples=150)
@given(meta=_ARBITRARY_META)
def test_validate_meta_total_and_agrees_with_domain_vault(meta: dict[str, Any]):
    """validate_meta never crashes (even on non-string YAML keys) and agrees with domain/vault."""
    res = validate_meta(meta)

    assert isinstance(res.ok, bool)
    if res.ok:
        assert res.errors == []
    else:
        assert len(res.errors) >= 1

    # Soundness invariant: if `validate_meta` accepts an `arete: true` file, then domain
    # classification, deck presence, field extraction, and duplicate-ID checks all pass too.
    if meta.get("arete") is True and res.ok:
        assert classify_frontmatter(meta) == "valid"
        cards = meta["cards"]
        assert isinstance(cards, list) and len(cards) > 0
        file_deck = sanitize(meta.get("deck")).strip()
        file_model = sanitize(meta.get("model") or "Basic") or "Basic"

        declared: list[tuple[int, str]] = []
        for idx, card in enumerate(cards):
            assert isinstance(card, dict)
            card_deck = sanitize(card.get("deck")).strip()
            assert file_deck or card_deck
            model = sanitize(card.get("model") or file_model) or file_model
            fields, reason = extract_card_fields(card, model)
            assert fields is not None and reason is None
            raw_id = sanitize(card.get("id", "")).strip()
            if raw_id:
                declared.append((idx, raw_id))

        assert group_duplicate_ids(declared) == {}


@settings(max_examples=80)
@given(
    front=st.text(alphabet="abcdef0123 ", min_size=1, max_size=15).filter(lambda s: s.strip()),
    back=st.text(alphabet="abcdef0123 ", min_size=1, max_size=15).filter(lambda s: s.strip()),
    card_id=st.text(alphabet="ABCDEF0123456789", min_size=4, max_size=12),
    flip_case=st.booleans(),
)
def test_validate_meta_detects_case_insensitive_duplicate_ids(
    front: str, back: str, card_id: str, flip_case: bool
):
    """Duplicate Arete IDs in one file are always rejected, including case variants."""
    id1 = f"arete_{card_id}"
    id2 = f"arete_{card_id.swapcase()}" if flip_case else id1
    meta = {
        "arete": True,
        "deck": "Math",
        "cards": [
            {"id": id1, "Front": front, "Back": back, "__line__": 5},
            {"id": id2, "Front": f"{front} 2", "Back": back, "__line__": 9},
        ],
    }
    res = validate_meta(meta)
    assert not res.ok
    assert any("Duplicate Arete id" in err["message"] for err in res.errors)


@settings(max_examples=80)
@given(
    front=st.text(alphabet="abcdef ", min_size=1, max_size=12).filter(lambda s: s.strip()),
    back=st.text(alphabet="abcdef ", min_size=1, max_size=12).filter(lambda s: s.strip()),
)
def test_validate_meta_detects_split_front_back_cards(front: str, back: str):
    """Adjacent Front-only and Back-only items are always flagged as a Split Card Error."""
    meta = {
        "arete": True,
        "deck": "Math",
        "cards": [
            {"Front": front, "__line__": 4},
            {"Back": back, "__line__": 6},
        ],
    }
    res = validate_meta(meta)
    assert not res.ok
    assert any("Split Card Error" in err["message"] for err in res.errors)


@settings(max_examples=80)
@given(
    deck=st.sampled_from(["", "   ", "\t  ", None]),
    card_deck=st.sampled_from(["", "   ", "\t", None]),
)
def test_validate_meta_rejects_whitespace_only_decks(deck: Any, card_deck: Any):
    """Whitespace-only decks are rejected just like missing decks."""
    meta = {
        "arete": True,
        "deck": deck,
        "cards": [{"Front": "Q", "Back": "A", "deck": card_deck}],
    }
    res = validate_meta(meta)
    assert not res.ok
    assert any("missing 'deck'" in err["message"] for err in res.errors)


@settings(max_examples=80)
@given(
    msg=st.one_of(
        st.text(max_size=80),
        st.sampled_from(
            [
                "mapping values are not allowed here",
                "found character '\\t' that cannot start any token",
                "did not find expected key",
                "found duplicate key 'Front'",
                "scanner error at line 2",
                "expected <block end>, but found '?'",
            ]
        ),
    )
)
def test_humanize_error_is_total_and_deterministic(msg: str):
    """humanize_error never raises and returns a deterministic string."""
    out = humanize_error(msg)
    assert isinstance(out, str)
    assert out == humanize_error(msg)
    if msg:
        assert len(out) > 0


@settings(max_examples=80)
@given(
    eol=st.sampled_from(["\n", "\r\n"]),
    use_tabs=st.booleans(),
    split_card=st.booleans(),
    body=st.text(alphabet="abcde \n#*-`", max_size=40),
)
def test_fix_arete_file_idempotence_eol_and_body_preservation(
    eol: str,
    use_tabs: bool,
    split_card: bool,
    body: str,
):
    """fix_arete_file is idempotent, preserves line endings and body bytes, and reports truth."""
    indent = "\t" if use_tabs else "  "
    if split_card:
        card_lines = [
            f"{indent}- Front: What is 2+2?",
            f"{indent}- Back: 4",
        ]
    else:
        card_lines = [
            f"{indent}- Front: What is 2+2?",
            f"{indent}{indent}Back: 4",
        ]
    normalized_body = body.replace("\r\n", "\n").replace("\r", "\n").replace("\n", eol)
    lines = ["---", "arete: true", "deck: Math", "cards:", *card_lines, "---", normalized_body]
    raw = eol.join(lines)

    with TemporaryDirectory() as tmp:
        md = Path(tmp) / "note.md"
        md.write_bytes(raw.encode("utf-8"))

        first = fix_arete_file(md)
        after_first_bytes = md.read_bytes()
        after_first_text = after_first_bytes.decode("utf-8")

        # Line endings are preserved: LF files never gain CR; CRLF files keep CRLF throughout.
        if eol == "\n":
            assert b"\r" not in after_first_bytes
        else:
            assert b"\r\n" in after_first_bytes
            assert b"\n" not in after_first_bytes.replace(b"\r\n", b"")

        # Markdown body after closing `---` is preserved verbatim.
        body_sep = f"{eol}---{eol}"
        assert after_first_text.split(body_sep, 1)[1] == normalized_body

        # `still_has_errors` agrees exactly with `validate_arete_file`.
        assert first.still_has_errors == (not validate_arete_file(md).ok)

        # Second invocation is strictly idempotent.
        second = fix_arete_file(md)
        assert second.changed is False
        assert second.still_has_errors == first.still_has_errors
        assert md.read_bytes() == after_first_bytes


@settings(max_examples=80)
@given(
    raw_yaml=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789:- \t\n[]{}'\"#", max_size=80),
)
def test_validate_arete_file_never_crashes_on_arbitrary_frontmatter(raw_yaml: str):
    """validate_arete_file handles arbitrary malformed YAML frontmatter without raising."""
    content = f"---\n{raw_yaml}\n---\nBody text\n"
    with TemporaryDirectory() as tmp:
        md = Path(tmp) / "fuzz.md"
        md.write_text(content, encoding="utf-8")
        res = validate_arete_file(md)
        assert isinstance(res.ok, bool)
        if not res.ok:
            assert len(res.errors) >= 1
            for err in res.errors:
                assert "message" in err and isinstance(err["message"], str)
        else:
            # If validate_arete_file accepted it, validate_frontmatter must also succeed.
            parsed = validate_frontmatter(content)
            assert isinstance(parsed, dict)
