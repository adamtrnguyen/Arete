"""Differential verification: DirectStatsRepository vs ConnectStatsRepository.

Runs both production stats adapters (direct SQLite vs bundled `arete_ankiconnect`
over `AddonHost`) against the exact same randomized real Anki SQLite collection,
verifying Invariant 3 ("Both backends behave the same") for FSRS stats, review
history, home decks of queued cards, and deck FSRS parameters.
"""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from anki.collection import Collection
from anki.notes import Note
from hypothesis import given, settings
from hypothesis import strategies as st

from arete.application.stats.metrics_calculator import MetricsCalculator
from arete.application.stats.service import FsrsStatsService
from arete.infrastructure.adapters.anki_connect_client import AnkiConnectClient
from arete.infrastructure.adapters.stats.connect_stats import ConnectStatsRepository
from arete.infrastructure.adapters.stats.direct_stats import DirectStatsRepository
from tests.e2e.addon_host import AddonHost
from tests.e2e.conftest import PROFILE, make_anki_base

_DECKS = ("Math", "Math::Algebra", "Physics", "Default")
_BASE_MS = 1_700_000_000_000


def _review_spec_strategy():
    return st.fixed_dictionaries(
        {
            "offset_s": st.integers(min_value=1, max_value=86_400 * 120),
            "ease": st.integers(min_value=1, max_value=4),
            "ivl": st.one_of(
                st.integers(min_value=-3600, max_value=-1),
                st.integers(min_value=0, max_value=365),
            ),
            "last_ivl": st.one_of(
                st.integers(min_value=-3600, max_value=-1),
                st.integers(min_value=0, max_value=365),
            ),
            "time_ms": st.integers(min_value=0, max_value=60_000),
            "data_kind": st.sampled_from(["none", "fsrs", "corrupt"]),
            "s": st.floats(min_value=0.5, max_value=200.0, allow_nan=False, allow_infinity=False),
            "d": st.floats(min_value=1.0, max_value=10.0, allow_nan=False, allow_infinity=False),
            "r": st.floats(min_value=0.05, max_value=1.0, allow_nan=False, allow_infinity=False),
        }
    )


def _note_spec_strategy():
    return st.fixed_dictionaries(
        {
            "deck": st.sampled_from(_DECKS),
            "model": st.sampled_from(["Basic", "Basic (and reversed card)", "Cloze"]),
            "front": st.text(
                alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-",
                min_size=1,
                max_size=20,
            ),
            "lapses": st.integers(min_value=0, max_value=10),
            "factor": st.sampled_from([0, 1300, 2100, 2500]),
            "ivl": st.integers(min_value=0, max_value=200),
            "reps": st.integers(min_value=0, max_value=25),
            "has_fsrs": st.booleans(),
            "stability": st.floats(
                min_value=0.5, max_value=150.0, allow_nan=False, allow_infinity=False
            ),
            "difficulty": st.floats(
                min_value=1.0, max_value=10.0, allow_nan=False, allow_infinity=False
            ),
            "decay": st.one_of(
                st.none(),
                st.floats(min_value=0.1, max_value=0.8, allow_nan=False, allow_infinity=False),
            ),
            "desired_retention": st.one_of(
                st.none(),
                st.floats(min_value=0.75, max_value=0.97, allow_nan=False, allow_infinity=False),
            ),
            "in_filtered": st.booleans(),
            "reviews": st.lists(_review_spec_strategy(), min_size=0, max_size=4),
        }
    )


def _write_card_fsrs_data(col: Collection, card_id: int, spec: dict[str, Any]) -> None:
    if not spec["has_fsrs"]:
        return
    card_data_obj: dict[str, Any] = {
        "s": round(spec["stability"], 3),
        "d": round(spec["difficulty"], 3),
    }
    if spec["decay"] is not None:
        card_data_obj["decay"] = round(spec["decay"], 4)
    if spec["desired_retention"] is not None:
        card_data_obj["dr"] = round(spec["desired_retention"], 4)
    col.db.execute(
        "UPDATE cards SET data = ? WHERE id = ?",
        json.dumps(card_data_obj),
        card_id,
    )  # type: ignore[union-attr]


