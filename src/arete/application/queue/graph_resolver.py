"""Graph resolver for building dependency graphs from vault files.

Parses YAML frontmatter to extract deps.requires and deps.related,
builds the full dependency graph, and provides traversal utilities.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any

from arete.application.utils.common import sanitize
from arete.application.utils.fs import iter_markdown_files
from arete.application.utils.text import frontmatter_slice, normalize_filename, parse_frontmatter
from arete.domain.graph import CardNode, DependencyGraph
from arete.domain.interfaces import ContentCache
from arete.domain.ownership import id_key, is_arete_id

if TYPE_CHECKING:
    import networkx as nx

# networkx is imported inside the functions that use it: every CLI command imports this
# module through the queue service, and most of them never touch a graph.

# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------


@dataclass
class CycleEntry:
    """A single card participating in a cycle."""

    card_id: str
    title: str
    file: str


@dataclass
class IsolatedEntry:
    """An isolated card with no deps in or out."""

    card_id: str
    title: str
    file: str


@dataclass
class UnresolvedEntry:
    """A card with unresolved dependency references."""

    card_id: str
    title: str
    file: str
    missing_refs: list[str]


@dataclass
class DuplicateIdEntry:
    """An Arete id used by more than one card: only the first one is in the graph."""

    card_id: str
    files: list[str]


@dataclass
class GraphHealthResult:
    """Structured result of a graph health check."""

    ok: bool
    total_nodes: int
    total_edges: int
    roots: int
    components: int
    cycles: list[list[CycleEntry]]
    isolated_nodes: list[IsolatedEntry]
    unresolved_refs: list[UnresolvedEntry]
    skipped_files: list[str] = field(default_factory=list)  # "path: error"
    duplicate_ids: list[DuplicateIdEntry] = field(default_factory=list)


logger = logging.getLogger(__name__)


_GRAPH_NOT_ARETE: dict[str, Any] = {"__not_arete__": True}


def _read_frontmatter_header(md_path: Path) -> str | None:
    """Stream-read only the YAML frontmatter block, stopping at the closing `---`."""
    with md_path.open("r", encoding="utf-8") as fh:
        first = fh.readline()
        if not first:
            return None
        first_clean = first.lstrip("\ufeff")
        if first_clean.rstrip("\n").strip() != "---":
            return None
        fm_lines: list[str] = []
        for line in fh:
            if line.rstrip("\n").rstrip() == "---":
                return f"---\n{''.join(fm_lines)}---\n"
            fm_lines.append(line)
    return None


def _cards_from_meta(meta: dict[str, Any]) -> list[Any] | None:
    if not meta or meta.get("arete") is not True:
        return None
    cards = meta.get("cards", [])
    return cards if isinstance(cards, list) else None


_CACHE_MISS = object()


def _lookup_graph_cache(md_path: Path, cache: ContentCache | None) -> tuple[Any, Any]:
    """Return `(stat_result, cached_cards_or_miss)` from `files` / `graph_files` cache."""
    if cache is None:
        return None, _CACHE_MISS
    try:
        st = md_path.stat()
        cached = cache.get_file_meta_by_stat(md_path, st.st_mtime, st.st_size)
        if cached is None:
            cached = cache.get_graph_meta_by_stat(md_path, st.st_mtime, st.st_size)
        if cached is not None:
            return st, None if cached == _GRAPH_NOT_ARETE else _cards_from_meta(cached)
        return st, _CACHE_MISS
    except Exception as e:
        logger.debug(f"Graph cache lookup skipped for {md_path}: {e}")
        return None, _CACHE_MISS


def _record_graph_cache(
    pending_cache: list[tuple[Path, dict[str, Any], float, int]] | None,
    md_path: Path,
    st: Any,
    meta: dict[str, Any],
) -> None:
    if st is not None and pending_cache is not None:
        pending_cache.append((md_path, meta, st.st_mtime, st.st_size))


def _parse_graph_file(
    md_path: Path,
    graph: DependencyGraph,
    *,
    cache: ContentCache | None = None,
    pending_cache: list[tuple[Path, dict[str, Any], float, int]] | None = None,
) -> list[Any] | None:
    """Read and validate frontmatter for one markdown file; record parse failures on `graph`."""
    st, hit = _lookup_graph_cache(md_path, cache)
    if hit is not _CACHE_MISS:
        return hit

    try:
        header = _read_frontmatter_header(md_path)
        if header is None or not _may_hold_cards(header):
            _record_graph_cache(pending_cache, md_path, st, _GRAPH_NOT_ARETE)
            return None
        meta, _ = parse_frontmatter(header)
    except Exception as e:
        logger.warning(f"Failed to parse {md_path}: {e}")
        graph.skipped_files.append((str(md_path), str(e)))
        return None
    if "__yaml_error__" in meta:
        err = str(meta["__yaml_error__"])
        logger.warning(f"Failed to parse {md_path}: {err}")
        graph.skipped_files.append((str(md_path), err))
        return None
    cards = _cards_from_meta(meta)
    _record_graph_cache(pending_cache, md_path, st, meta if cards is not None else _GRAPH_NOT_ARETE)
    return cards


def _index_card_entry(
    card: Any,
    md_path: Path,
    fkey: str,
    graph: DependencyGraph,
    first_by_key: dict[str, str],
    file_cards: dict[str, list[str]],
    card_file: dict[str, str],
    pending_deps: list[tuple[str, list[str], list[str]]],
) -> None:
    """Register one card node and its raw dependency lists for pass 2."""
    if not isinstance(card, dict):
        return
    card_id = sanitize(card.get("id", "")).strip()
    if not card_id:
        return
    raw_front = card.get("Front")
    raw_text = card.get("Text")
    if raw_front not in (None, ""):
        title = raw_front
    elif raw_text not in (None, ""):
        title = raw_text
    else:
        title = card_id
    node = CardNode(
        id=card_id,
        title=str(title)[:100],
        file_path=str(md_path),
        line_number=card.get("__line__", 1),
    )
    first_id = first_by_key.setdefault(id_key(card_id), card_id)
    if first_id != card_id or card_id in graph.nodes:
        first = graph.nodes[first_id].file_path
        files = graph.duplicate_ids.setdefault(first_id, [first])
        files.append(str(md_path))
        logger.warning(f"Duplicate Arete id {card_id} in {files}")
        return
    graph.add_node(node)
    file_cards[fkey].append(card_id)
    card_file[card_id] = fkey
    deps = card.get("deps", {})
    if isinstance(deps, dict):
        requires = _as_refs(deps.get("requires"), card_id, graph)
        related = _as_refs(deps.get("related"), card_id, graph)
        if requires or related:
            pending_deps.append((card_id, requires, related))


def _add_dep_edges(
    card_id: str,
    own_file: str | None,
    refs: list[str],
    add_edge: Callable[[str, str], None],
    card_file: dict[str, str],
    index: _FileIndex,
    graph: DependencyGraph,
) -> None:
    """Resolve one list of refs (`requires` or `related`) and add non-self edges."""
    for ref in refs:
        is_id_ref = is_arete_id(ref) or graph.canonical_id(ref) is not None
        for target_id in _resolve_reference(ref, card_id, index, graph):
            if target_id == card_id or (not is_id_ref and card_file.get(target_id) == own_file):
                continue
            add_edge(card_id, target_id)


def _link_pending_deps(
    pending_deps: list[tuple[str, list[str], list[str]]],
    card_file: dict[str, str],
    index: _FileIndex,
    graph: DependencyGraph,
) -> None:
    """Pass 2: resolve every card's dependency references into graph edges."""
    for card_id, requires, related in pending_deps:
        own_file = card_file.get(card_id)
        _add_dep_edges(card_id, own_file, requires, graph.add_requires, card_file, index, graph)
        _add_dep_edges(card_id, own_file, related, graph.add_related, card_file, index, graph)


