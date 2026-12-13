"""Contract tests for Arete's CLI philosophy: secrets, exit codes, config, locks, and I/O."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from arete.application import report_service
from arete.application.config import (
    config_dir,
    default_cache_path,
    default_config_path,
    default_log_dir,
    default_reports_path,
    resolve_config,
)
from arete.composition.orchestrator import EXIT_SYNC_LOCKED
from arete.infrastructure.persistence.sync_lock import exclusive_lock, lock_path_for
from arete.interface.anki_commands import anki_app
from arete.interface.cli import app
from arete.interface.config_commands import config_app
from arete.interface.queue_commands import graph_app
from arete.interface.vault_commands import vault_app

runner = CliRunner()


# --- Typer app safety defaults ---


@pytest.mark.parametrize("typer_app", [app, vault_app, anki_app, config_app, graph_app])
def test_every_typer_app_disables_pretty_exception_locals_and_shows_help(typer_app):
    assert typer_app.pretty_exceptions_show_locals is False
    assert typer_app.info.no_args_is_help is True


# --- Secret redaction in config show ---


def test_config_show_redacts_api_key_when_set(monkeypatch):
    monkeypatch.setenv("ARETE_ANKI_CONNECT_API_KEY", "super-secret-token")
    res = runner.invoke(app, ["config", "show"])
    assert res.exit_code == 0
    assert "super-secret-token" not in res.stdout
    data = json.loads(res.stdout)
    assert data["anki_connect_api_key"] == "***"


def test_config_show_leaves_unset_api_key_as_null():
    res = runner.invoke(app, ["config", "show"])
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data["anki_connect_api_key"] is None


# --- Global --config and pre-flight config errors ---


def test_global_config_flag_loads_explicit_toml(tmp_path):
    custom = tmp_path / "custom.toml"
    custom.write_text('backend = "ankiconnect"\nverbose = 2\n', encoding="utf-8")

    res = runner.invoke(app, ["--config", str(custom), "config", "show"])
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data["backend"] == "ankiconnect"
    assert data["verbose"] == 2


def test_missing_explicit_config_exits_1_cleanly(tmp_path):
    missing = tmp_path / "nope.toml"
    res = runner.invoke(app, ["--config", str(missing), "config", "show"])
    assert res.exit_code == 1
    assert "Config file not found" in res.stderr
    assert res.stdout == ""


def test_sync_json_malformed_toml_emits_json_error_without_traceback(tmp_path):
    bad_toml = tmp_path / "broken.toml"
    bad_toml.write_text("backend = [unclosed\n", encoding="utf-8")
    vault = tmp_path / "vault"
    vault.mkdir()

    res = runner.invoke(app, ["--config", str(bad_toml), "sync", str(vault), "--json"])
    assert res.exit_code == 1
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    assert "Invalid TOML" in payload["message"]
    assert "Traceback" not in res.stderr


def test_invalid_backend_rejected_by_typer_with_exit_2(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    for args in (
        ["sync", str(vault), "--backend", "bogus"],
        ["queue", str(vault), "--backend", "bogus"],
        ["report", "--clear", "0", "--backend", "bogus"],
        ["anki", "decks", "--backend", "bogus"],
    ):
        res = runner.invoke(app, args)
        assert res.exit_code == 2, args


# --- Centralized ~/.config/arete paths (immune to XDG_CONFIG_HOME GUI desync) ---


def test_default_paths_centralize_under_dot_config_arete(monkeypatch, tmp_path):
    # Even if a shell sets XDG_CONFIG_HOME, Arete stays at ~/.config/arete so macOS GUI apps
    # (Anki.app / Obsidian.app) and terminal CLI always share reports.json, cache.db, config.toml.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "ignored-xdg"))
    expected_root = Path.home() / ".config" / "arete"

    assert config_dir() == expected_root
    assert default_config_path() == expected_root / "config.toml"
    assert default_log_dir() == expected_root / "logs"
    assert default_cache_path() == expected_root / "cache.db"
    assert default_reports_path() == expected_root / "reports.json"
    assert report_service.reports_path() == expected_root / "reports.json"

    cfg = resolve_config({})
    assert cfg.log_dir == (expected_root / "logs").resolve()


def test_api_key_is_not_a_cli_flag():
    for args in (["sync", "--help"], ["queue", "--help"], ["anki", "decks", "--help"]):
        res = runner.invoke(app, args)
        assert res.exit_code == 0
        assert "--anki-connect-api-key" not in res.stdout


# --- Lazy Anki filesystem detection ---


def test_non_anki_commands_do_not_probe_anki_paths(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".obsidian").mkdir()
    (vault / "Note.md").write_text(
        "---\narete: true\ndeck: Math\ncards:\n  - id: arete_01ARZ3NDEKTSV4RRFFQ69G5FAV\n"
        "    Front: Q\n    Back: A\n---\n",
        encoding="utf-8",
    )

    with patch(
        "arete.application.config.detect_anki_paths",
        side_effect=AssertionError("detect_anki_paths should not run"),
    ):
        assert runner.invoke(app, ["graph", "check", str(vault), "--json"]).exit_code == 0
        assert runner.invoke(app, ["graph", "export", str(vault)]).exit_code == 0
        assert runner.invoke(app, ["vault", "format", str(vault), "--dry-run"]).exit_code == 0


# --- Report --clear safety & validation ---


def test_report_clear_validates_config_before_mutating_reports(tmp_path, monkeypatch):
    reports_file = tmp_path / "reports.json"
    initial = [{"cid": 101, "file_path": "a.md", "line": 1, "note": "typo"}]
    reports_file.write_text(json.dumps(initial), encoding="utf-8")
    monkeypatch.setattr(report_service, "REPORTS_PATH", reports_file)

    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text("backend = [broken\n", encoding="utf-8")

    res = runner.invoke(app, ["--config", str(bad_toml), "report", "--clear", "0"])
    assert res.exit_code == 1
    assert json.loads(reports_file.read_text(encoding="utf-8")) == initial


def test_report_clear_rejects_negative_index():
    res = runner.invoke(app, ["report", "--clear", "-1"])
    assert res.exit_code == 2


# --- Vault tilde expansion, fix --json, and format sync lock ---


def test_vault_check_and_fix_expand_tilde_and_fix_supports_json(tmp_path, monkeypatch):
    note = tmp_path / "note.md"
    note.write_text(
        "---\narete: true\ndeck: Math\ncards:\n\t- Front: Q\n\t  Back: A\n---\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    # Tilde works for vault check (tab error -> exit 1 in --json too)
    check_res = runner.invoke(app, ["vault", "check", "~/note.md", "--json"])
    assert check_res.exit_code == 1
    assert json.loads(check_res.stdout)["ok"] is False

    # Tilde works for vault fix --json (changed=True, still_has_errors=False)
    fix_res = runner.invoke(app, ["vault", "fix", "~/note.md", "--json"])
    assert fix_res.exit_code == 0
    assert json.loads(fix_res.stdout) == {"changed": True, "still_has_errors": False}

    # Running fix again reports changed=False
    noop_res = runner.invoke(app, ["vault", "fix", "~/note.md", "--json"])
    assert noop_res.exit_code == 0
    assert json.loads(noop_res.stdout) == {"changed": False, "still_has_errors": False}


def test_vault_format_exits_75_when_sync_lock_held(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    cache_db = tmp_path / "cache.db"
    monkeypatch.setenv("ARETE_CACHE_DB", str(cache_db))

    with exclusive_lock(lock_path_for(cache_db)):
        res = runner.invoke(app, ["vault", "format", str(vault)])

    assert res.exit_code == EXIT_SYNC_LOCKED
    assert "Another Arete sync is running" in res.stderr


# --- Anki negative ID rejection & global config verbosity ---


def test_anki_rejects_negative_ids_in_both_csv_and_json():
    for raw in ("-1", "[-1]", '["-5"]'):
        res = runner.invoke(
            app,
            ["anki", "suspend", "--cids", raw, "--backend", "ankiconnect"],
        )
        assert res.exit_code == 1, raw
        assert res.stdout == ""


def test_config_toml_verbosity_applies_to_non_sync_commands(tmp_path):
    cfg_file = tmp_path / "quiet.toml"
    cfg_file.write_text("verbose = 0\n", encoding="utf-8")
    vault = tmp_path / "vault"
    vault.mkdir()

    res = runner.invoke(app, ["--config", str(cfg_file), "graph", "check", str(vault)])
    assert res.exit_code == 0
    assert logging.getLogger("arete").level == logging.WARNING
