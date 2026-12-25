"""Queue builder for dependency-aware study sessions.

Builds ordered study queues by:
1. Walking requires edges backward from due cards up to `depth` hops
2. Capping to `max_cards`, keeping the nearest prerequisites first
3. Topologically sorting for proper learning order
"""

import heapq
import logging
from dataclasses import dataclass, field
from pathlib import Path

from arete.application.queue.graph_resolver import build_graph, topological_sort
from arete.domain.constants import DEFAULT_MAX_QUEUE_SIZE, DEFAULT_PREREQ_DEPTH
from arete.domain.graph import DependencyGraph

logger = logging.getLogger(__name__)


def _canonical_due_ids(graph: DependencyGraph, due_card_ids: list[str]) -> list[str]:
    """Normalize due IDs to canonical vault casing, deduplicated in input order."""
    canonical: list[str] = []
    seen: set[str] = set()
    for raw_id in due_card_ids:
        canon = graph.canonical_id(raw_id)
        if canon is not None and canon not in seen:
            seen.add(canon)
            canonical.append(canon)
    return canonical


def _collect_prereq_distances(
    graph: DependencyGraph, canonical_due: list[str], depth: int
) -> tuple[dict[str, int], list[str]]:
    """Collect shortest hop distance for each prerequisite and any unresolved references."""
    distance: dict[str, int] = {}
    missing_prereqs: list[str] = []

    def _note_missing(card_id: str) -> None:
        for ref in graph.unresolved_refs.get(card_id, []):
            if ref not in missing_prereqs:
                missing_prereqs.append(ref)

    for card_id in canonical_due:
        _note_missing(card_id)
        for prereq_id, hops in _collect_prereqs(graph, card_id, depth).items():
            if prereq_id in graph.nodes:
                distance[prereq_id] = min(hops, distance.get(prereq_id, hops))
                _note_missing(prereq_id)

    for due_id in canonical_due:
        distance.pop(due_id, None)
    return distance, missing_prereqs


def build_simple_queue(
    vault_root: Path,
    due_card_ids: list[str],
    depth: int = DEFAULT_PREREQ_DEPTH,
    max_cards: int = DEFAULT_MAX_QUEUE_SIZE,
    graph: DependencyGraph | None = None,
) -> "QueueBuildResult":
    """Due cards plus their prerequisites within `depth` hops, each queue topologically sorted.

    `max_cards` bounds the queue. Due cards are never dropped; prerequisites fill the space
    left, nearest to a due card first, and the rest are reported in `dropped_prereqs`.
    `graph` is built from `vault_root` when the caller passes none.
    """
    from arete.application.queue.graph_resolver import detect_cycles

    if graph is None:
        graph = build_graph(vault_root)

    canonical_due = _canonical_due_ids(graph, due_card_ids)
    distance, missing_prereqs = _collect_prereq_distances(graph, canonical_due, depth)

    # The cap keeps the nearest prerequisites (ties by id, for a stable result) and
    # reports the rest as dropped.
    by_nearness = sorted(distance, key=lambda cid: (distance[cid], cid))
    room = max(0, max_cards - len(canonical_due))
    prereq_list, dropped_prereqs = by_nearness[:room], by_nearness[room:]

    # Topological sort both queues
    prereq_queue = topological_sort(graph, prereq_list)
    main_queue = topological_sort(graph, canonical_due)

    # Detect cycles
    cycles = detect_cycles(graph)

    return QueueBuildResult(
        prereq_queue=prereq_queue,
        main_queue=main_queue,
        missing_prereqs=missing_prereqs,
        cycles=cycles,
        dropped_prereqs=dropped_prereqs,
    )


@dataclass
class QueueBuildResult:
    """Result of queue building operation."""

    prereq_queue: list[str]  # Prerequisites to study first (topo sorted)
    main_queue: list[str]  # Original due cards (topo sorted)
    missing_prereqs: list[str]  # Referenced prereqs not found in graph
    cycles: list[list[str]]  # Co-requisite groups detected
    ordered_queue: list[str] | None = None  # Optional full ordering for advanced algorithms
    dropped_prereqs: list[str] = field(default_factory=list)  # Cut by max_cards, nearest kept


def build_dynamic_queue(
    vault_root: Path,
    due_card_ids: list[str],
    depth: int = DEFAULT_PREREQ_DEPTH,
    max_cards: int = DEFAULT_MAX_QUEUE_SIZE,
    graph: DependencyGraph | None = None,
) -> QueueBuildResult:
    """The cards of `build_simple_queue`, reordered by a ready frontier.

    Among cards whose prerequisites are placed, the next is the highest score: the due
    descendants it unlocks, with prerequisite/due priority bonuses; ties break by id.
    `graph` is built from `vault_root` when the caller passes none, once for both passes.
    """
    if graph is None:
        graph = build_graph(vault_root)
    base = build_simple_queue(
        vault_root=vault_root,
        due_card_ids=due_card_ids,
        depth=depth,
        max_cards=max_cards,
        graph=graph,
    )

    due_set = {canon for cid in due_card_ids if (canon := graph.canonical_id(cid)) is not None}
    candidates = [
        cid for cid in dict.fromkeys(base.prereq_queue + base.main_queue) if cid in graph.nodes
    ]

    ordered = _dynamic_frontier_order(
        graph=graph,
        candidate_ids=candidates,
        due_set=due_set,
    )

    prereq_queue = [cid for cid in ordered if cid not in due_set]
    main_queue = [cid for cid in ordered if cid in due_set]

    return QueueBuildResult(
        prereq_queue=prereq_queue,
        main_queue=main_queue,
        missing_prereqs=base.missing_prereqs,
        cycles=base.cycles,
        ordered_queue=ordered,
        dropped_prereqs=base.dropped_prereqs,
    )


