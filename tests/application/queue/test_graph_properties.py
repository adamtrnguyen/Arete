"""Property-based tests for dependency graph and topological sort."""

from collections import deque
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from arete.application.queue.builder import build_dynamic_queue, build_simple_queue
from arete.application.queue.graph_resolver import detect_cycles, topological_sort
from arete.domain.graph import CardNode, DependencyGraph


def _make_id(i: int) -> str:
    return f"arete_TEST{i:022d}"


def _make_graph(n: int, edges: list[tuple[str, str]]) -> tuple[DependencyGraph, list[str]]:
    """Build a DependencyGraph with n nodes and the given requires edges."""
    ids = [_make_id(i) for i in range(n)]
    graph = DependencyGraph()
    for cid in ids:
        graph.add_node(CardNode(id=cid, title=cid, file_path="test.md", line_number=1))
    for from_id, to_id in edges:
        graph.add_requires(from_id, to_id)  # from_id requires to_id
    return graph, ids


@st.composite
def dag_strategy(draw):
    """Generate a DAG: edges only go from higher index to lower (guarantees acyclic)."""
    n = draw(st.integers(min_value=1, max_value=20))
    ids = [_make_id(i) for i in range(n)]
    edges = []
    for i in range(n):
        for j in range(i):
            if draw(st.booleans()):
                edges.append((ids[i], ids[j]))  # i requires j
    return ids, edges


@given(dag=dag_strategy())
@settings(max_examples=100)
def test_topo_sort_preserves_all_ids(dag):
    """set(topo_sort(graph, ids)) == set(valid_ids) -- no cards lost or duplicated."""
    ids, edges = dag
    graph, _ = _make_graph(len(ids), edges)
    result = topological_sort(graph, ids)
    assert set(result) == set(ids)
    assert len(result) == len(ids)


@given(dag=dag_strategy())
@settings(max_examples=100)
def test_topo_sort_respects_edges(dag):
    """For every edge A->B (A requires B), B appears before A in result."""
    ids, edges = dag
    graph, _ = _make_graph(len(ids), edges)
    result = topological_sort(graph, ids)
    pos = {cid: i for i, cid in enumerate(result)}
    for from_id, to_id in edges:
        # from_id requires to_id, so to_id (prerequisite) must come first
        assert pos[to_id] < pos[from_id], (
            f"{to_id} (prereq) should appear before {from_id} (dependent)"
        )


def test_topo_sort_empty_input():
    graph, _ = _make_graph(0, [])
    assert topological_sort(graph, []) == []


def test_topo_sort_single_node():
    graph, ids = _make_graph(1, [])
    result = topological_sort(graph, ids)
    assert result == ids


def test_topo_sort_unknown_ids_filtered():
    """IDs not in graph are excluded from result."""
    graph, ids = _make_graph(2, [])
    result = topological_sort(graph, ids + ["arete_UNKNOWN00000000000000"])
    assert set(result) == set(ids)


def test_graph_add_requires_edge_direction():
    """add_requires(A, B) -> B is predecessor of A."""
    graph, ids = _make_graph(2, [])
    a, b = ids
    graph.add_requires(a, b)  # A requires B
    assert b in graph.get_prerequisites(a)
    assert a in graph.get_dependents(b)


def test_graph_prerequisites_consistent():
    """get_prerequisites(A) matches predecessors(A) in nx graph."""
    graph, ids = _make_graph(3, [])
    a, b, c = ids
    graph.add_requires(a, b)
    graph.add_requires(a, c)
    prereqs = set(graph.get_prerequisites(a))
    nx_preds = set(graph._graph.predecessors(a))
    assert prereqs == nx_preds


def test_detect_cycles_on_dag():
    """DAG -> no cycles detected."""
    ids = [_make_id(i) for i in range(5)]
    edges = [(ids[1], ids[0]), (ids[2], ids[1]), (ids[3], ids[2]), (ids[4], ids[3])]
    graph, _ = _make_graph(5, edges)
    cycles = detect_cycles(graph)
    assert cycles == []


def test_detect_cycles_on_cyclic():
    """A->B->A -> cycle detected containing both."""
    graph, ids = _make_graph(2, [])
    a, b = ids
    graph.add_requires(a, b)
    graph.add_requires(b, a)
    cycles = detect_cycles(graph)
    assert len(cycles) >= 1
    cycle_members = set()
    for cycle in cycles:
        cycle_members.update(cycle)
    assert a in cycle_members
    assert b in cycle_members


