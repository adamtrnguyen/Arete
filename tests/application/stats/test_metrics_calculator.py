"""MetricsCalculator.enrich: the derived numbers the stats dashboard shows."""

import time

import pytest

from arete.application.stats.metrics_calculator import MetricsCalculator
from arete.domain.stats.models import CardStatsAggregate, FsrsMemoryState, ReviewEntry

DAY = 86400


def days_ago(n: float) -> int:
    return int(time.time() - n * DAY)


def review(rating=3, interval=10.0, last_interval=5.0, stability=None, retrievability=None):
    return ReviewEntry(
        card_id=1,
        review_time=0,
        rating=rating,
        interval=interval,
        last_interval=last_interval,
        stability=stability,
        retrievability=retrievability,
    )


def card(
    *,
    stability=None,
    last_review=None,
    interval=10,
    reps=5,
    lapses=1,
    reviews=(),
    decay=None,
    desired_retention=None,
):
    return CardStatsAggregate(
        card_id=1,
        note_id=1,
        deck_name="Default",
        lapses=lapses,
        ease=2500,
        interval=interval,
        due=0,
        reps=reps,
        fsrs=FsrsMemoryState(
            stability=stability,
            difficulty=0.5,
            decay=decay,
            desired_retention=desired_retention,
        )
        if stability is not None
        else None,
        last_review=last_review,
        reviews=list(reviews),
    )


def enrich(c, params=None):
    return MetricsCalculator().enrich(c, params)


# --- retrievability ---


def test_retrievability_is_90_percent_after_one_stability_period():
    e = enrich(card(stability=10.0, last_review=days_ago(10)))
    assert e.current_retrievability == pytest.approx(0.9, abs=1e-3)


@pytest.mark.parametrize(
    "stability,last_review",
    [(0.0, "recent"), (-3.0, "recent"), (10.0, None), (None, "recent")],
    ids=["zero-stability", "negative-stability", "never-reviewed", "no-fsrs"],
)
def test_retrievability_is_unknown_without_usable_inputs(stability, last_review):
    last = days_ago(1) if last_review == "recent" else None
    assert enrich(card(stability=stability, last_review=last)).current_retrievability is None


# --- lapse rate, adherence, overdue ---


def test_lapse_rate_is_lapses_over_reps_and_none_for_unreviewed_cards():
    assert enrich(card(lapses=2, reps=8)).lapse_rate == 0.25
    assert enrich(card(lapses=0, reps=0)).lapse_rate is None


def test_schedule_adherence_is_interval_over_stability():
    assert enrich(card(stability=20.0, interval=10)).schedule_adherence == 0.5


@pytest.mark.parametrize("stability,interval", [(0.0, 10), (20.0, 0), (None, 10)])
def test_schedule_adherence_is_unknown_without_stability_or_interval(stability, interval):
    assert enrich(card(stability=stability, interval=interval)).schedule_adherence is None


def test_days_overdue_is_negative_before_due_and_positive_after():
    assert enrich(card(last_review=days_ago(10), interval=4)).days_overdue == 6
    # int() truncates toward zero, so a second ticking over between the two clock reads
    # can turn -4 into -3.
    assert enrich(card(last_review=days_ago(1), interval=5)).days_overdue in (-4, -3)


def test_days_overdue_is_unknown_for_unreviewed_or_zero_interval_cards():
    assert enrich(card(last_review=None, interval=4)).days_overdue is None
    assert enrich(card(last_review=days_ago(3), interval=0)).days_overdue is None


# --- volatility ---


def test_volatility_is_population_variance_of_recent_stabilities():
    reviews = [review(stability=s) for s in (1.0, 2.0, 3.0)]
    assert enrich(card(reviews=reviews)).volatility == pytest.approx(2 / 3)


def test_volatility_looks_only_at_the_last_ten_reviews():
    old_outliers = [review(stability=1000.0) for _ in range(5)]
    steady = [review(stability=4.0) for _ in range(10)]
    assert enrich(card(reviews=old_outliers + steady)).volatility == 0.0


def test_volatility_needs_three_reviews():
    reviews = [review(stability=1.0), review(stability=9.0)]
    assert enrich(card(reviews=reviews)).volatility is None