def build_graph(vault_root: Path, *, cache: ContentCache | None = None) -> DependencyGraph:
    """Build a complete dependency graph from all markdown files in the vault.

    Scans for files with cards that have `id` and `deps` fields.

    Dependency references support two formats:
    - arete_XXX: Direct card ID lookup
    - basename: All cards in the file with that basename (e.g., "algebra" -> algebra.md)
    """
    graph = DependencyGraph()
    file_cards: dict[str, list[str]] = {}
    by_basename: dict[str, list[str]] = {}
    by_relpath: dict[str, str] = {}
    card_file: dict[str, str] = {}
    pending_deps: list[tuple[str, list[str], list[str]]] = []
    first_by_key: dict[str, str] = {}
    pending_cache: list[tuple[Path, dict[str, Any], float, int]] = []

    if cache is not None:
        try:
            cache.preload()
        except Exception as e:
            logger.debug(f"Graph cache preload skipped: {e}")

    for md_path in iter_markdown_files(vault_root):
        cards = _parse_graph_file(md_path, graph, cache=cache, pending_cache=pending_cache)
        if cards is None:
            continue
        fkey = str(md_path)
        file_cards.setdefault(fkey, [])
        by_basename.setdefault(normalize_filename(md_path.stem), []).append(fkey)
        rel_path = md_path.relative_to(vault_root)
        rel = md_path.stem if rel_path == Path(".") else rel_path.with_suffix("").as_posix()
        by_relpath[normalize_filename(rel)] = fkey
        for card in cards:
            _index_card_entry(
                card, md_path, fkey, graph, first_by_key, file_cards, card_file, pending_deps
            )

    if cache is not None and pending_cache:
        try:
            cache.set_graph_metas(pending_cache)
        except Exception as e:
            logger.debug(f"Graph cache write skipped: {e}")

    index = _FileIndex(file_cards, by_basename, by_relpath, vault_root)
    _link_pending_deps(pending_deps, card_file, index, graph)
    return graph


