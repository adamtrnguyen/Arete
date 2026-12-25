"""Stateful Hypothesis model checking and edge-case tests for SQLite `ContentCache`."""

from __future__ import annotations

from pathlib import Path, PureWindowsPath
from typing import Any

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from arete.infrastructure.persistence.cache import ContentCache

_PATHS = st.sampled_from(["a.md", "sub/b.md", "deep/nested/c.md", "space name/d.md"])
_INDICES = st.integers(min_value=1, max_value=4)
_HASHES = st.text(alphabet="abcdef0123456789", min_size=4, max_size=12)
_META_VALUES = st.fixed_dictionaries(
    {
        "arete": st.booleans(),
        "deck": st.sampled_from(["Default", "Math::Calc", "CS"]),
        "count": st.integers(0, 10),
    }
)
_MTIMES = st.floats(min_value=1_700_000_000.0, max_value=1_700_001_000.0, allow_nan=False)
_SIZES = st.integers(min_value=0, max_value=50_000)


class ContentCacheMachine(RuleBasedStateMachine):
    """Verify `ContentCache` against an in-memory dict reference model."""

    def __init__(self) -> None:
        """Open a fresh in-memory SQLite cache and empty reference state."""
        super().__init__()
        self.cache = ContentCache(db_path=Path(":memory:"))
        self.notes: dict[tuple[str, int], tuple[str, str]] = {}
        self.files: dict[str, tuple[float, int, dict[str, Any]]] = {}

    def teardown(self) -> None:
        self.cache.close()

    @rule(
        rows=st.lists(
            st.tuples(_PATHS, _INDICES, _HASHES, _HASHES),
            max_size=5,
        ),
        use_windows_sep=st.booleans(),
    )
    def set_notes_batch(self, rows: list[tuple[str, int, str, str]], use_windows_sep: bool) -> None:
        payload: list[tuple[Path, int, str, str]] = []
        for rel, idx, h, body in rows:
            path_obj: Any = (
                PureWindowsPath(rel.replace("/", "\\")) if use_windows_sep else Path(rel)
            )
            note_json = f'{{"body": "{body}"}}'
            payload.append((path_obj, idx, h, note_json))
            self.notes[(rel, idx)] = (h, note_json)
        self.cache.set_notes(payload)

    @rule(
        rel=_PATHS,
        file_hash=_HASHES,
        meta=_META_VALUES,
        mtime=_MTIMES,
        size=_SIZES,
    )
    def set_single_file_meta(
        self, rel: str, file_hash: str, meta: dict[str, Any], mtime: float, size: int
    ) -> None:
        self.cache.set_file_meta(Path(rel), file_hash, meta, mtime=mtime, size=size)
        self.files[rel] = (mtime, size, meta)

    @rule(
        rows=st.lists(
            st.tuples(_PATHS, _HASHES, _META_VALUES, _MTIMES, _SIZES),
            max_size=4,
        )
    )
    def set_file_metas_batch(self, rows: list[tuple[str, str, dict[str, Any], float, int]]) -> None:
        payload = [(Path(rel), h, meta, mtime, size) for rel, h, meta, mtime, size in rows]
        self.cache.set_file_metas(payload)
        for rel, _h, meta, mtime, size in rows:
            self.files[rel] = (mtime, size, meta)

    @rule()
    def clear_all(self) -> None:
        self.cache.clear()
        self.notes.clear()
        self.files.clear()

    @invariant()
    def notes_match_model(self) -> None:
        for (rel, idx), expected in self.notes.items():
            assert self.cache.get_note(Path(rel), idx) == expected
            # Windows-style separator reads back the exact same row.
            win_path: Any = PureWindowsPath(rel.replace("/", "\\"))
            assert self.cache.get_note(win_path, idx) == expected

    @invariant()
    def file_metas_match_stat_tolerance_model(self) -> None:
        for rel, (mtime, size, expected) in self.files.items():
            path = Path(rel)
            assert self.cache.get_file_meta_by_stat(path, mtime, size) == expected
            assert self.cache.get_file_meta_by_stat(path, mtime + 0.0004, size) == expected
            assert self.cache.get_file_meta_by_stat(path, mtime + 0.002, size) is None
            assert self.cache.get_file_meta_by_stat(path, mtime, size + 1) is None


TestContentCacheStateMachine = ContentCacheMachine.TestCase
TestContentCacheStateMachine.settings = settings(max_examples=30, stateful_step_count=15)


def test_corrupt_stat_meta_json_returns_none_and_logs_warning(tmp_path: Path, caplog) -> None:
    """Corrupt JSON in `files.meta_json` degrades cleanly to a cache miss."""
    cache = ContentCache(db_path=tmp_path / "corrupt_meta.db")
    try:
        cache._conn.execute(
            "INSERT INTO files (path, hash, mtime, size, meta_json) VALUES (?, ?, ?, ?, ?)",
            ("broken.md", "h1", 100.0, 42, "{not-valid-json"),
        )
        cache._conn.commit()
        with caplog.at_level("WARNING"):
            assert cache.get_file_meta_by_stat(Path("broken.md"), 100.0, 42) is None
        assert any("corrupt stat-meta row" in r.getMessage() for r in caplog.records)
    finally:
        cache.close()


def test_empty_batch_writes_are_noops() -> None:
    cache = ContentCache(db_path=Path(":memory:"))
    try:
        cache.set_notes([])
        cache.set_file_metas([])
        assert cache.get_note(Path("a.md"), 1) is None
        assert cache.get_file_meta_by_stat(Path("a.md"), 0.0, 0) is None
    finally:
        cache.close()
