"""Z3 symbolic proofs and Hypothesis fuzzers for FSRS statistics calculations."""

from __future__ import annotations

import math

import pytest
import z3 as z
from hypothesis import given, settings
from hypothesis import strategies as st

from arete.application.stats.metrics_calculator import (
    DEFAULT_FSRS6_DECAY,
    DEFAULT_RETENTION,
    FSRS5_DECAY,
    MetricsCalculator,
    _forgetting_curve,
    _predicted_interval,
    _resolve_decay,
    _resolve_desired_retention,
)
from arete.domain.stats.models import CardStatsAggregate, FsrsMemoryState, ReviewEntry
from tests.verification.test_proofs import prove

# ---------------------------------------------------------------------------
# Z3 symbolic proofs
# ---------------------------------------------------------------------------


def test_z3_overlearning_gate():
    """Prove overlearning never fires on immature cards, empty logs, or negative timestamp gaps."""
    has_fsrs, has_reviews, has_prev, has_ret = z.Bools("has_fsrs has_reviews has_prev has_ret")
    stability, ret, gap_days, curve_ret = z.Reals("stability ret gap_days curve_ret")

    flagged = z.If(
        z.Or(z.Not(has_fsrs), stability < 90, z.Not(has_reviews)),
        False,
        z.If(
            has_ret,
            ret > z.RealVal("0.98"),
            z.If(
                z.Or(z.Not(has_prev), gap_days < 0),
                False,
                z.And(curve_ret > z.RealVal("0.98"), gap_days < stability * z.RealVal("0.1")),
            ),
        ),
    )

    prove("immature cards never flag overlearning", [stability < 90], z.Not(flagged))
    prove("cards without FSRS state never flag", [z.Not(has_fsrs)], z.Not(flagged))
    prove("cards without review history never flag", [z.Not(has_reviews)], z.Not(flagged))
    prove(
        "single review without revlog retrievability never flags",
        [z.Not(has_ret), z.Not(has_prev)],
        z.Not(flagged),
    )
    prove(
        "out-of-order negative timestamp gap never flags",
        [z.Not(has_ret), gap_days < 0],
        z.Not(flagged),
    )
    prove(
        "mature card reviewed at >98% recorded retrievability flags",
        [has_fsrs, stability >= 90, has_reviews, has_ret, ret > z.RealVal("0.98")],
        flagged,
    )


def test_z3_decay_precedence():
    """Prove 4-tier decay precedence always resolves to a strictly positive exponent."""
    has_card_d, has_w20 = z.Bools("has_card_d has_w20")
    card_d, w20 = z.Reals("card_d w20")
    n_weights = z.Int("n_weights")

    card_ok = z.And(has_card_d, card_d > 0)
    w20_ok = z.And(n_weights >= 21, has_w20, w20 > 0)
    fsrs5 = z.Or(n_weights == 17, n_weights == 19)

    resolved = z.If(
        card_ok,
        card_d,
        z.If(w20_ok, w20, z.If(fsrs5, z.RealVal("0.5"), z.RealVal("0.1542"))),
    )
    pre = [n_weights >= 0]
    prove("resolved decay is always strictly positive", pre, resolved > 0)
    prove("per-card decay takes precedence over deck weights", pre + [card_ok], resolved == card_d)
    prove(
        "deck FSRS-6 w[20] beats FSRS-5 and default when card decay absent",
        pre + [z.Not(card_ok), w20_ok],
        resolved == w20,
    )
    prove(
        "FSRS-5 17/19-weight decks resolve to 0.5",
        pre + [z.Not(card_ok), fsrs5],
        resolved == z.RealVal("0.5"),
    )


def test_z3_press_fatigue_and_lapse_rate_bounds():
    """Prove ratio metrics stay within their mathematical domains whenever defined."""
    hard, good, lapses, reps = z.Ints("hard good lapses reps")
    total = hard + good
    fatigue = z.ToReal(hard) / z.ToReal(total)
    prove(
        "press fatigue lies in [0, 1]",
        [hard >= 0, good >= 0, total > 0],
        z.And(fatigue >= 0, fatigue <= 1),
    )
    prove(
        "press fatigue is 0 iff no Hard presses",
        [hard >= 0, good >= 0, total > 0],
        (fatigue == 0) == (hard == 0),
    )
    prove(
        "press fatigue is 1 iff no Good presses",
        [hard >= 0, good >= 0, total > 0],
        (fatigue == 1) == (good == 0),
    )

    lapse_rate = z.ToReal(lapses) / z.ToReal(reps)
    prove("lapse rate is non-negative", [lapses >= 0, reps > 0], lapse_rate >= 0)
    prove(
        "lapse rate <= 1 when lapses <= reps",
        [lapses >= 0, reps > 0, lapses <= reps],
        lapse_rate <= 1,
    )