def _may_hold_cards(text: str) -> bool:
    """False only for a note whose frontmatter cannot set the `arete` key.

    In every YAML spelling of the key (plain, quoted, `arete :`) the word is in the
    frontmatter, except a double-quoted key with escapes, which needs a backslash there.
    Only the frontmatter is searched, so math in a note's body does not force a parse.
    """
    fm = frontmatter_slice(text)
    return fm is None or "arete" in fm or "\\" in fm


@dataclass
class _FileIndex:
    file_cards: dict[str, list[str]]
    by_basename: dict[str, list[str]]
    by_relpath: dict[str, str]
    vault_root: Path


def _as_refs(value: Any, card_id: str, graph: DependencyGraph) -> list[str]:
    """Normalize a `requires`/`related` value to a list of string refs.

    A scalar (`requires: Algebra`) counts as a one-item list and an int (`[2024]`, as YAML
    reads it) as its string. Anything that cannot be a reference is reported.
    """
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    refs: list[str] = []
    for item in items:
        if isinstance(item, (str, int, float)) and not isinstance(item, bool):
            refs.append(str(item))
        elif item is not None:
            graph.add_unresolved(card_id, f"malformed ref: {item!r}")
    return refs


def _resolve_reference(
    ref: str,
    card_id: str,
    index: _FileIndex,
    graph: DependencyGraph,
) -> list[str]:
    """Resolve a dependency reference to card ID(s).

    - arete_XXX: that card.
    - basename: all cards in the ONE file with that name. When several files share it,
      nothing is guessed: the ref is reported as ambiguous.
    - folder/basename: all cards in the file at that vault-relative path, which is how to
      pick one of several namesakes.

    Tracks unresolved references in the graph.
    """
    if is_arete_id(ref):
        canon = graph.canonical_id(ref)
        if canon is not None:
            return [canon]
        logger.warning(f"Dependency reference '{ref}' not found in graph")
        graph.add_unresolved(card_id, ref)
        return []

    if (canon := graph.canonical_id(ref)) is not None:
        return [canon]

    ref_normalized = normalize_filename(ref)
    if "/" in ref_normalized:
        path = index.by_relpath.get(ref_normalized.strip("/"))
        files = [path] if path else []
    else:
        files = index.by_basename.get(ref_normalized, [])

    if len(files) == 1:
        return index.file_cards[files[0]]
    if len(files) > 1:
        rels = sorted(Path(f).relative_to(index.vault_root).as_posix() for f in files)
        logger.warning(f"Dependency reference '{ref}' is ambiguous: {rels}")
        graph.add_unresolved(
            card_id, f"{ref} (ambiguous: {', '.join(rels)}; use a folder/name ref)"
        )
        return []
    logger.warning(f"Dependency reference '{ref}' - no file with basename '{ref}' found")
    graph.add_unresolved(card_id, ref)
    return []


def detect_cycles(graph: DependencyGraph) -> list[list[str]]:
    """Detect all cycles in the requires graph (including self-loops).

    Returns a list of strongly connected components (cycles).
    Each cycle is a list of card IDs that form a co-requisite group.
    """
    import networkx as nx

    if nx.is_directed_acyclic_graph(graph._graph):
        return []

    return [
        list(scc)
        for scc in nx.strongly_connected_components(graph._graph)
        if len(scc) > 1 or any(graph._graph.has_edge(n, n) for n in scc)
    ]


