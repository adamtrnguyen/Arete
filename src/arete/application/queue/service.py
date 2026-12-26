"""Queue orchestration service.

Encapsulates the shared workflow:
    due cards -> map NIDs -> build queue -> topo sort -> create deck

The CLI delegates to this service
instead of duplicating the orchestration logic.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from arete.application.queue.builder import (
    QueueBuildResult,
    build_dynamic_queue,
    build_simple_queue,
)
from arete.application.queue.graph_resolver import build_graph, topological_sort, vault_relative
from arete.domain.constants import (
    DEFAULT_MAX_QUEUE_SIZE,
    DEFAULT_PREREQ_DEPTH,
    DEFAULT_QUEUE_DECK,
    QueueAlgo,
)
from arete.domain.graph import DependencyGraph
from arete.domain.interfaces import ContentCache, QueuePort
from arete.domain.reconciliation import allow_queue_card

logger = logging.getLogger(__name__)


@dataclass
class QueueItem:
    """A single card in the study queue with display metadata."""

    position: int
    id: str
    title: str
    file: str  # the note, vault-relative with "/" (what Obsidian's getAbstractFileByPath takes)
    is_prereq: bool


@dataclass
class QueueOrchestratorResult:
    """Rich result from the queue orchestration workflow.

    Contains everything the interface layers need to display results.
    """

    # Counts
    due_count: int = 0
    unmapped_count: int = 0

    # Algorithm used
    algo: QueueAlgo = "static"

    # Queue build result (from builder)
    build_result: QueueBuildResult | None = None

    # Enriched queue items (with titles and file paths)
    queue_items: list[QueueItem] = field(default_factory=list)

    # Deck creation
    deck_created: bool = False
    deck_name: str = ""
    deck_card_count: int = 0

    # Dry run flag
    dry_run: bool = False

    # Convenience accessors
    @property
    def prereq_count(self) -> int:
        return len(self.build_result.prereq_queue) if self.build_result else 0

    @property
    def main_count(self) -> int:
        return len(self.build_result.main_queue) if self.build_result else 0

    @property
    def missing_prereqs(self) -> list[str]:
        return self.build_result.missing_prereqs if self.build_result else []

    @property
    def dropped_prereqs(self) -> list[str]:
        return self.build_result.dropped_prereqs if self.build_result else []

    @property
    def cycles(self) -> list[list[str]]:
        return self.build_result.cycles if self.build_result else []

    @property
    def total_queued(self) -> int:
        return len(self.queue_items)


def _build_queue_items(
    combined: list[str],
    prereq_queue: list[str],
    graph: DependencyGraph,
    vault_root: Path,
    *,
    enrich: bool,
) -> list[QueueItem]:
    """Build display items for the ordered queue, optionally enriched with graph metadata."""
    prereq_set = set(prereq_queue)
    items: list[QueueItem] = []
    for idx, card_id in enumerate(combined, 1):
        node = graph.nodes.get(card_id) if enrich else None
        items.append(
            QueueItem(
                position=idx,
                id=card_id,
                title=node.title if node else card_id,
                file=vault_relative(node.file_path, vault_root) if node else "",
                is_prereq=card_id in prereq_set,
            )
        )
    return items


def _combine_queue_order(
    algo: QueueAlgo, build_result: QueueBuildResult, graph: DependencyGraph
) -> list[str]:
    """Return final ordered card IDs for either dynamic or static queue builds."""
    if algo == "dynamic" and build_result.ordered_queue:
        return build_result.ordered_queue
    all_ids = list(dict.fromkeys(build_result.prereq_queue + build_result.main_queue))
    return topological_sort(graph, all_ids)


async def _apply_queue_deck(
    anki: QueuePort,
    result: QueueOrchestratorResult,
    combined: list[str],
    *,
    deck: str | None,
    cross_deck: bool,
    deck_name: str,
    reschedule: bool,
    max_cards: int,
) -> None:
    """Create the filtered deck for `combined` and record its status on `result`."""
    scope_deck = deck if (deck and not cross_deck) else None
    made = await create_queue_deck(
        anki,
        combined,
        deck_name=deck_name,
        reschedule=reschedule,
        scope_deck=scope_deck,
        max_cards=max_cards,
    )
    if made.card_count:
        result.deck_created = made.ok
        result.deck_name = deck_name
        result.deck_card_count = made.card_count


async def build_study_queue(
    anki: QueuePort,
    vault_root: Path,
    *,
    deck: str | None = None,
    depth: int = DEFAULT_PREREQ_DEPTH,
    max_cards: int = DEFAULT_MAX_QUEUE_SIZE,
    include_new: bool = False,
    cross_deck: bool = False,
    algo: QueueAlgo = "static",
    dry_run: bool = False,
    deck_name: str = DEFAULT_QUEUE_DECK,
    reschedule: bool = True,
    enrich: bool = True,
    cache: ContentCache | None = None,
) -> QueueOrchestratorResult:
    """Fetch due cards, map them to Arete ids, build the queue, and create the filtered deck.

    `algo` is "static" (prerequisite order) or "dynamic" (ready frontier).
    `cross_deck` pulls prerequisites from other decks; `enrich` adds titles and files from
    the graph; `dry_run` creates no deck. The result holds everything an interface shows.
    """
    result = QueueOrchestratorResult(algo=algo, dry_run=dry_run)

    nids = await anki.get_due_cards(deck, include_new=include_new)
    result.due_count = len(nids)
    if not nids:
        return result

    arete_ids = await anki.map_nids_to_arete_ids(nids)
    result.unmapped_count = len(nids) - len(arete_ids)
    valid_ids = [aid for aid in arete_ids if aid]
    if not valid_ids:
        return result

    # When --deck is specified without --cross-deck, don't walk prerequisites outside the deck.
    effective_depth = depth if (not deck or cross_deck) else 0

    # One graph per request: the builder, the final sort and the enrich step share it.
    graph = build_graph(vault_root, cache=cache) if cache is not None else build_graph(vault_root)
    build_fn = build_dynamic_queue if algo == "dynamic" else build_simple_queue
    build_result = build_fn(
        vault_root=vault_root,
        due_card_ids=valid_ids,
        depth=effective_depth,
        max_cards=max_cards,
        graph=graph,
    )
    result.build_result = build_result

    combined = _combine_queue_order(algo, build_result, graph)
    result.queue_items = _build_queue_items(
        combined, build_result.prereq_queue, graph, vault_root, enrich=enrich
    )

    if not dry_run and combined:
        await _apply_queue_deck(
            anki,
            result,
            combined,
            deck=deck,
            cross_deck=cross_deck,
            deck_name=deck_name,
            reschedule=reschedule,
            max_cards=max_cards,
        )

    return result


@dataclass
class QueueDeckResult:
    """What `create_queue_deck` did: `ok`, a sentence for the user, and the cards it sent."""

    ok: bool
    message: str
    card_count: int = 0


async def create_queue_deck(
    anki: QueuePort,
    arete_ids: list[str],
    *,
    deck_name: str,
    reschedule: bool = True,
    scope_deck: str | None = None,
    max_cards: int | None = None,
) -> QueueDeckResult:
    """Fill the filtered deck `deck_name` with the cards of `arete_ids`, in that order.

    An id with no Anki card is skipped; with none left, no deck is made.
    When `scope_deck` is set, sibling cards outside that deck are excluded.
    When `max_cards` is set, at most `max_cards` Anki cards are included.
    """
    raw_cids = (
        await anki.get_card_ids_for_arete_ids(arete_ids, deck_name=scope_deck)
        if scope_deck is not None
        else await anki.get_card_ids_for_arete_ids(arete_ids)
    )
    limit = len(raw_cids) if max_cards is None else max(0, max_cards)
    cids: list[int] = []
    for cid in raw_cids:
        if cid and allow_queue_card(scope_deck is not None, True, len(cids), limit):
            cids.append(cid)
    if not cids:
        return QueueDeckResult(False, "No matching Anki cards found. Have you synced?")
    if not await anki.create_topo_deck(deck_name, cids, reschedule=reschedule):
        return QueueDeckResult(False, "Failed to create deck (check logs).", len(cids))
    return QueueDeckResult(True, f"Created deck '{deck_name}' with {len(cids)} cards.", len(cids))