def test_detect_cycles_three_node_cycle():
    """A->B->C->A forms a cycle."""
    graph, ids = _make_graph(3, [])
    a, b, c = ids
    graph.add_requires(a, b)
    graph.add_requires(b, c)
    graph.add_requires(c, a)
    cycles = detect_cycles(graph)
    assert len(cycles) >= 1
    cycle_members = set()
    for cycle in cycles:
        cycle_members.update(cycle)
    assert {a, b, c} <= cycle_members


@st.composite
def _general_graph_strategy(draw):
    """Generate an arbitrary directed graph (cycles and self-loops allowed)."""
    n = draw(st.integers(min_value=1, max_value=12))
    ids = [_make_id(i) for i in range(n)]
    edges: list[tuple[str, str]] = []
    for i in range(n):
        for j in range(n):
            if draw(st.integers(0, 4)) == 0:
                edges.append((ids[i], ids[j]))
    return ids, edges


def _bfs_distances(graph: DependencyGraph, starts: list[str], depth: int) -> dict[str, int]:
    dist: dict[str, int] = {}
    queue: deque[tuple[str, int]] = deque((s, 0) for s in starts)
    visited = set(starts)
    while queue:
        node, d = queue.popleft()
        if d >= depth:
            continue
        for prereq in graph.get_prerequisites(node):
            if prereq not in visited:
                visited.add(prereq)
                dist[prereq] = d + 1
                queue.append((prereq, d + 1))
    return dist


@settings(max_examples=100, deadline=None)
@given(
    graph_data=_general_graph_strategy(),
    due_indices=st.lists(st.integers(0, 14), max_size=8),
    depth=st.integers(0, 4),
    max_cards=st.integers(0, 15),
    flip_case=st.booleans(),
)
def test_queue_builders_invariants_on_arbitrary_cyclic_graphs(
    graph_data, due_indices, depth, max_cards, flip_case
):
    ids, edges = graph_data
    graph, _ = _make_graph(len(ids), edges)
    raw_due = [
        (ids[i].lower() if flip_case and i % 2 else ids[i])
        if i < len(ids)
        else f"arete_MISSING{i:019d}"
        for i in due_indices
    ]

    simple = build_simple_queue(
        Path("/unused"), raw_due, depth=depth, max_cards=max_cards, graph=graph
    )
    dynamic = build_dynamic_queue(
        Path("/unused"), raw_due, depth=depth, max_cards=max_cards, graph=graph
    )

    valid_due = {ids[i] for i in due_indices if i < len(ids)}
    # 1. Every valid due card survives in main_queue, deduplicated, never dropped by max_cards.
    assert set(simple.main_queue) == valid_due
    assert len(simple.main_queue) == len(valid_due)
    assert len(simple.prereq_queue) == len(set(simple.prereq_queue))
    assert set(simple.prereq_queue).isdisjoint(valid_due)
    assert set(simple.prereq_queue).isdisjoint(simple.dropped_prereqs)
    assert set(simple.dropped_prereqs).isdisjoint(valid_due)

    # 2. Exact depth reachability and nearest-first cap enforcement.
    expected_dist = _bfs_distances(graph, sorted(valid_due), depth)
    assert set(simple.prereq_queue) | set(simple.dropped_prereqs) == set(expected_dist)
    room = max(0, max_cards - len(valid_due))
    assert len(simple.prereq_queue) == min(len(expected_dist), room)
    if simple.prereq_queue and simple.dropped_prereqs:
        max_kept = max(expected_dist[c] for c in simple.prereq_queue)
        min_dropped = min(expected_dist[c] for c in simple.dropped_prereqs)
        assert max_kept <= min_dropped

    # 3. Dynamic builder preserves exact card membership and orders all selected cards.
    assert set(dynamic.prereq_queue) == set(simple.prereq_queue)
    assert set(dynamic.main_queue) == set(simple.main_queue)
    assert dynamic.dropped_prereqs == simple.dropped_prereqs
    assert dynamic.ordered_queue is not None
    assert len(dynamic.ordered_queue) == len(simple.prereq_queue) + len(simple.main_queue)
    assert set(dynamic.ordered_queue) == set(simple.prereq_queue) | set(simple.main_queue)

    # 4. On acyclic graphs, dynamic ordering respects every selected prerequisite edge.
    if not simple.cycles:
        pos = {cid: i for i, cid in enumerate(dynamic.ordered_queue)}
        for dependent, prereq in edges:
            if dependent in pos and prereq in pos:
                assert pos[prereq] < pos[dependent]
