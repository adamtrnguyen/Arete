"""Tests for ConnectStatsRepository — AnkiConnect-based stats fetching."""

from unittest.mock import AsyncMock

import pytest

from arete.infrastructure.adapters.stats import ConnectStatsRepository


@pytest.fixture
def repo():
    return ConnectStatsRepository(url="http://127.0.0.1:8765")


# ---------- get_card_stats ----------


@pytest.mark.asyncio
async def test_get_card_stats_empty_nids(repo):
    """Empty NID list returns empty list without any HTTP calls."""
    result = await repo.get_card_stats([])
    assert result == []


@pytest.mark.asyncio
async def test_get_card_stats_no_cards_found(repo):
    """When findCards returns no matching cards, result is empty."""
    repo._invoke = AsyncMock(side_effect=[[]])  # findCards returns empty
    result = await repo.get_card_stats([999])
    assert result == []


@pytest.mark.asyncio
async def test_get_card_stats_single_nid(repo):
    """Basic single-NID fetch returns correct CardStatsAggregate."""
    repo._invoke = AsyncMock(
        side_effect=[
            [101],  # findCards
            [  # cardsInfo
                {
                    "cardId": 101,
                    "note": 1,
                    "lapses": 3,
                    "factor": 2500,
                    "deckName": "Science::Biology",
                    "interval": 14,
                    "due": 1700000000,
                    "reps": 25,
                    "fields": {"Front": {"value": "What is mitosis?"}},
                }
            ],
            # getFSRSStats
            [{"cardId": 101, "difficulty": 5.0, "stability": 30.0}],
        ]
    )

    result = await repo.get_card_stats([1])

    assert len(result) == 1
    s = result[0]
    assert s.card_id == 101
    assert s.note_id == 1
    assert s.lapses == 3
    assert s.ease == 2500
    assert s.deck_name == "Science::Biology"
    assert s.interval == 14
    assert s.due == 1700000000
    assert s.reps == 25
    assert s.front == "What is mitosis?"

    # FSRS state
    assert s.fsrs is not None
    assert s.fsrs.stability == 30.0
    assert s.fsrs.difficulty == 0.5  # 5.0 / 10.0
    assert s.fsrs.retrievability is None


@pytest.mark.asyncio
async def test_get_card_stats_fsrs_difficulty_normalization(repo):
    """FSRS difficulty is normalized from 0-10 to 0-1 scale (divided by 10)."""
    repo._invoke = AsyncMock(
        side_effect=[
            [201],  # findCards
            [  # cardsInfo
                {
                    "cardId": 201,
                    "note": 2,
                    "lapses": 0,
                    "factor": 2500,
                    "deckName": "Default",
                    "interval": 1,
                    "due": 0,
                    "reps": 1,
                    "fields": {"Front": {"value": "Q"}},
                }
            ],
            # getFSRSStats: difficulty=10 should become 1.0
            [{"cardId": 201, "difficulty": 10, "stability": 1.0}],
        ]
    )

    result = await repo.get_card_stats([2])
    assert result[0].fsrs is not None
    assert result[0].fsrs.difficulty == 1.0  # 10 / 10


@pytest.mark.asyncio
async def test_get_card_stats_fsrs_zero_difficulty(repo):
    """FSRS difficulty of 0 normalizes to 0.0."""
    repo._invoke = AsyncMock(
        side_effect=[
            [301],
            [
                {
                    "cardId": 301,
                    "note": 3,
                    "lapses": 0,
                    "factor": 2500,
                    "deckName": "Default",
                    "interval": 0,
                    "due": 0,
                    "reps": 0,
                    "fields": {},
                }
            ],
            [{"cardId": 301, "difficulty": 0, "stability": 5.0}],
        ]
    )

    result = await repo.get_card_stats([3])
    assert result[0].fsrs is not None
    assert result[0].fsrs.difficulty == 0.0


