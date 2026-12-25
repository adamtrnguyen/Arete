"""Typed in-memory `StatsRepository` fake implementing the domain port."""

from __future__ import annotations

from collections.abc import Sequence

from arete.domain.stats.models import CardStatsAggregate, ReviewEntry
from arete.domain.stats.ports import StatsRepository


class FakeStatsRepository(StatsRepository):
    """In-memory `StatsRepository` double for service and CLI tests."""

    def __init__(
        self,
        card_stats: Sequence[CardStatsAggregate] = (),
        reviews: Sequence[ReviewEntry] = (),
        deck_params: dict[str, dict] | None = None,
    ) -> None:
        """Seed canned card stats, review history, and deck parameters."""
        self.card_stats = list(card_stats)
        self.reviews = list(reviews)
        self.deck_params = dict(deck_params or {})
        self.requested_nids: list[list[int]] = []
        self.requested_cids: list[list[int]] = []
        self.closed = False

    async def get_card_stats(self, nids: list[int]) -> list[CardStatsAggregate]:
        self.requested_nids.append(list(nids))
        return list(self.card_stats)

    async def get_review_history(self, cids: list[int]) -> list[ReviewEntry]:
        self.requested_cids.append(list(cids))
        return list(self.reviews)

    async def get_deck_params(self, deck_names: list[str]) -> dict[str, dict]:
        return {name: self.deck_params[name] for name in deck_names if name in self.deck_params}

    async def close(self) -> None:
        self.closed = True