def test_volatility_falls_back_to_interval_variance_without_stability_history():
    reviews = [review(interval=i) for i in (2.0, 4.0, 6.0)]
    assert enrich(card(reviews=reviews)).volatility == pytest.approx(8 / 3)


def test_volatility_falls_back_to_intervals_when_only_one_review_has_stability():
    reviews = [review(interval=2.0, stability=5.0), review(interval=4.0), review(interval=6.0)]
    assert enrich(card(reviews=reviews)).volatility == pytest.approx(8 / 3)


def test_volatility_is_zero_when_every_interval_is_zero():
    reviews = [review(interval=0.0) for _ in range(3)]
    assert enrich(card(reviews=reviews)).volatility == 0.0


# --- press fatigue ---


def test_press_fatigue_is_hard_over_hard_plus_good():
    reviews = [review(rating=2), review(rating=3), review(rating=3), review(rating=3)]
    assert enrich(card(reviews=reviews)).press_fatigue == 0.25


def test_press_fatigue_ignores_again_and_easy():
    reviews = [review(rating=1), review(rating=4), review(rating=2)]
    assert enrich(card(reviews=reviews)).press_fatigue == 1.0


def test_press_fatigue_is_unknown_with_no_hard_or_good_presses():
    assert enrich(card(reviews=[review(rating=1), review(rating=4)])).press_fatigue is None
    assert enrich(card(reviews=[])).press_fatigue is None


def test_press_fatigue_uses_a_window_of_the_last_twenty_reviews():
    old_hard = [review(rating=2) for _ in range(30)]
    recent_good = [review(rating=3) for _ in range(20)]
    assert enrich(card(reviews=old_hard + recent_good)).press_fatigue == 0.0


# --- overlearning ---


def test_overlearning_flags_a_long_stability_card_reviewed_too_soon():
    r1 = ReviewEntry(card_id=1, review_time=days_ago(2), rating=3, interval=100, last_interval=90)
    r2 = ReviewEntry(card_id=1, review_time=days_ago(1), rating=3, interval=101, last_interval=100)
    assert enrich(card(stability=100.0, last_review=days_ago(1), reviews=[r1, r2])).is_overlearning


def test_overlearning_flags_high_retrievability_at_latest_review():
    r = review(retrievability=0.99)
    assert enrich(card(stability=100.0, last_review=days_ago(1), reviews=[r])).is_overlearning


def test_overlearning_not_triggered_solely_by_recent_last_review():
    """A card reviewed yesterday on a normal 100-day schedule is not overlearning."""
    r1 = ReviewEntry(card_id=1, review_time=days_ago(100), rating=3, interval=100, last_interval=90)
    r2 = ReviewEntry(card_id=1, review_time=days_ago(1), rating=3, interval=200, last_interval=100)
    assert (
        enrich(card(stability=100.0, last_review=days_ago(1), reviews=[r1, r2])).is_overlearning
        is False
    )


@pytest.mark.parametrize(
    "stability,last_review",
    [
        (50.0, 1),  # stability under 90 days
        (100.0, 20),  # no reviews showing premature review
        (100.0, None),  # never reviewed
    ],
)
def test_overlearning_is_not_flagged_otherwise(stability, last_review):
    last = days_ago(last_review) if last_review else None
    assert enrich(card(stability=stability, last_review=last)).is_overlearning is False


def test_overlearning_is_false_without_fsrs():
    assert enrich(card(last_review=days_ago(1))).is_overlearning is False


def test_difficulty_zero_is_preserved_not_turned_into_none():
    c = CardStatsAggregate(
        card_id=1,
        note_id=1,
        deck_name="Default",
        lapses=0,
        ease=2500,
        interval=10,
        due=0,
        reps=5,
        fsrs=FsrsMemoryState(stability=10.0, difficulty=0.0),
        last_review=days_ago(1),
    )
    assert enrich(c).difficulty == 0.0


# --- history flags and deck parameters ---


def test_fsrs_history_missing_only_when_reviews_exist_without_any_stability():
    assert enrich(card(reviews=[review()])).fsrs_history_missing is True
    assert enrich(card(reviews=[review(stability=3.0)])).fsrs_history_missing is False
    assert enrich(card(reviews=[])).fsrs_history_missing is False


