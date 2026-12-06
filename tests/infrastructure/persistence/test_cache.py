import json
import sqlite3
from pathlib import Path, PureWindowsPath

import pytest

from arete.composition.factory import opened_cache
from arete.infrastructure.persistence.cache import ContentCache

# ... (existing tests) ...


def test_note_json_storage(tmp_path):
    """Verify storing and retrieving rendered AnkiNote JSON."""
    db_path = tmp_path / "test_notes.db"
    cache = ContentCache(db_path=db_path)

    md_file = Path("/tmp/note.md")
    card_index = 1
    content_hash = "abc_hash"
    note_json = json.dumps({"nid": "123", "deck": "Default", "fields": {"Front": "A", "Back": "B"}})

    # Initial: None
    assert cache.get_note(md_file, card_index) is None

    # Set note
    cache.set_notes([(md_file, card_index, content_hash, note_json)])

    # Verify retrieval
    # get_note returns (hash, content_json)
    retrieved = cache.get_note(md_file, card_index)
    assert retrieved is not None
    r_hash, r_json = retrieved
    assert r_hash == content_hash
    assert r_json == note_json

    # Check actual persistence in DB
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        row = cursor.execute(
            "SELECT note_json FROM cards WHERE path=? AND idx=?", (md_file.as_posix(), card_index)
        ).fetchone()
        assert row is not None
        assert row[0] == note_json


def test_fuzzy_mtime_matching(tmp_path):
    """Verify fuzzy mtime matching (epsilon check) for file metadata."""
    db_path = tmp_path / "test_stat.db"
    cache = ContentCache(db_path=db_path)

    md_file = Path("/tmp/fuzzy.md")
    current_hash = "hash123"
    meta = {"cards": [1]}

    # Store with specific mtime
    base_mtime = 1700000000.123456
    size = 100
    cache.set_file_meta(md_file, current_hash, meta, mtime=base_mtime, size=size)

    # 1. Exact match
    assert cache.get_file_meta_by_stat(md_file, base_mtime, size) == meta

    # 2. Epsilon match (within 0.001s)
    # +0.0005s
    assert cache.get_file_meta_by_stat(md_file, base_mtime + 0.0005, size) == meta
    # -0.0005s
    assert cache.get_file_meta_by_stat(md_file, base_mtime - 0.0005, size) == meta

    # 3. Epsilon miss (outside 0.001s)
    # +0.002s
    assert cache.get_file_meta_by_stat(md_file, base_mtime + 0.002, size) is None

    # 4. Size mismatch
    assert cache.get_file_meta_by_stat(md_file, base_mtime, size + 1) is None


def test_cache_init(tmp_path):
    # Should create DB file if not exists
    db_path = tmp_path / "test.db"
    ContentCache(db_path=db_path)
    assert db_path.exists()

    # Check tables
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables = {row[0] for row in cursor.fetchall()}
        assert "cards" in tables
        assert "files" in tables


def test_card_hash_roundtrip(tmp_path):
    db_path = tmp_path / "test.db"
    cache = ContentCache(db_path=db_path)

    md_file = Path("/tmp/note.md")

    # Initial: should be None
    assert cache.get_note(md_file, 1) is None

    # Set hash
    cache.set_notes([(md_file, 1, "abc123hash", "{}")])

    # Verify retrieval
    assert cache.get_note(md_file, 1) == ("abc123hash", "{}")

    # Verify update
    cache.set_notes([(md_file, 1, "newhash", "{}")])
    assert cache.get_note(md_file, 1) == ("newhash", "{}")


def test_persistence(tmp_path):
    db_path = tmp_path / "persist.db"

    # Open, write, close (implicitly by letting obj die or just opening new one)
    cache1 = ContentCache(db_path=db_path)
    cache1.set_notes([(Path("f1"), 1, "h1", "{}")])

    # Reopen
    cache2 = ContentCache(db_path=db_path)
    assert cache2.get_note(Path("f1"), 1) == ("h1", "{}")


