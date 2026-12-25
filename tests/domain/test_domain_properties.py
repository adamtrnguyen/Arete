"""Property-based tests for pure domain identity, ownership, note types, graph, and search."""

from __future__ import annotations

import re

from hypothesis import given, settings
from hypothesis import strategies as st

from arete.domain.graph import CardNode, DependencyGraph
from arete.domain.identity import first_field_key
from arete.domain.note_types import FIELD_PARTNERS, map_note_type_fields
from arete.domain.ownership import group_duplicate_ids, id_key, is_arete_id
from arete.infrastructure.anki.search import escape, search_term

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZabcdefghjkmnpqrstvwxyz"
_FORBIDDEN_CROCKFORD = "ILOUilou"
_FIELD_POOL = ["Front", "Back", "Text", "Back Extra", "Hint", "Source", "Notes", "Extra"]


# ---------------------------------------------------------------------------
# Ownership & Arete ID validation
# ---------------------------------------------------------------------------


@settings(max_examples=150)
@given(
    prefix=st.sampled_from(["arete_", "ARETE_", "Arete_"]),
    body=st.text(alphabet=_CROCKFORD, min_size=26, max_size=26),
)
def test_is_arete_id_accepts_every_valid_crockford_ulid_regardless_of_case(
    prefix: str, body: str
) -> None:
    assert is_arete_id(prefix + body) is True


@settings(max_examples=150)
@given(
    bad_char=st.sampled_from(list(_FORBIDDEN_CROCKFORD)),
    pos=st.integers(min_value=0, max_value=25),
    body=st.text(alphabet=_CROCKFORD, min_size=26, max_size=26),
)
def test_is_arete_id_rejects_forbidden_crockford_characters(
    bad_char: str, pos: int, body: str
) -> None:
    corrupted = body[:pos] + bad_char + body[pos + 1 :]
    assert is_arete_id(f"arete_{corrupted}") is False


@settings(max_examples=150)
@given(
    length=st.integers(min_value=0, max_value=40).filter(lambda n: n != 26),
)
def test_is_arete_id_rejects_non_26_char_bodies(length: int) -> None:
    assert is_arete_id("arete_" + "0" * length) is False


@settings(max_examples=150)
@given(
    entries=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=100),
            st.sampled_from(
                [
                    "arete_01ARZ3NDEKTSV4RRFFQ69G5FAV",
                    "ARETE_01arz3ndektsv4rrffq69g5fav",
                    "arete_01BRZ3NDEKTSV4RRFFQ69G5FAV",
                    "arete_01CRZ3NDEKTSV4RRFFQ69G5FAV",
                ]
            ),
        ),
        max_size=20,
    )
)
def test_group_duplicate_ids_conserves_entries_and_casefolds(
    entries: list[tuple[int, str]],
) -> None:
    grouped = group_duplicate_ids(entries)

    # Every returned group has >= 2 items sharing the same casefolded key in original order.
    for key, items in grouped.items():
        assert len(items) >= 2
        assert all(id_key(raw) == key for _, raw in items)
        expected = [entry for entry in entries if id_key(entry[1]) == key]
        assert items == expected

    # Conservation: every entry is either in a duplicate group or uniquely keyed.
    all_keys = [id_key(raw) for _, raw in entries]
    unique_count = sum(1 for k in set(all_keys) if all_keys.count(k) == 1)
    assert sum(len(items) for items in grouped.values()) + unique_count == len(entries)


# ---------------------------------------------------------------------------
# Note-type field mapping
# ---------------------------------------------------------------------------


@settings(max_examples=200)
@given(
    old_fields=st.lists(st.sampled_from(_FIELD_POOL), min_size=0, max_size=6, unique=True),
    new_fields=st.lists(st.sampled_from(_FIELD_POOL), min_size=0, max_size=6, unique=True),
)
def test_map_note_type_fields_invariants(old_fields: list[str], new_fields: list[str]) -> None:
    mapping = map_note_type_fields(old_fields, new_fields)

    assert len(mapping) == len(new_fields)
    # Every mapped index is valid or -1, and no old field feeds two new fields (injectivity).
    non_neg = [idx for idx in mapping if idx >= 0]
    assert all(0 <= idx < len(old_fields) for idx in non_neg)
    assert len(non_neg) == len(set(non_neg))

    # Exact-name match always wins over partner fallback.
    for i, name in enumerate(new_fields):
        if name in old_fields:
            assert mapping[i] == old_fields.index(name)

    # Partner fallback fills unmatched slots whenever the partner exists and is unclaimed.
    exact_taken = {old_fields.index(name) for name in new_fields if name in old_fields}
    for i, name in enumerate(new_fields):
        if name in old_fields:
            continue
        partner = FIELD_PARTNERS.get(name)
        if partner is not None and partner in old_fields:
            p_idx = old_fields.index(partner)
            if p_idx not in exact_taken:
                assert mapping[i] == p_idx