def test_z3_plugin_card_state_monotonicity():
    """Prove Obsidian plugin `cardState` severity is monotone and ignores modal-only metrics."""

    # Encode MetricState as 0=none, 1=ok, 2=warning, 3=error.
    def severity(
        is_synced,
        has_stats,
        lapses_s,
        diff_s,
        ret_s,
        stab_s,
        ease_s,
    ):
        # CardState rank: 0=muted, 1=nodata, 2=success, 3=warning, 4=error.
        all_none = z.And(diff_s == 0, ret_s == 0, stab_s == 0, ease_s == 0)
        no_evidence = z.And(all_none, z.Or(lapses_s == 0, lapses_s == 1))
        has_err = z.Or(lapses_s == 3, diff_s == 3, ret_s == 3, stab_s == 3, ease_s == 3)
        has_warn = z.Or(lapses_s == 2, diff_s == 2, ret_s == 2, stab_s == 2, ease_s == 2)
        return z.If(
            z.Not(is_synced),
            0,
            z.If(
                z.Or(z.Not(has_stats), no_evidence),
                1,
                z.If(has_err, 4, z.If(has_warn, 3, 2)),
            ),
        )

    is_synced, has_stats = z.Bools("is_synced has_stats")
    s1 = z.Ints("l1 d1 r1 st1 e1")
    s2 = z.Ints("l2 d2 r2 st2 e2")
    bounds = [z.And(x >= 0, x <= 3) for x in (*s1, *s2)]
    # Worse metric states (keeping presence: 0 stays 0 or becomes >0; >=1 only increases).
    worsened = [z.Or(a == b, z.And(a >= 1, b >= a)) for a, b in zip(s1, s2, strict=True)]
    rank1 = severity(is_synced, has_stats, *s1)
    rank2 = severity(is_synced, has_stats, *s2)

    prove("worsening judged metrics never improves card state", bounds + worsened, rank2 >= rank1)
    prove("unsynced cards are always muted (0)", bounds + [z.Not(is_synced)], rank1 == 0)
    prove(
        "any error metric on a synced card produces error state (4)",
        bounds + [is_synced, has_stats, s1[0] == 3],
        rank1 == 4,
    )


# ---------------------------------------------------------------------------
# Hypothesis fuzzing on real FSRS calculations
# ---------------------------------------------------------------------------


@settings(max_examples=150, deadline=None)
@given(
    stability=st.floats(min_value=0.05, max_value=10_000.0, allow_nan=False, allow_infinity=False),
    t1=st.floats(min_value=0.0, max_value=5_000.0, allow_nan=False, allow_infinity=False),
    delta_t=st.floats(min_value=0.0, max_value=5_000.0, allow_nan=False, allow_infinity=False),
    delta_s=st.floats(min_value=0.0, max_value=5_000.0, allow_nan=False, allow_infinity=False),
    decay=st.floats(min_value=0.02, max_value=2.0, allow_nan=False, allow_infinity=False),
    retention=st.floats(min_value=0.05, max_value=0.99, allow_nan=False, allow_infinity=False),
)
def test_forgetting_curve_and_predicted_interval_identities(
    stability, t1, delta_t, delta_s, decay, retention
):
    r0 = _forgetting_curve(0.0, stability, decay)
    r_at_s = _forgetting_curve(stability, stability, decay)
    r1 = _forgetting_curve(t1, stability, decay)
    r2 = _forgetting_curve(t1 + delta_t, stability, decay)
    r_higher_s = _forgetting_curve(t1, stability + delta_s, decay)

    # Exact anchor points, bounds, and monotonicity.
    assert r0 == 1.0
    assert r_at_s == pytest.approx(0.9, rel=1e-6, abs=1e-9)
    assert 0.0 <= r2 <= r1 <= 1.0
    assert 0.0 <= r1 <= r_higher_s <= 1.0
    assert math.isfinite(r1) and math.isfinite(r2)

    # Inverse forgetting curve identity.
    ivl_90 = _predicted_interval(stability, 0.9, decay)
    assert ivl_90 == pytest.approx(stability, rel=1e-6, abs=1e-9)

    ivl = _predicted_interval(stability, retention, decay)
    assert ivl > 0.0 and math.isfinite(ivl)
    assert _forgetting_curve(ivl, stability, decay) == pytest.approx(retention, rel=1e-5, abs=1e-7)


def test_forgetting_curve_extreme_tiny_decay_does_not_overflow():
    r = _forgetting_curve(10.0, 30.0, 1e-9)
    assert math.isfinite(r) and 0.0 <= r <= 1.0
    ivl = _predicted_interval(30.0, 0.9, 1e-9)
    assert math.isfinite(ivl) and ivl >= 0.0


def _dirty_floats(lo: float, hi: float):
    return st.one_of(
        st.floats(min_value=lo, max_value=hi, allow_nan=False, allow_infinity=False),
        st.sampled_from([float("nan"), float("inf"), float("-inf")]),
    )