def test_close_releases_the_database(tmp_path):

    cache = ContentCache(db_path=tmp_path / "c.db")
    cache.close()
    with pytest.raises(sqlite3.ProgrammingError):
        cache.get_note(Path("a.md"), 1)
    (tmp_path / "c.db").unlink()


def test_opened_cache_closes_when_the_block_ends(tmp_path):

    with opened_cache(tmp_path / "c.db") as cache:
        assert cache.get_note(Path("a.md"), 1) is None
    with pytest.raises(sqlite3.ProgrammingError):
        cache.get_note(Path("a.md"), 1)


def test_a_windows_path_is_keyed_with_forward_slashes(tmp_path):
    """The key of a note is one string per note, whichever separator the OS prints."""
    cache = ContentCache(db_path=tmp_path / "c.db")
    cache.set_notes([(PureWindowsPath(r"C:\Vault\sub\n.md"), 1, "h", "{}")])  # type: ignore[list-item]

    assert cache.get_note(PureWindowsPath("C:/Vault/sub/n.md"), 1) == ("h", "{}")  # type: ignore[arg-type]
    [(key,)] = cache._conn.execute("SELECT path FROM cards").fetchall()
    assert key == "C:/Vault/sub/n.md"


def test_custom_db_path_creates_missing_parent_directories(tmp_path):
    db_path = tmp_path / "nested" / "sub" / "cache.db"
    cache = ContentCache(db_path=db_path)
    try:
        assert db_path.exists()
    finally:
        cache.close()


def test_corrupt_cache_db_is_auto_rebuilt_with_wal_mode(tmp_path):
    """A corrupt cache file is unlinked and recreated cleanly in WAL mode."""
    db_path = tmp_path / "corrupt.db"
    db_path.write_bytes(b"NOT A VALID SQLITE DATABASE" * 50)

    cache = ContentCache(db_path=db_path)
    try:
        (mode,) = cache._conn.execute("PRAGMA journal_mode").fetchone()
        assert mode.lower() == "wal"
        cache.set_notes([(Path("/v/a.md"), 1, "h1", "{}")])
        assert cache.get_note(Path("/v/a.md"), 1) == ("h1", "{}")
    finally:
        cache.close()


def test_corrupt_cache_closes_connection_before_unlinking(tmp_path, monkeypatch):
    """Windows raises WinError 32 on unlink if the failed SQLite handle stays open."""
    db_path = tmp_path / "corrupt.db"
    db_path.write_bytes(b"NOT A VALID SQLITE DATABASE" * 50)

    events: list[str] = []
    real_connect = sqlite3.connect

    class TrackingConnection(sqlite3.Connection):
        def close(self) -> None:
            events.append("close")
            super().close()

    def tracking_connect(*args, **kwargs):
        kwargs.setdefault("factory", TrackingConnection)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)

    class TrackingCache(ContentCache):
        def _unlink_corrupt_files(self) -> None:
            events.append("unlink")
            super()._unlink_corrupt_files()

    cache = TrackingCache(db_path=db_path)
    try:
        assert events == ["close", "unlink"]
    finally:
        cache.close()


def test_file_meta_serializes_yaml_dates_and_datetimes(tmp_path):
    """Obsidian YAML date/datetime frontmatter fields round-trip in the stat cache."""
    import datetime

    cache = ContentCache(db_path=tmp_path / "dates.db")
    try:
        meta = {
            "arete": True,
            "created": datetime.date(2026, 1, 15),
            "updated": datetime.datetime(2026, 1, 15, 12, 30),
            "cards": [],
        }
        p1, p2 = Path("/v/one.md"), Path("/v/two.md")
        cache.set_file_meta(p1, "h1", meta, mtime=10.0, size=50)
        cache.set_file_metas([(p2, "h2", meta, 20.0, 60)])

        hit1 = cache.get_file_meta_by_stat(p1, 10.0, 50)
        hit2 = cache.get_file_meta_by_stat(p2, 20.0, 60)
        assert hit1 is not None and hit1["created"] == "2026-01-15"
        assert hit2 is not None and hit2["updated"] == "2026-01-15 12:30:00"
    finally:
        cache.close()