@pytest.mark.asyncio
async def test_get_card_stats_fsrs_unavailable_leaves_fsrs_empty(repo):
    """When getFSRSStats raises, cardsInfo's difficulty is not used as a stand-in."""
    repo._invoke = AsyncMock(
        side_effect=[
            [401],  # findCards
            [  # cardsInfo with difficulty field
                {
                    "cardId": 401,
                    "note": 4,
                    "lapses": 0,
                    "factor": 2500,
                    "deckName": "Default",
                    "interval": 0,
                    "due": 0,
                    "reps": 0,
                    "difficulty": 7.0,  # Standard fallback
                    "fields": {"Front": {"value": "Fallback Q"}},
                }
            ],
            RuntimeError("getFSRSStats not available"),  # getFSRSStats fails
        ]
    )

    result = await repo.get_card_stats([4])

    assert len(result) == 1
    s = result[0]
    assert s.fsrs is None
    assert s.front == "Fallback Q"


@pytest.mark.asyncio
async def test_get_card_stats_ignores_an_answer_without_stability(repo):
    """A getFSRSStats item needs both difficulty and stability to count as FSRS state."""
    repo._invoke = AsyncMock(
        side_effect=[
            [601],
            [{"cardId": 601, "note": 6, "fields": {"Front": {"value": "Q"}}}],
            [{"cardId": 601, "difficulty": 4.0, "stability": None}],
        ]
    )

    [s] = await repo.get_card_stats([6])

    assert s.fsrs is None


@pytest.mark.asyncio
async def test_get_card_stats_no_fsrs_no_difficulty(repo):
    """When FSRS is unavailable AND cardsInfo has no difficulty, fsrs is None."""
    repo._invoke = AsyncMock(
        side_effect=[
            [501],  # findCards
            [  # cardsInfo without difficulty
                {
                    "cardId": 501,
                    "note": 5,
                    "lapses": 0,
                    "factor": 2500,
                    "deckName": "Default",
                    "interval": 0,
                    "due": 0,
                    "reps": 0,
                    "fields": {},
                }
            ],
            RuntimeError("getFSRSStats not available"),
        ]
    )

    result = await repo.get_card_stats([5])
    assert result[0].fsrs is None


@pytest.mark.asyncio
async def test_get_card_stats_missing_fields(repo):
    """When cardsInfo has no fields dict, front is None."""
    repo._invoke = AsyncMock(
        side_effect=[
            [601],
            [
                {
                    "cardId": 601,
                    "note": 6,
                    "lapses": 0,
                    "factor": 0,
                    "deckName": "Default",
                    "interval": 0,
                    "due": 0,
                    "reps": 0,
                }
            ],
            [],  # empty getFSRSStats
        ]
    )

    result = await repo.get_card_stats([6])
    assert result[0].front is None


@pytest.mark.asyncio
async def test_get_card_stats_multiple_nids(repo):
    """Multiple NIDs within a single chunk are all returned."""
    repo._invoke = AsyncMock(
        side_effect=[
            [101, 201],  # findCards for both
            [  # cardsInfo
                {
                    "cardId": 101,
                    "note": 1,
                    "lapses": 0,
                    "factor": 2500,
                    "deckName": "A",
                    "interval": 1,
                    "due": 0,
                    "reps": 1,
                    "fields": {"Front": {"value": "Q1"}},
                },
                {
                    "cardId": 201,
                    "note": 2,
                    "lapses": 1,
                    "factor": 2000,
                    "deckName": "B",
                    "interval": 7,
                    "due": 0,
                    "reps": 5,
                    "fields": {"Front": {"value": "Q2"}},
                },
            ],
            [],  # getFSRSStats empty
        ]
    )

    result = await repo.get_card_stats([1, 2])
    assert len(result) == 2
    assert result[0].front == "Q1"
    assert result[1].front == "Q2"


@pytest.mark.asyncio
async def test_get_card_stats_a_failed_chunk_raises(repo):
    """Stats with a chunk missing would look complete, so the failure is raised."""
    repo._invoke = AsyncMock(side_effect=RuntimeError("Connection refused"))

    with pytest.raises(RuntimeError, match="Connection refused"):
        await repo.get_card_stats([1])


@pytest.mark.asyncio
async def test_get_card_stats_default_values_for_missing_keys(repo):
    """Missing keys in cardsInfo fall back to defaults (0, 'Unknown', etc.)."""
    repo._invoke = AsyncMock(
        side_effect=[
            [701],
            [{"cardId": 701, "note": 7}],  # Minimal cardsInfo
            [],  # getFSRSStats empty
        ]
    )

    result = await repo.get_card_stats([7])
    assert len(result) == 1
    s = result[0]
    assert s.lapses == 0
    assert s.ease == 0
    assert s.interval == 0
    assert s.due == 0
    assert s.reps == 0
    assert s.deck_name == "Unknown"