def test_ret_at_review_comes_from_the_latest_review():
    reviews = [review(retrievability=0.7), review(retrievability=0.95)]
    assert enrich(card(reviews=reviews)).ret_at_review == 0.95
    assert enrich(card(reviews=[])).ret_at_review is None


def test_deck_parameters_are_carried_through():
    e = enrich(card(), {"desired_retention": 0.9, "weights": [1.0, 2.0]})
    assert e.desired_retention == 0.9
    assert e.weights == [1.0, 2.0]
    bare = enrich(card())
    assert bare.desired_retention is None
    assert bare.weights == []


# --- FSRS-6 power-law decay & desired-retention schedule adherence ---


def test_retrievability_uses_fsrs6_power_law_for_overdue_card():
    """At t = 5S with default FSRS-6 decay (0.1542), R is ~76.1% (not exponential 59.0%)."""
    e = enrich(card(stability=10.0, last_review=days_ago(50)))
    expected = (1.0 + (0.9 ** (-1.0 / 0.1542) - 1.0) * 5.0) ** (-0.1542)
    assert e.current_retrievability == pytest.approx(expected, abs=1e-3)
    assert e.current_retrievability > 0.75


def test_retrievability_prefers_card_decay_over_deck_weights():
    """Per-card FSRS-6 decay takes precedence over deck weights."""
    weights_21 = [0.5] * 20 + [0.15]
    c = card(stability=10.0, last_review=days_ago(50), decay=0.3)
    e = enrich(c, {"weights": weights_21})
    expected = (1.0 + (0.9 ** (-1.0 / 0.3) - 1.0) * 5.0) ** (-0.3)
    assert e.current_retrievability == pytest.approx(expected, abs=1e-3)


@pytest.mark.parametrize(
    ("weights", "expected_decay"),
    [
        ([0.4] * 20 + [0.2], 0.2),  # FSRS-6 21 weights -> weights[20]
        ([0.4] * 19, 0.5),  # FSRS-5 19 weights -> fixed 0.5
        ([0.4] * 17, 0.5),  # FSRS-4.5 17 weights -> fixed 0.5
        ([], 0.1542),  # no weights -> FSRS-6 default
    ],
    ids=["fsrs6-21w", "fsrs5-19w", "fsrs45-17w", "default-fsrs6"],
)
def test_retrievability_resolves_decay_from_deck_weights(weights, expected_decay):
    e = enrich(card(stability=10.0, last_review=days_ago(50)), {"weights": weights})
    expected = (1.0 + (0.9 ** (-1.0 / expected_decay) - 1.0) * 5.0) ** (-expected_decay)
    assert e.current_retrievability == pytest.approx(expected, abs=1e-3)
    assert e.decay == pytest.approx(expected_decay)


def test_decay_is_none_without_fsrs_state():
    assert enrich(card(stability=None)).decay is None


def test_schedule_adherence_uses_deck_desired_retention():
    """At desired_retention=0.85 (FSRS-6 default decay), predicted_ivl for S=10 is ~19.06d."""
    factor = 0.9 ** (-1.0 / 0.1542) - 1.0
    predicted = (10.0 / factor) * (0.85 ** (-1.0 / 0.1542) - 1.0)
    e = enrich(card(stability=10.0, interval=19), {"desired_retention": 0.85})
    assert e.schedule_adherence == pytest.approx(19.0 / predicted, rel=1e-6)
    assert e.schedule_adherence == pytest.approx(1.0, abs=0.01)


def test_schedule_adherence_prefers_card_desired_retention_over_deck():
    """Per-card desired_retention overrides deck_params desired_retention."""
    factor = 0.9 ** (-1.0 / 0.2) - 1.0
    predicted = (10.0 / factor) * (0.85 ** (-1.0 / 0.2) - 1.0)
    c = card(stability=10.0, interval=19, decay=0.2, desired_retention=0.85)
    e = enrich(c, {"desired_retention": 0.9})
    assert e.desired_retention == 0.85
    assert e.schedule_adherence == pytest.approx(19.0 / predicted, rel=1e-6)