def _insert_revlog_row(
    col: Collection,
    card_id: int,
    rev_id: int,
    factor: int,
    rev: dict[str, Any],
    *,
    has_data_col: bool,
) -> None:
    if rev["data_kind"] == "fsrs":
        raw_data = json.dumps(
            {"s": round(rev["s"], 3), "d": round(rev["d"], 3), "r": round(rev["r"], 3)}
        )
    elif rev["data_kind"] == "corrupt":
        raw_data = "{not-json"
    else:
        raw_data = ""

    if has_data_col:
        col.db.execute(  # type: ignore[union-attr]
            "INSERT INTO revlog(id,cid,usn,ease,ivl,lastIvl,factor,time,type,data) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            rev_id,
            card_id,
            0,
            rev["ease"],
            rev["ivl"],
            rev["last_ivl"],
            factor,
            rev["time_ms"],
            1,
            raw_data,
        )
        return
    col.db.execute(  # type: ignore[union-attr]
        "INSERT INTO revlog(id,cid,usn,ease,ivl,lastIvl,factor,time,type) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        rev_id,
        card_id,
        0,
        rev["ease"],
        rev["ivl"],
        rev["last_ivl"],
        factor,
        rev["time_ms"],
        1,
    )


def _seed_collection(col_path: Path, specs: list[dict[str, Any]]) -> tuple[list[int], list[str]]:
    """Populate a real SQLite Anki collection with notes, decks, FSRS data, and revlog rows."""
    col = Collection(str(col_path))
    nids: list[int] = []
    used_decks: set[str] = set()
    try:
        # Configure a non-default FSRS retention on Math so deck_params differ across decks.
        math_did = col.decks.id("Math")
        assert math_did is not None
        conf = col.decks.add_config_returning_id("Math FSRS")
        cfg = col.decks.get_config(conf)
        assert cfg is not None
        cfg["desiredRetention"] = 0.88
        col.decks.save(cfg)
        col.decks.set_config_id_for_deck_dict(col.decks.get(math_did), conf)  # type: ignore[arg-type]

        filtered_did = col.decks.new_filtered("Arete::Queue")
        rev_seq = 0
        has_data_col = "data" in [c[1] for c in col.db.execute("PRAGMA table_info(revlog)")]  # type: ignore[union-attr]

        for idx, spec in enumerate(specs):
            deck_name = spec["deck"]
            used_decks.add(deck_name)
            did = col.decks.id(deck_name)
            assert did is not None
            model = col.models.by_name(spec["model"])
            assert model is not None

            note = Note(col, model)
            if spec["model"] == "Cloze":
                note.fields[0] = f"{{{{c1::{spec['front']}_{idx}}}}} {{{{c2::second_{idx}}}}}"
                note.fields[1] = f"Extra_{idx}"
            else:
                note.fields[0] = f"{spec['front']}_{idx}"
                note.fields[1] = f"Back_{idx}"
            col.add_note(note, did)
            nids.append(int(note.id))

            for card in note.cards():
                card.lapses = spec["lapses"]
                card.factor = spec["factor"]
                card.ivl = spec["ivl"]
                card.reps = spec["reps"]
                if spec["in_filtered"]:
                    card.odid = card.did
                    card.did = filtered_did
                    card.odue = card.due
                col.update_card(card)
                _write_card_fsrs_data(col, card.id, spec)

                for rev in spec["reviews"]:
                    rev_seq += 1
                    rev_id = _BASE_MS + rev["offset_s"] * 1000 + rev_seq
                    _insert_revlog_row(
                        col,
                        card.id,
                        rev_id,
                        spec["factor"],
                        rev,
                        has_data_col=has_data_col,
                    )
    finally:
        col.close()
    return nids, sorted(used_decks)


def _normalize_enriched(stats: list[Any]) -> dict[int, dict[str, Any]]:
    """Key enriched stats by card_id and normalize float rounding for exact comparison."""

    def _round_opt(val: float | None) -> float | None:
        if val is None or not math.isfinite(val):
            return val
        return round(val, 6)

    out: dict[int, dict[str, Any]] = {}
    for s in stats:
        out[s.card_id] = {
            "card_id": s.card_id,
            "note_id": s.note_id,
            "deck_name": s.deck_name,
            "lapses": s.lapses,
            "ease": s.ease,
            "interval": s.interval,
            "due": s.due,
            "reps": s.reps,
            "front": s.front,
            "stability": _round_opt(s.stability),
            "difficulty": _round_opt(s.difficulty),
            "current_retrievability": _round_opt(s.current_retrievability),
            "lapse_rate": _round_opt(s.lapse_rate),
            "volatility": _round_opt(s.volatility),
            "days_overdue": s.days_overdue,
            "interval_growth": _round_opt(s.interval_growth),
            "press_fatigue": _round_opt(s.press_fatigue),
            "average_time_ms": s.average_time_ms,
            "ret_at_review": _round_opt(s.ret_at_review),
            "schedule_adherence": _round_opt(s.schedule_adherence),
            "is_overlearning": s.is_overlearning,
            "answer_distribution": dict(sorted(s.answer_distribution.items())),
            "desired_retention": _round_opt(s.desired_retention),
            "decay": _round_opt(s.decay),
            "weights": [_round_opt(w) for w in s.weights],
            "fsrs_history_missing": s.fsrs_history_missing,
        }
    return out