# ---------- get_review_history ----------


@pytest.mark.asyncio
async def test_get_review_history_empty_cids(repo):
    """Empty CID list returns empty list without HTTP calls."""
    result = await repo.get_review_history([])
    assert result == []


@pytest.mark.asyncio
async def test_get_review_history_success(repo):
    """Review history entries are parsed and sorted by review_time."""
    repo._invoke = AsyncMock(
        return_value={
            "101": [
                {"id": 1700000000000, "ease": 3, "ivl": 7, "lastIvl": 1, "time": 5000, "type": 1},
                {"id": 1690000000000, "ease": 2, "ivl": 1, "lastIvl": 0, "time": 8000, "type": 0},
            ]
        }
    )

    result = await repo.get_review_history([101])

    assert len(result) == 2
    # Sorted by review_time ascending
    assert result[0].review_time < result[1].review_time
    assert result[0].rating == 2  # Earlier review
    assert result[1].rating == 3  # Later review
    assert result[0].card_id == 101


@pytest.mark.asyncio
async def test_get_review_history_error_raises(repo):
    """No history would read as cards never reviewed, so the failure is raised."""
    repo._invoke = AsyncMock(side_effect=RuntimeError("Connection refused"))
    with pytest.raises(RuntimeError, match="Connection refused"):
        await repo.get_review_history([101])


@pytest.mark.asyncio
async def test_get_review_history_none_result(repo):
    """None result from AnkiConnect returns empty list."""
    repo._invoke = AsyncMock(return_value=None)
    result = await repo.get_review_history([101])
    assert result == []


# ---------- get_deck_params ----------


@pytest.mark.asyncio
async def test_get_deck_params_success(repo):
    """Deck params are correctly extracted from getDeckConfig response."""
    repo.client.invoke = AsyncMock(
        return_value={
            "desiredRetention": 0.85,
            "sm2Retention": 0.88,
            "fsrsWeights": [],
            "fsrsParams5": [],
            "fsrsParams6": [0.4, 0.6, 2.4, 5.8],
        }
    )

    result = await repo.get_deck_params(["MyDeck"])
    assert "MyDeck" in result
    assert result["MyDeck"]["desired_retention"] == 0.85
    assert result["MyDeck"]["weights"] == [0.4, 0.6, 2.4, 5.8]


@pytest.mark.asyncio
async def test_get_deck_params_raises_when_getdeckconfig_fails(repo):
    """The defaults would pass for the deck's own settings."""
    repo.client.invoke = AsyncMock(side_effect=RuntimeError("not available"))

    with pytest.raises(RuntimeError, match="not available"):
        await repo.get_deck_params(["BadDeck"])


@pytest.mark.asyncio
async def test_get_deck_params_null_response(repo):
    """When getDeckConfig returns None, defaults are provided."""
    repo.client.invoke = AsyncMock(return_value=None)

    result = await repo.get_deck_params(["NullDeck"])
    assert "NullDeck" in result
    assert result["NullDeck"]["desired_retention"] == 0.9


# ---------- close ----------


@pytest.mark.asyncio
async def test_close_without_client(repo):
    """Closing without ever making a request is a no-op."""
    await repo.close()  # Should not raise


@pytest.mark.asyncio
async def test_close_with_client(repo):
    """Closing after creating client clears it."""
    repo.client._client = AsyncMock()
    await repo.close()
    assert repo.client._client is None


def _deck_config_server(configs: dict, failing: set[str] | None = None):
    """A stand-in for the add-on: getDeckConfig, also inside multi; counts requests."""
    sent: list[str] = []
    failing = failing or set()

    def answer(action, params, version=6):
        if params["deck"] in failing:
            return {"result": None, "error": "boom"}
        result = configs.get(params["deck"], False)
        return result if version <= 4 else {"result": result, "error": None}

    async def invoke(action, **params):
        sent.append(action)
        if action == "multi":
            return [
                answer(a["action"], a["params"], a.get("version", 4)) for a in params["actions"]
            ]
        reply = answer(action, params)
        if reply["error"]:
            raise RuntimeError(f"AnkiConnect error: {reply['error']}")
        return reply["result"]

    return invoke, sent


