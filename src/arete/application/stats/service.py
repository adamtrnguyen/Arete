from collections import Counter

from arete.application.stats.metrics_calculator import MetricsCalculator
from arete.domain.stats.models import CardStatsAggregate, ReviewEntry
from arete.domain.stats.ports import StatsRepository


def _attach_reviews_and_backfill(stat: CardStatsAggregate, reviews: list[ReviewEntry]) -> None:
    """Attach review entries and backfill aggregates unavailable from AnkiConnect cardsInfo."""
    stat.reviews = reviews
    if not reviews:
        return
    if stat.last_review is None:
        stat.last_review = max(r.review_time for r in reviews)
    if not stat.answer_distribution:
        stat.answer_distribution = dict(Counter(r.rating for r in reviews))
    if stat.average_time_ms == 0:
        total_time = sum(r.time_ms for r in reviews)
        if total_time > 0:
            stat.average_time_ms = int(total_time / len(reviews))


class FsrsStatsService:
    """Application service for fetching and enriching card statistics using FSRS logic."""

    def __init__(self, repo: StatsRepository, calculator: MetricsCalculator):
        """Initialize FsrsStatsService."""
        self.repo = repo
        self.calculator = calculator

    async def get_enriched_stats(self, nids: list[int]):
        # 1. Fetch basic stats (one per card corresponding to NIDs)
        stats = await self.repo.get_card_stats(nids)
        if not stats:
            return []

        # 2. Fetch full review history for these cards
        cids = [s.card_id for s in stats]
        all_reviews = await self.repo.get_review_history(cids)
        reviews_by_cid: dict[int, list[ReviewEntry]] = {}
        for r in all_reviews:
            reviews_by_cid.setdefault(r.card_id, []).append(r)

        # 3. Fetch deck parameters for context
        deck_names = list({s.deck_name for s in stats})
        deck_params = await self.repo.get_deck_params(deck_names)

        # 4. Enrich each card
        results = []
        for s in stats:
            _attach_reviews_and_backfill(s, reviews_by_cid.get(s.card_id, []))
            results.append(self.calculator.enrich(s, deck_params.get(s.deck_name)))
        return results

    async def close(self) -> None:
        """Release underlying stats repository resources."""
        await self.repo.close()
