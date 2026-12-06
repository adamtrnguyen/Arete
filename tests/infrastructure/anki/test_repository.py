"""Tests for AnkiRepository path resolution, lifecycle, and lock-contention reporting."""

import os
import pickle
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from arete.infrastructure.anki.repository import AnkiRepository
from tests.e2e.conftest import PROFILE, make_anki_base


@pytest.fixture
def mock_col():
    with patch("arete.infrastructure.anki.repository.Collection") as mock:
        yield mock


@pytest.fixture
def repo(tmp_path):
    return AnkiRepository(base_path=tmp_path)


def test_init_raises():
    with pytest.raises(ValueError):
        AnkiRepository(base_path=None)


def test_resolve_collection_path_profile_set(repo, tmp_path):
    (tmp_path / "prefs21.db").touch()
    repo.profile_name = "User1"
    assert repo._resolve_collection_path() == tmp_path / "User1" / "collection.anki2"


def test_resolve_collection_path_explicit_profile_without_prefs21(tmp_path):
    repo = AnkiRepository(base_path=tmp_path, profile_name="ExplicitProfile")
    assert repo._resolve_collection_path() == tmp_path / "ExplicitProfile" / "collection.anki2"


@patch("arete.infrastructure.anki.repository.sqlite3")
def test_resolve_collection_path_auto(mock_sqlite, repo, tmp_path):
    (tmp_path / "prefs21.db").touch()
    mock_conn = MagicMock()
    mock_sqlite.connect.return_value = mock_conn
    mock_cursor = MagicMock()
    mock_conn.execute.return_value = mock_cursor
    mock_cursor.fetchone.return_value = (pickle.dumps({"last_loaded_profile_name": "AutoUser"}),)

    path = repo._resolve_collection_path()
    assert path == tmp_path / "AutoUser" / "collection.anki2"
    assert repo.profile_name == "AutoUser"
    connect_args, connect_kwargs = mock_sqlite.connect.call_args
    assert connect_args[0].endswith("?mode=ro")
    assert connect_kwargs.get("uri") is True


def test_resolve_collection_path_missing_prefs(repo):
    with pytest.raises(FileNotFoundError, match="Anki prefs not found"):
        repo._resolve_collection_path()


@patch("arete.infrastructure.anki.repository.sqlite3")
def test_resolve_collection_path_no_global_profile(mock_sqlite, repo, tmp_path):
    (tmp_path / "prefs21.db").touch()
    mock_sqlite.connect.return_value.execute.return_value.fetchone.return_value = None
    with pytest.raises(ValueError, match="Could not read global profile data"):
        repo._resolve_collection_path()


@patch("arete.infrastructure.anki.repository.sqlite3")
def test_resolve_collection_path_no_last_profile(mock_sqlite, repo, tmp_path):
    (tmp_path / "prefs21.db").touch()
    mock_sqlite.connect.return_value.execute.return_value.fetchone.return_value = (
        pickle.dumps({"other": "data"}),
    )
    with pytest.raises(ValueError, match="Could not determine last loaded profile"):
        repo._resolve_collection_path()


def test_enter_error(repo, tmp_path):
    with patch.object(repo, "_resolve_collection_path", return_value=tmp_path / "col.anki2"):
        with patch(
            "arete.infrastructure.anki.repository.Collection",
            side_effect=Exception("Failed to open"),
        ):
            with pytest.raises(OSError, match="Could not open Anki collection"):
                with repo:
                    pass


def test_runtime_errors_when_closed(repo):
    with pytest.raises(RuntimeError, match="Collection not open"):
        repo.find_notes("query")


def test_context_manager_opens_and_closes(mock_col, repo, tmp_path):
    mock_instance = MagicMock()
    mock_col.return_value = mock_instance
    col_path = tmp_path / "c.anki2"

    with patch.object(repo, "_resolve_collection_path", return_value=col_path):
        with repo as r:
            assert r.col is mock_instance
            mock_col.assert_called_with(str(col_path))

    mock_instance.close.assert_called_once()
    assert repo.col is None


def test_context_manager_restores_cwd_even_if_close_raises(mock_col, repo, tmp_path):
    mock_instance = MagicMock()
    mock_instance.close.side_effect = RuntimeError("close failed")
    mock_col.return_value = mock_instance

    original_cwd = Path.cwd()
    with patch.object(repo, "_resolve_collection_path", return_value=tmp_path / "c.anki2"):
        with pytest.raises(RuntimeError, match="close failed"):
            with repo as r:
                os.chdir(tmp_path)
                assert r.col is mock_instance

    assert Path.cwd() == original_cwd
    assert repo.col is None


def test_a_collection_another_process_holds_names_the_way_out(tmp_path):
    """As with Anki open: the hint says Anki holds it, and how to reach it; no guess at why."""
    base = make_anki_base(tmp_path / "anki")
    path = base / PROFILE / "collection.anki2"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys\nfrom anki.collection import Collection\n"
            f"c = Collection({str(path)!r})\nprint('open', flush=True)\nsys.stdin.read()\n",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "open"
        with pytest.raises(OSError) as refused:
            with AnkiRepository(base):
                pass
    finally:
        holder.kill()
        holder.wait(timeout=10)

    text = str(refused.value)
    assert "Anki is running and holds the collection" in text
    assert "backend auto or ankiconnect" in text
    assert "did not answer" not in text
