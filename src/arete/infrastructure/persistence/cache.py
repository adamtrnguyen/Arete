import json
import logging
import sqlite3
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from arete.domain.interfaces import ContentCache as ContentCachePort

# Bump when the table layout changes; the cache is rebuilt from the vault on mismatch.
SCHEMA_VERSION = 2


def _key(md_path: Path) -> str:
    """A note's row key: its path as given, with `/` separators on every OS."""
    return Path(md_path).as_posix()


class ContentCache(ContentCachePort):
    def __init__(self, db_path: Path):
        """Open the cache database at `db_path` (or `Path(":memory:")` for an in-memory DB)."""
        if str(db_path) != ":memory:":
            db_path.parent.mkdir(parents=True, exist_ok=True)

        self.db_path = db_path
        self._lock = threading.Lock()
        self.logger = logging.getLogger(__name__)
        self.logger.debug(f"[cache] Using database: {self.db_path}")
        self._files_mem: dict[str, tuple[float, int, str]] | None = None
        self._cards_mem: dict[tuple[str, int], tuple[str, str | None]] | None = None
        self._graph_files_mem: dict[str, tuple[float, int, str]] | None = None
        self._conn = self._open_with_recovery()

    def _open_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        try:
            if str(self.db_path) != ":memory:":
                conn.execute("PRAGMA busy_timeout = 5000")
                conn.execute("PRAGMA journal_mode = WAL")
        except Exception:
            conn.close()
            raise
        return conn

    def _unlink_corrupt_files(self) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(f"{self.db_path}{suffix}").unlink(missing_ok=True)

    def _open_with_recovery(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = None
        try:
            conn = self._open_conn()
            self._conn = conn
            self._init_db()
            return conn
        except sqlite3.DatabaseError as e:
            if conn is not None:
                conn.close()
            if str(self.db_path) == ":memory:":
                raise
            self.logger.warning(f"[cache] corrupt database {self.db_path} ({e}); rebuilding")
            self._unlink_corrupt_files()
            conn = self._open_conn()
            self._conn = conn
            self._init_db()
            return conn

    def _init_db(self):
        """Create the schema.

        The cache is regenerable, so a schema change never migrates: on a `user_version`
        mismatch the tables are dropped and rebuilt.
        """
        with self._lock:
            (version,) = self._conn.execute("PRAGMA user_version").fetchone()
            if version != SCHEMA_VERSION:
                if version:
                    self.logger.info(
                        f"[cache] schema v{version} -> v{SCHEMA_VERSION}: rebuilding {self.db_path}"
                    )
                self._conn.execute("DROP TABLE IF EXISTS cards")
                self._conn.execute("DROP TABLE IF EXISTS files")
                self._conn.execute("DROP TABLE IF EXISTS graph_files")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS cards (
                    path TEXT,
                    idx INTEGER,
                    hash TEXT,
                    note_json TEXT,
                    PRIMARY KEY (path, idx)
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS files (
                    path TEXT PRIMARY KEY,
                    hash TEXT,
                    mtime REAL,
                    size INTEGER,
                    meta_json TEXT
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS graph_files (
                    path TEXT PRIMARY KEY,
                    mtime REAL,
                    size INTEGER,
                    meta_json TEXT
                )
            """)
            self._conn.execute("DROP INDEX IF EXISTS i_cards_path")
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._conn.commit()

    def preload(self) -> None:
        """Load `files`, `cards`, and `graph_files` into memory in 3 bulk queries."""
        with self._lock:
            self._files_mem = {
                path: (mtime, size, meta_json)
                for path, mtime, size, meta_json in self._conn.execute(
                    "SELECT path, mtime, size, meta_json FROM files"
                )
            }
            self._cards_mem = {
                (path, idx): (h, note_json)
                for path, idx, h, note_json in self._conn.execute(
                    "SELECT path, idx, hash, note_json FROM cards"
                )
            }
            self._graph_files_mem = {
                path: (mtime, size, meta_json)
                for path, mtime, size, meta_json in self._conn.execute(
                    "SELECT path, mtime, size, meta_json FROM graph_files"
                )
            }

    def _decode_stat_row(self, md_path: Path, raw_json: str, label: str) -> dict[str, Any] | None:
        try:
            res = json.loads(raw_json)
            self.logger.debug(f"[cache] {label} hit for {md_path.name}")
            return res
        except Exception as e:
            self.logger.warning(f"[cache] corrupt {label} row for {md_path.name}: {e}")
            return None

    def get_note(self, md_path: Path, card_index: int) -> tuple[str, str | None] | None:
        key = (_key(md_path), card_index)
        with self._lock:
            if self._cards_mem is not None:
                return self._cards_mem.get(key)
            cur = self._conn.execute(
                "SELECT hash, note_json FROM cards WHERE path = ? AND idx = ?",
                key,
            )
            row = cur.fetchone()
            return (row[0], row[1]) if row else None

    def set_notes(self, rows: Iterable[tuple[Path, int, str, str]]) -> None:
        """Write many (path, index, hash, note_json) rows in one transaction.

        All rows are written or, if any write fails, none: a failure can only leave
        cards unrecorded, so the next sync checks them again.
        """
        params = [(_key(p), idx, h, nj) for p, idx, h, nj in rows]
        if not params:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO cards (path, idx, hash, note_json) VALUES (?, ?, ?, ?)",
                params,
            )
            if self._cards_mem is not None:
                for p_str, idx, h, nj in params:
                    self._cards_mem[(p_str, idx)] = (h, nj)

    def get_file_meta_by_stat(
        self, md_path: Path, mtime: float, size: int
    ) -> dict[str, Any] | None:
        p_str = _key(md_path)
        with self._lock:
            if self._files_mem is not None:
                entry = self._files_mem.get(p_str)
                if entry is None:
                    return None
                saved_mtime, saved_size, raw_json = entry
                if saved_size == size and abs(saved_mtime - mtime) < 0.001:
                    return self._decode_stat_row(md_path, raw_json, "stat-meta")
                return None
            # We use an epsilon for mtime because file system vs python float can vary slightly.
            # 1ms tolerance should be plenty.
            cur = self._conn.execute(
                """
                SELECT meta_json FROM files
                WHERE path = ?
                  AND size = ?
                  AND ABS(mtime - ?) < 0.001
                """,
                (p_str, size, mtime),
            )
            row = cur.fetchone()
            return self._decode_stat_row(md_path, row[0], "stat-meta") if row else None

    def set_file_meta(
        self,
        md_path: Path,
        current_hash: str,
        meta: dict[str, Any],
        mtime: float = 0,
        size: int = 0,
    ):
        p_str = _key(md_path)
        json_str = json.dumps(meta, default=str)
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO files (path, hash, mtime, size, meta_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (p_str, current_hash, mtime, size, json_str),
            )
            self._conn.commit()
            if self._files_mem is not None:
                self._files_mem[p_str] = (mtime, size, json_str)

    def set_file_metas(self, rows: Iterable[tuple[Path, str, dict[str, Any], float, int]]) -> None:
        """Write many (path, hash, meta, mtime, size) rows in one transaction, all or none."""
        params = [
            (_key(p), h, mtime, size, json.dumps(meta, default=str))
            for p, h, meta, mtime, size in rows
        ]
        if not params:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO files (path, hash, mtime, size, meta_json) "
                "VALUES (?, ?, ?, ?, ?)",
                params,
            )
            if self._files_mem is not None:
                for p_str, _h, mtime, size, json_str in params:
                    self._files_mem[p_str] = (mtime, size, json_str)

    def get_graph_meta_by_stat(
        self, md_path: Path, mtime: float, size: int
    ) -> dict[str, Any] | None:
        p_str = _key(md_path)
        with self._lock:
            if self._graph_files_mem is not None:
                entry = self._graph_files_mem.get(p_str)
                if entry is None:
                    return None
                saved_mtime, saved_size, raw_json = entry
                if saved_size == size and abs(saved_mtime - mtime) < 0.001:
                    return self._decode_stat_row(md_path, raw_json, "graph-meta")
                return None
            cur = self._conn.execute(
                """
                SELECT meta_json FROM graph_files
                WHERE path = ?
                  AND size = ?
                  AND ABS(mtime - ?) < 0.001
                """,
                (p_str, size, mtime),
            )
            row = cur.fetchone()
            return self._decode_stat_row(md_path, row[0], "graph-meta") if row else None

    def set_graph_metas(self, rows: Iterable[tuple[Path, dict[str, Any], float, int]]) -> None:
        """Write many `(path, meta, mtime, size)` graph-cache rows in one transaction."""
        params = [
            (_key(p), mtime, size, json.dumps(meta, default=str)) for p, meta, mtime, size in rows
        ]
        if not params:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO graph_files (path, mtime, size, meta_json) "
                "VALUES (?, ?, ?, ?)",
                params,
            )
            if self._graph_files_mem is not None:
                for p_str, mtime, size, json_str in params:
                    self._graph_files_mem[p_str] = (mtime, size, json_str)

    def clear(self):
        with self._lock:
            self._conn.execute("DELETE FROM cards")
            self._conn.execute("DELETE FROM files")
            self._conn.execute("DELETE FROM graph_files")
            self._conn.commit()
            if self._files_mem is not None:
                self._files_mem.clear()
            if self._cards_mem is not None:
                self._cards_mem.clear()
            if self._graph_files_mem is not None:
                self._graph_files_mem.clear()

    def close(self) -> None:
        """Close the database. Windows cannot delete or replace a file held open."""
        with self._lock:
            self._files_mem = None
            self._cards_mem = None
            self._graph_files_mem = None
            self._conn.close()