def _assert_enriched_bounds(enriched, stability) -> None:
    if enriched.current_retrievability is not None:
        assert (
            math.isfinite(enriched.current_retrievability)
            and 0.0 <= enriched.current_retrievability <= 1.0
        )
    if enriched.lapse_rate is not None:
        assert math.isfinite(enriched.lapse_rate) and enriched.lapse_rate >= 0.0
    if enriched.volatility is not None:
        assert math.isfinite(enriched.volatility) and enriched.volatility >= 0.0
    if enriched.press_fatigue is not None:
        assert math.isfinite(enriched.press_fatigue) and 0.0 <= enriched.press_fatigue <= 1.0
    if enriched.schedule_adherence is not None:
        assert math.isfinite(enriched.schedule_adherence) and enriched.schedule_adherence > 0.0
    if stability is None or not math.isfinite(stability) or stability < 90:
        assert enriched.is_overlearning is False


@settings(max_examples=120, deadline=None)
@given(
    stability=st.one_of(st.none(), _dirty_floats(-10.0, 500.0)),
    decay=st.one_of(st.none(), _dirty_floats(-1.0, 2.0)),
    desired_ret=st.one_of(st.none(), _dirty_floats(-0.5, 1.5)),
    lapses=st.integers(min_value=-2, max_value=50),
    reps=st.integers(min_value=-2, max_value=100),
    interval=st.integers(min_value=-10, max_value=3650),
    n_weights=st.sampled_from([0, 17, 19, 21]),
    w20=_dirty_floats(-1.0, 1.0),
    reviews=st.lists(
        st.tuples(
            st.integers(min_value=1_600_000_000, max_value=1_800_000_000),
            st.integers(min_value=1, max_value=4),
            _dirty_floats(-5.0, 500.0),
            st.floats(min_value=-5.0, max_value=500.0, allow_nan=False, allow_infinity=False),
            st.one_of(st.none(), _dirty_floats(0.0, 500.0)),
            st.one_of(
                st.none(),
                st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
            ),
        ),
        max_size=12,
    ),
)
def test_metrics_calculator_enrich_bounds_and_resilience(
    stability, decay, desired_ret, lapses, reps, interval, n_weights, w20, reviews
):
    fsrs = (
        FsrsMemoryState(
            stability=stability,
            difficulty=0.5,
            decay=decay,
            desired_retention=desired_ret,
        )
        if stability is not None
        else None
    )
    entries = [
        ReviewEntry(
            card_id=1,
            review_time=rt,
            rating=rating,
            interval=ivl,
            last_interval=last_ivl,
            stability=r_stab,
            retrievability=r_ret,
        )
        for rt, rating, ivl, last_ivl, r_stab, r_ret in reviews
    ]
    card = CardStatsAggregate(
        card_id=1,
        note_id=1,
        deck_name="Math",
        lapses=lapses,
        ease=2500,
        interval=interval,
        due=100,
        reps=reps,
        fsrs=fsrs,
        last_review=1_700_000_000,
        reviews=entries,
    )
    weights = [0.2] * n_weights
    if n_weights == 21:
        weights[20] = w20
    deck_params = {"weights": weights, "desired_retention": 0.9}

    d = _resolve_decay(card, deck_params)
    assert math.isfinite(d) and d > 0.0
    card_has_decay = bool(
        fsrs and fsrs.decay is not None and math.isfinite(fsrs.decay) and fsrs.decay > 0
    )
    if n_weights in (17, 19) and not card_has_decay:
        assert d == FSRS5_DECAY
    elif n_weights == 0 and not card_has_decay:
        assert d == DEFAULT_FSRS6_DECAY

    dr = _resolve_desired_retention(card, deck_params)
    assert math.isfinite(dr) and 0.0 < dr < 1.0
    assert _resolve_desired_retention(card, {}) in (DEFAULT_RETENTION, dr)

    enriched = MetricsCalculator().enrich(card, deck_params)
    _assert_enriched_bounds(enriched, stability)


def test_volatility_on_zero_mean_nonzero_intervals_is_positive():
    """Regression: removing stale `if mean == 0: return 0.0` yields true variance 2/3."""
    reviews = [
        ReviewEntry(card_id=1, review_time=1000, rating=3, interval=-1.0, last_interval=0.0),
        ReviewEntry(card_id=1, review_time=2000, rating=3, interval=0.0, last_interval=0.0),
        ReviewEntry(card_id=1, review_time=3000, rating=3, interval=1.0, last_interval=0.0),
    ]
    card = CardStatsAggregate(
        card_id=1,
        note_id=1,
        deck_name="Math",
        lapses=0,
        ease=2500,
        interval=1,
        due=0,
        reps=3,
        reviews=reviews,
    )
    vol = MetricsCalculator().enrich(card).volatility
    assert vol == pytest.approx(2.0 / 3.0)