@pytest.mark.asyncio
async def test_get_deck_params_reads_every_deck_in_one_request(repo):
    configs = {f"D{i}": {"desiredRetention": (80 + i) / 100, "fsrsParams6": [i]} for i in range(6)}
    repo.client.invoke, sent = _deck_config_server(configs)

    result = await repo.get_deck_params([*configs, "Missing"])

    assert sent == ["multi"]
    assert result["D3"] == {"desired_retention": 0.83, "weights": [3], "sm2_retention": 0.9}
    assert result["Missing"] == {"desired_retention": 0.9, "weights": [], "sm2_retention": 0.9}


@pytest.mark.asyncio
async def test_get_deck_params_a_failing_deck_raises_with_its_name(repo):
    """The defaults would pass for the deck's own settings."""
    configs = {"A": {"desiredRetention": 0.7, "fsrsParams6": [1]}, "B": {}}
    repo.client.invoke, _ = _deck_config_server(configs, failing={"B"})

    with pytest.raises(RuntimeError, match="deck 'B'"):
        await repo.get_deck_params(["A", "B"])


@pytest.mark.asyncio
async def test_get_deck_params_a_failed_multi_raises(repo):
    repo.client.invoke = AsyncMock(side_effect=RuntimeError("down"))

    with pytest.raises(RuntimeError, match="down"):
        await repo.get_deck_params(["A", "B"])


@pytest.mark.asyncio
async def test_get_review_history_captures_time_ms_and_fsrs_data(repo):
    """get_review_history records review duration (time_ms) and optional FSRS data JSON."""
    repo._invoke = AsyncMock(
        return_value={
            "101": [
                {
                    "id": 1700000000000,
                    "ease": 3,
                    "ivl": 10,
                    "lastIvl": 4,
                    "time": 4200,
                    "data": '{"s": 12.5, "d": 4.0, "r": 0.91}',
                }
            ]
        }
    )

    entries = await repo.get_review_history([101])

    assert len(entries) == 1
    assert entries[0].time_ms == 4200
    assert entries[0].stability == 12.5
    assert entries[0].difficulty == 4.0
    assert entries[0].retrievability == 0.91


@pytest.mark.asyncio
async def test_connect_stats_shares_ankiconnect_client_transport():
    """ConnectStatsRepository uses AnkiConnectClient (WSL curl, limits, close)."""
    from arete.infrastructure.adapters.anki_connect_client import AnkiConnectClient

    client = AnkiConnectClient(url="http://127.0.0.1:8765")
    client._http_request = AsyncMock(return_value={"result": [], "error": None})  # type: ignore[method-assign]
    stats_repo = ConnectStatsRepository(client=client)

    assert stats_repo.url == "http://127.0.0.1:8765"
    assert await stats_repo.get_card_stats([1]) == []
    client._http_request.assert_awaited_once()
    await stats_repo.close()


@pytest.mark.asyncio
async def test_get_card_stats_extracts_fsrs6_decay_desired_retention_and_last_review_time(repo):
    """Additive FSRS-6 fields from getFSRSStats populate FsrsMemoryState and last_review."""
    repo._invoke = AsyncMock(
        side_effect=[
            [101],
            [
                {
                    "cardId": 101,
                    "note": 1,
                    "deckName": "Math",
                    "interval": 19,
                    "reps": 4,
                    "fields": {"Front": {"value": "Q"}},
                }
            ],
            [
                {
                    "cardId": 101,
                    "difficulty": 4.5,
                    "stability": 10.0,
                    "decay": 0.2,
                    "desired_retention": 0.85,
                    "last_review_time": 1700001234,
                }
            ],
        ]
    )

    [s] = await repo.get_card_stats([1])

    assert s.fsrs is not None
    assert s.fsrs.stability == 10.0
    assert s.fsrs.difficulty == 0.45
    assert s.fsrs.decay == 0.2
    assert s.fsrs.desired_retention == 0.85
    assert s.last_review == 1700001234