async def _run_both_backends(
    base: Path,
    col_path: Path,
    query_nids: list[int],
    query_decks: list[str],
) -> tuple[
    dict[int, dict[str, Any]],
    dict[int, dict[str, Any]],
    list[Any],
    list[Any],
    dict[str, dict],
    dict[str, dict],
]:
    calc = MetricsCalculator()
    direct_repo = DirectStatsRepository(anki_base=base)
    direct_service = FsrsStatsService(direct_repo, calc)
    direct_enriched = await direct_service.get_enriched_stats(query_nids)
    cids = sorted(s.card_id for s in direct_enriched)
    direct_reviews = await direct_repo.get_review_history(cids)
    direct_deck_params = await direct_repo.get_deck_params(query_decks)
    await direct_service.close()

    host = AddonHost(col_path)
    try:
        client = AnkiConnectClient(url="http://127.0.0.1:8765")
        client._http_request = host.http  # type: ignore[method-assign]
        connect_repo = ConnectStatsRepository(client=client)
        connect_service = FsrsStatsService(connect_repo, calc)
        connect_enriched = await connect_service.get_enriched_stats(query_nids)
        connect_reviews = await connect_repo.get_review_history(cids)
        connect_deck_params = await connect_repo.get_deck_params(query_decks)
        await connect_service.close()
    finally:
        host.close()

    return (
        _normalize_enriched(direct_enriched),
        _normalize_enriched(connect_enriched),
        direct_reviews,
        connect_reviews,
        direct_deck_params,
        connect_deck_params,
    )


@settings(max_examples=20)
@given(
    specs=st.lists(_note_spec_strategy(), min_size=1, max_size=4),
    duplicate_first=st.booleans(),
    include_missing_nid=st.booleans(),
)
def test_direct_and_connect_stats_agree_on_real_collections(
    specs: list[dict[str, Any]],
    duplicate_first: bool,
    include_missing_nid: bool,
):
    """DirectStatsRepository and ConnectStatsRepository produce identical enriched stats."""
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = make_anki_base(root)
        col_path = base / PROFILE / "collection.anki2"
        nids, decks = _seed_collection(col_path, specs)

        query_nids = list(nids)
        if duplicate_first and nids:
            query_nids.append(nids[0])
        if include_missing_nid:
            query_nids.append(999_999_999_999)

        query_decks = [*decks, "Arete::Queue", "NonExistent::Deck"]
        direct_out, connect_out, direct_rev, connect_rev, direct_dp, connect_dp = asyncio.run(
            _run_both_backends(base, col_path, query_nids, query_decks)
        )

        # Exact card-by-card and field-by-field parity across both backends.
        assert direct_out == connect_out
        assert direct_rev == connect_rev
        # No card may appear duplicated even when duplicate NIDs were requested.
        expected_cards = sum(2 if s["model"] != "Basic" else 1 for s in specs)
        assert len(direct_out) == expected_cards
        # Cards sitting in filtered deck Arete::Queue must report their true home deck.
        for card_stats in direct_out.values():
            assert card_stats["deck_name"] != "Arete::Queue"
        # Deck params (existing, subdeck, filtered, and missing) must match identically.
        assert direct_dp == connect_dp


def test_direct_and_connect_stats_agree_on_empty_and_missing_queries():
    """Empty and missing-only NID queries return identical empty results on both backends."""
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = make_anki_base(root)
        col_path = base / PROFILE / "collection.anki2"
        for query_nids in ([], [888_888_888]):
            direct_out, connect_out, direct_rev, connect_rev, direct_dp, connect_dp = asyncio.run(
                _run_both_backends(base, col_path, query_nids, ["Default", "MissingDeck"])
            )
            assert direct_out == connect_out == {}
            assert direct_rev == connect_rev == []
            assert direct_dp == connect_dp