def find_isolated_nodes(graph: DependencyGraph) -> list[str]:
    """Find cards with no requires AND no dependents (completely disconnected)."""
    return [
        cid
        for cid in graph.nodes
        if not graph.get_prerequisites(cid) and not graph.get_dependents(cid)
    ]


def find_connected_components(graph: DependencyGraph) -> list[set[str]]:
    """Find connected components treating requires edges as undirected."""
    import networkx as nx

    # Build a graph that includes all nodes from graph.nodes
    # (some may only be in graph.nodes dict, not in _graph)
    g = graph._graph.copy()
    for nid in graph.nodes:
        if nid not in g:
            g.add_node(nid)

    components = [
        {n for n in comp if n in graph.nodes} for comp in nx.weakly_connected_components(g)
    ]
    return sorted([c for c in components if c], key=len, reverse=True)


def topological_sort(
    graph: DependencyGraph,
    card_ids: list[str],
) -> list[str]:
    """`card_ids` that are in `graph`, prerequisites before dependents.

    A cycle is kept together as one group; inside it, cards are ordered by depth in the
    vault graph, then by input order. Ids not in the graph are dropped.
    """
    import networkx as nx

    # Filter to only requested cards that exist (case-insensitively), keeping input order:
    # iterating a set would make the result depend on the hash seed.
    valid_ids = list(
        dict.fromkeys(canon for cid in card_ids if (canon := graph.canonical_id(cid)) is not None)
    )
    valid_set = set(valid_ids)

    # Build a fresh subgraph with only the requested nodes and their edges
    sub = nx.DiGraph()
    sub.add_nodes_from(valid_ids)
    for card_id in valid_ids:
        for prereq in graph.get_prerequisites(card_id):
            if prereq in valid_set:
                sub.add_edge(prereq, card_id)

    # Depth = longest path from any root, a proxy for "how advanced is this concept"
    # (correlates with chapter order). Computed over strongly connected components, so a
    # cycle elsewhere in the vault does not switch the tiebreaker off.
    depth = _component_depths(graph._graph)
    # Secondary tiebreaker: input order (preserves Anki scheduling among equals).
    id_order = {cid: i for i, cid in enumerate(valid_ids)}

    def key(n: str) -> tuple[int, int]:
        return depth.get(n, 0), id_order[n]

    # Collapse each cycle into one group: groups are sorted by dependency, so a cycle
    # cannot reorder prerequisites outside it, and only the cards inside a cycle are
    # ordered by the tiebreaker alone.
    cond = nx.condensation(sub)
    members = nx.get_node_attributes(cond, "members")
    if any(len(m) > 1 for m in members.values()):
        logger.warning("Cycle detected in card dependencies; ordering each cycle as a group")
    ordered: list[str] = []
    for group in nx.lexicographical_topological_sort(
        cond, key=lambda c: min(key(n) for n in members[c])
    ):
        ordered.extend(sorted(members[group], key=key))
    return ordered


def _component_depths(g: nx.DiGraph) -> dict[str, int]:
    """Longest-path depth of every node, with each cycle treated as a single node."""
    import networkx as nx

    cond = nx.condensation(g)
    members = nx.get_node_attributes(cond, "members")
    comp_depth: dict[int, int] = {}
    for c in nx.topological_sort(cond):
        preds = list(cond.predecessors(c))
        comp_depth[c] = (max(comp_depth[p] for p in preds) + 1) if preds else 0
    return {n: comp_depth[c] for c, ms in members.items() for n in ms}


# ---------------------------------------------------------------------------
# High-level analysis functions
# ---------------------------------------------------------------------------


def vault_relative(path: str, vault_root: PurePath) -> str:
    """`path` as the vault-relative string, with `/`, that every output names a note by.

    The same note gets the same string on every OS, `folder/Note.md`, which is the path
    Obsidian's API takes. `path` is read with the vault root's flavour (Windows or POSIX).
    A path outside the vault is returned as it is.
    """
    try:
        target = type(vault_root)(path)
        rel = target.relative_to(vault_root)
        return target.name if rel == type(vault_root)(".") else rel.as_posix()
    except ValueError:
        return path