def _collect_prereqs(graph: DependencyGraph, card_id: str, depth: int) -> dict[str, int]:
    """Prerequisites within `depth` hops of `card_id`, mapped to their shortest distance.

    Breadth-first, so a card reached first by a long path is still expanded from its
    shortest one and its own prerequisites inside the limit are kept.
    """
    distance: dict[str, int] = {card_id: 0}
    frontier = [card_id]
    while frontier:
        next_frontier = []
        for current in frontier:
            if distance[current] >= depth:
                continue
            for prereq_id in graph.get_prerequisites(current):
                if prereq_id not in distance:
                    distance[prereq_id] = distance[current] + 1
                    next_frontier.append(prereq_id)
        frontier = next_frontier
    del distance[card_id]
    return distance


def _build_candidate_subgraph(
    graph: DependencyGraph, valid: list[str]
) -> tuple[dict[str, int], dict[str, list[str]]]:
    """Compute prerequisite in-degrees and dependent adjacency lists within `valid`."""
    valid_set = set(valid)
    in_degree: dict[str, int] = dict.fromkeys(valid, 0)
    dependents: dict[str, list[str]] = {cid: [] for cid in valid}
    for cid in valid:
        for prereq_id in graph.get_prerequisites(cid):
            if prereq_id in valid_set:
                in_degree[cid] += 1
                dependents[prereq_id].append(cid)
    return in_degree, dependents


def _kahn_topo_order(
    valid: list[str],
    in_degree: dict[str, int],
    dependents: dict[str, list[str]],
) -> list[str] | None:
    """Single-pass lexical Kahn topological order, or None when the subgraph has a cycle."""
    remaining = dict(in_degree)
    ready = [cid for cid in valid if remaining[cid] == 0]
    heapq.heapify(ready)
    topo_order: list[str] = []
    while ready:
        node = heapq.heappop(ready)
        topo_order.append(node)
        for dep in dependents[node]:
            remaining[dep] -= 1
            if remaining[dep] == 0:
                heapq.heappush(ready, dep)
    return topo_order if len(topo_order) == len(valid) else None


def _compute_due_reach(
    valid: list[str],
    topo_order: list[str],
    dependents: dict[str, list[str]],
    due_set: set[str],
) -> dict[str, set[str]]:
    """Map each node to the downstream due cards it can unlock (including itself if due)."""
    due_reach: dict[str, set[str]] = {cid: set() for cid in valid}
    for node in reversed(topo_order):
        reach = {node} if node in due_set else set()
        for dep in dependents[node]:
            reach.update(due_reach[dep])
        due_reach[node] = reach
    return due_reach


def _frontier_score(card_id: str, due_reach: dict[str, set[str]], due_set: set[str]) -> float:
    """Priority score for a ready card: unlocked due descendants plus prereq/due tie-breakers."""
    unlock_score = float(len(due_reach[card_id]))
    prereq_bonus = 0.5 if (card_id not in due_set and unlock_score > 0) else 0.0
    due_bonus = 0.25 if card_id in due_set else 0.0
    return (2.0 * unlock_score) + prereq_bonus + due_bonus


def _pop_priority_order(
    valid: list[str],
    in_degree: dict[str, int],
    dependents: dict[str, list[str]],
    due_reach: dict[str, set[str]],
    due_set: set[str],
) -> list[str]:
    """Drain ready nodes highest-score first (ties by id) using a fixed-score heap."""
    remaining = dict(in_degree)
    ready = [
        (-_frontier_score(cid, due_reach, due_set), cid) for cid in valid if remaining[cid] == 0
    ]
    heapq.heapify(ready)
    ordered: list[str] = []

    while ready:
        _, node = heapq.heappop(ready)
        ordered.append(node)
        for dep in dependents[node]:
            remaining[dep] -= 1
            if remaining[dep] == 0:
                heapq.heappush(ready, (-_frontier_score(dep, due_reach, due_set), dep))
    return ordered


def _dynamic_frontier_order(
    graph: DependencyGraph,
    candidate_ids: list[str],
    due_set: set[str],
) -> list[str]:
    """Produce a deterministic frontier-based order for candidate cards."""
    if not candidate_ids:
        return []

    valid = [cid for cid in candidate_ids if cid in graph.nodes]
    in_degree, dependents = _build_candidate_subgraph(graph, valid)

    topo_order = _kahn_topo_order(valid, in_degree, dependents)
    if topo_order is None:
        logger.warning(
            "Dynamic queue candidate subgraph has cycles; falling back to topological_sort."
        )
        return topological_sort(graph, valid)

    due_reach = _compute_due_reach(valid, topo_order, dependents, due_set)
    # A card's score is fixed for the whole walk, so a heap keyed (-score, id) pops the
    # same card a full re-sort of the ready list would put first, ties by id included.
    return _pop_priority_order(valid, in_degree, dependents, due_reach, due_set)