@settings(max_examples=100)
@given(fields=st.lists(st.sampled_from(_FIELD_POOL), min_size=0, max_size=6, unique=True))
def test_map_note_type_fields_is_identity_on_same_schema(fields: list[str]) -> None:
    assert map_note_type_fields(fields, fields) == list(range(len(fields)))


# ---------------------------------------------------------------------------
# First-field content key
# ---------------------------------------------------------------------------


@settings(max_examples=200)
@given(text=st.text(max_size=80))
def test_first_field_key_is_idempotent(text: str) -> None:
    once = first_field_key(text)
    assert first_field_key(once) == once
    assert once == once.strip()
    assert "  " not in once


@settings(max_examples=150)
@given(
    plain=st.text(
        alphabet=st.characters(blacklist_characters="<>{}"),
        min_size=1,
        max_size=40,
    ),
    cloze_n=st.integers(min_value=1, max_value=9),
    tag=st.sampled_from(["p", "b", "em", "div", "span"]),
)
def test_first_field_key_ignores_html_and_cloze_wrappers(
    plain: str, cloze_n: int, tag: str
) -> None:
    wrapped = f"<{tag}>{{{{c{cloze_n}::{plain}}}}}</{tag}>"
    assert first_field_key(wrapped) == first_field_key(plain)


# ---------------------------------------------------------------------------
# Anki search escaping
# ---------------------------------------------------------------------------


def _unescape_anki(escaped: str) -> tuple[str, list[str]]:
    """Parse an escaped Anki string, returning (original, any unescaped specials found)."""
    out: list[str] = []
    unescaped_specials: list[str] = []
    i = 0
    while i < len(escaped):
        ch = escaped[i]
        if ch == "\\":
            if i + 1 >= len(escaped):
                unescaped_specials.append("\\")
                break
            out.append(escaped[i + 1])
            i += 2
        else:
            if ch in '"*_':
                unescaped_specials.append(ch)
            out.append(ch)
            i += 1
    return "".join(out), unescaped_specials


@settings(max_examples=250)
@given(
    key=st.sampled_from(["deck", "note", "tag"]),
    name=st.text(
        alphabet=st.sampled_from(list('abcXYZ019 \\"*_:()[]{}/-日本語')),
        max_size=40,
    ),
)
def test_search_escape_roundtrips_and_leaves_zero_unescaped_specials(key: str, name: str) -> None:
    escaped = escape(name)
    recovered, bad = _unescape_anki(escaped)
    assert bad == []
    assert recovered == name

    term = search_term(key, name)
    assert term.startswith(f'"{key}:')
    assert term.endswith('"')
    inner = term[len(f'"{key}:') : -1]
    assert inner == escaped
    # No unescaped quote may appear inside the outer quotes.
    assert re.search(r'(?<!\\)(?:\\\\)*"', inner) is None


# ---------------------------------------------------------------------------
# DependencyGraph canonical_id & edge idempotence
# ---------------------------------------------------------------------------


@settings(max_examples=100)
@given(
    n=st.integers(min_value=1, max_value=12),
    edge_pairs=st.lists(
        st.tuples(st.integers(0, 11), st.integers(0, 11)),
        max_size=25,
    ),
)
def test_dependency_graph_canonical_id_and_edge_dedup(
    n: int, edge_pairs: list[tuple[int, int]]
) -> None:
    ids = [f"arete_01GRAPHNODE{i:017d}" for i in range(n)]
    graph = DependencyGraph()
    for cid in ids:
        graph.add_node(CardNode(id=cid, title=cid, file_path="n.md", line_number=1))

    # Case-insensitive lookup always resolves to canonical spelling.
    for cid in ids:
        assert graph.canonical_id(cid) == cid
        assert graph.canonical_id(cid.lower()) == cid
        assert graph.canonical_id(cid.upper()) == cid

    # Direct mutation of `graph.nodes` heals its index on lookup.
    extra_id = "arete_01DIRECTMUTATION0000000000"
    graph.nodes[extra_id] = CardNode(id=extra_id, title="extra", file_path="m.md", line_number=1)
    assert graph.canonical_id(extra_id.lower()) == extra_id
    assert graph.canonical_id("arete_01MISSINGNODE0000000000000") is None

    # Duplicate `add_requires` calls never duplicate edges.
    valid_pairs = {(ids[a], ids[b]) for a, b in edge_pairs if a < n and b < n}
    for a, b in edge_pairs:
        if a < n and b < n:
            graph.add_requires(ids[a], ids[b])
            graph.add_requires(ids[a], ids[b])
    assert graph.edge_count == len(valid_pairs)