@pytest.mark.asyncio
async def test_get_card_stats_uses_home_deck_for_queued_cards_and_degrades_on_stock_ankiconnect(
    repo,
):
    """Resolve home decks via getHomeDecks for queued cards and degrade cleanly on stock AnkiConnect."""
    cards_info = [
        {
            "cardId": 101,
            "note": 1,
            "deckName": "Arete::Queue",
            "interval": 10,
            "reps": 3,
            "fields": {"Front": {"value": "Q"}},
        }
    ]

    # 1. With arete_ankiconnect getHomeDecks available
    repo._invoke = AsyncMock(
        side_effect=[
            [101],
            cards_info,
            [],
            [{"homeDeck": "Math::Algebra", "filteredDeck": "Arete::Queue"}],
        ]
    )
    [queued] = await repo.get_card_stats([1])
    assert queued.deck_name == "Math::Algebra"

    # 2. With stock AnkiConnect lacking getHomeDecks -> falls back to cardsInfo deckName
    repo._invoke = AsyncMock(
        side_effect=[
            [101],
            cards_info,
            [],
            RuntimeError("unsupported action"),
        ]
    )
    [fallback] = await repo.get_card_stats([1])
    assert fallback.deck_name == "Arete::Queue"


@pytest.mark.asyncio
async def test_get_card_stats_picks_front_by_field_order(repo):
    """Front preview picks the field with lowest `order`, not dict insertion order."""
    repo._invoke = AsyncMock(
        side_effect=[
            [101],
            [
                {
                    "cardId": 101,
                    "note": 1,
                    "deckName": "Math",
                    "fields": {
                        "Back": {"value": "Answer", "order": 1},
                        "Front": {"value": "Question", "order": 0},
                    },
                }
            ],
            [],
        ]
    )
    [s] = await repo.get_card_stats([1])
    assert s.front == "Question"


@pytest.mark.asyncio
async def test_get_review_history_chunks_large_cid_lists_and_sorts_by_ms_id(repo):
    """Large CID lists are deduplicated and chunked by 500; reviews sort by raw ms id."""
    calls: list[list[int]] = []

    async def fake_invoke(action: str, **params):
        assert action == "getReviewsOfCards"
        cids = params["cards"]
        calls.append(cids)
        if 1 in cids:
            return {
                "1": [
                    {"id": 1700000000900, "ease": 4, "ivl": 5, "lastIvl": 1, "time": 1000},
                    {"id": 1700000000100, "ease": 1, "ivl": 1, "lastIvl": 1, "time": 2000},
                ]
            }
        return {"501": [{"id": 1700000000500, "ease": 3, "ivl": 2, "lastIvl": 1, "time": 1500}]}

    repo._invoke = fake_invoke  # type: ignore[method-assign]
    entries = await repo.get_review_history([*range(1, 502), 1, 2])
    assert [len(c) for c in calls] == [500, 1]
    assert [(e.card_id, e.rating) for e in entries] == [(1, 1), (501, 3), (1, 4)]


@pytest.mark.asyncio
async def test_get_card_stats_skips_empty_cards_info_and_enriches_cleanly(repo):
    """Missing/raced CIDs return `{}` from cardsInfo and must not poison FsrsStatsService."""
    from arete.application.stats.metrics_calculator import MetricsCalculator
    from arete.application.stats.service import FsrsStatsService

    async def fake_invoke(action: str, **params):
        if action == "findCards":
            return [101, 102]
        if action == "cardsInfo":
            return [
                {
                    "cardId": 101,
                    "note": 1,
                    "deckName": "Math",
                    "lapses": 0,
                    "factor": 2500,
                    "interval": 5,
                    "due": 10,
                    "reps": 2,
                    "fields": {"Front": {"value": "Q", "order": 0}},
                },
                {},
            ]
        if action == "getFSRSStats":
            return [
                {"cardId": 101, "difficulty": 5.0, "stability": 10.0},
                {"cardId": 102, "error": "Card was not found: 102"},
            ]
        if action == "getHomeDecks":
            return [{"homeDeck": "Math", "filteredDeck": None, "ord": 0}, None]
        if action == "getReviewsOfCards":
            assert params["cards"] == [101]
            return {"101": []}
        raise AssertionError(f"unexpected action: {action}")

    repo._invoke = fake_invoke  # type: ignore[method-assign]
    repo.client.send_writes = AsyncMock(return_value=[False])
    svc = FsrsStatsService(repo, MetricsCalculator())

    enriched = await svc.get_enriched_stats([1, 2])
    assert [e.card_id for e in enriched] == [101]
    assert enriched[0].note_id == 1