def check_graph_health(vault_root: Path, *, cache: ContentCache | None = None) -> GraphHealthResult:
    """Build the vault graph and report cycles, isolated cards, unresolved refs and counts."""
    graph = build_graph(vault_root, cache=cache) if cache is not None else build_graph(vault_root)

    def rel(path: str) -> str:
        return vault_relative(path, vault_root)

    skipped = [f"{rel(path)}: {err}" for path, err in graph.skipped_files]
    cycles_raw = detect_cycles(graph)
    isolated_ids = find_isolated_nodes(graph)
    components = find_connected_components(graph)

    # Enrich cycles with titles/files
    enriched_cycles: list[list[CycleEntry]] = []
    for cycle in cycles_raw:
        enriched_cycles.append(
            [
                CycleEntry(
                    card_id=cid,
                    title=graph.nodes[cid].title if cid in graph.nodes else cid,
                    file=rel(graph.nodes[cid].file_path) if cid in graph.nodes else "unknown",
                )
                for cid in cycle
            ]
        )

    # Isolated nodes
    isolated_entries = [
        IsolatedEntry(
            card_id=cid,
            title=graph.nodes[cid].title,
            file=rel(graph.nodes[cid].file_path),
        )
        for cid in isolated_ids
    ]

    # Unresolved refs
    unresolved_entries: list[UnresolvedEntry] = []
    for cid, refs in graph.unresolved_refs.items():
        if refs and cid in graph.nodes:
            node = graph.nodes[cid]
            unresolved_entries.append(
                UnresolvedEntry(
                    card_id=cid,
                    title=node.title,
                    file=rel(node.file_path),
                    missing_refs=refs,
                )
            )

    # Root nodes: have dependents but no prerequisites
    roots = [
        cid for cid in graph.nodes if not graph.get_prerequisites(cid) and graph.get_dependents(cid)
    ]

    duplicates = [
        DuplicateIdEntry(card_id=cid, files=[rel(f) for f in files])
        for cid, files in sorted(graph.duplicate_ids.items())
    ]
    ok = len(cycles_raw) == 0 and len(unresolved_entries) == 0 and not skipped and not duplicates

    return GraphHealthResult(
        ok=ok,
        total_nodes=len(graph.nodes),
        total_edges=graph.edge_count,
        roots=len(roots),
        components=len(components),
        cycles=enriched_cycles,
        isolated_nodes=isolated_entries,
        unresolved_refs=unresolved_entries,
        skipped_files=skipped,
        duplicate_ids=duplicates,
    )


@dataclass
class GraphExportNode:
    """A card as the Obsidian plugin draws it; `file` is vault-relative, posix."""

    id: str
    title: str
    file: str
    line: int


@dataclass
class GraphExport:
    """The whole resolved graph, for clients that draw it instead of resolving it.

    Edges are `[card, target]`: `requires` points at the prerequisite. The Obsidian plugin
    reads this rather than resolving references itself, so the two cannot drift.
    """

    nodes: list[GraphExportNode]
    requires: list[list[str]]
    related: list[list[str]]
    cycles: list[list[str]]
    unresolved_refs: dict[str, list[str]]
    duplicate_ids: dict[str, list[str]]
    skipped_files: list[str]


def export_graph(vault_root: Path, *, cache: ContentCache | None = None) -> GraphExport:
    """Build the vault graph and flatten it for a client."""
    graph = build_graph(vault_root, cache=cache) if cache is not None else build_graph(vault_root)

    def rel(path: str) -> str:
        return vault_relative(path, vault_root)

    nodes = [
        GraphExportNode(id=n.id, title=n.title, file=rel(n.file_path), line=n.line_number)
        for n in graph.nodes.values()
    ]
    requires = [[cid, pre] for cid in graph.nodes for pre in graph.get_prerequisites(cid)]
    related = [[cid, rel_id] for cid in graph.nodes for rel_id in graph.get_related(cid)]
    return GraphExport(
        nodes=nodes,
        requires=requires,
        related=related,
        cycles=detect_cycles(graph),
        unresolved_refs={cid: refs for cid, refs in graph.unresolved_refs.items() if refs},
        duplicate_ids={cid: [rel(f) for f in files] for cid, files in graph.duplicate_ids.items()},
        skipped_files=[f"{rel(p)}: {err}" for p, err in graph.skipped_files],
    )
