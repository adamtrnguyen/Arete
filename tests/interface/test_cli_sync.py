"""Tests for the sync CLI command."""

import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from typer.testing import CliRunner

from arete.interface.cli import app

runner = CliRunner()


def strip_ansi(text):
    ansi_escape = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
    return ansi_escape.sub("", text)


def test_sync_command_help():
    """Test sync command help text."""
    result = runner.invoke(app, ["sync", "--help"])
    assert result.exit_code == 0
    output = strip_ansi(result.stdout)
    assert "Sync your Obsidian notes to Anki" in output
    assert "--prune" in output
    assert "--backend" in output


@patch("arete.composition.orchestrator.run_sync_logic")
@patch("arete.interface._common.resolve_config")
def test_sync_command_basic(mock_resolve_config, mock_run_sync, tmp_path):
    """Test basic sync command execution."""
    mock_config = MagicMock()
    mock_resolve_config.return_value = mock_config
    mock_run_sync.return_value = None

    result = runner.invoke(app, ["sync", str(tmp_path)])

    assert result.exit_code == 0
    mock_resolve_config.assert_called_once()
    mock_run_sync.assert_called_once()

    call_args = mock_resolve_config.call_args[0][0]
    assert str(call_args["root_input"]) == str(tmp_path)


@patch("arete.composition.orchestrator.run_sync_logic")
@patch("arete.interface._common.resolve_config")
def test_sync_command_with_flags(mock_resolve_config, mock_run_sync, tmp_path):
    """Test sync command with various flags."""
    mock_config = MagicMock()
    mock_resolve_config.return_value = mock_config
    mock_run_sync.return_value = None

    result = runner.invoke(
        app,
        [
            "sync",
            str(tmp_path),
            "--prune",
            "--force",
            "--dry-run",
            "--backend",
            "ankiconnect",
            "--workers",
            "4",
        ],
    )

    assert result.exit_code == 0

    call_args = mock_resolve_config.call_args[0][0]
    assert call_args["prune"] is True
    assert call_args["force"] is True
    assert call_args["dry_run"] is True
    assert call_args["backend"] == "ankiconnect"
    assert call_args["workers"] == 4


@patch("arete.composition.orchestrator.run_sync_logic")
@patch("arete.interface._common.resolve_config")
def test_sync_command_verbose_flag(mock_resolve_config, mock_run_sync):
    """Test verbose flag increments verbosity above default 1 and omits when absent."""
    mock_config = MagicMock()
    mock_resolve_config.return_value = mock_config
    mock_run_sync.return_value = None

    result = runner.invoke(app, ["sync", "."])
    assert result.exit_code == 0
    call_args = mock_resolve_config.call_args[0][0]
    assert "verbose" not in call_args

    result = runner.invoke(app, ["-v", "sync", "."])
    assert result.exit_code == 0
    call_args = mock_resolve_config.call_args[0][0]
    assert call_args["verbose"] == 2

    result = runner.invoke(app, ["-v", "-v", "sync", "."])
    assert result.exit_code == 0
    call_args = mock_resolve_config.call_args[0][0]
    assert call_args["verbose"] == 3


@patch("arete.composition.orchestrator.run_sync_logic")
def test_sync_preserves_env_config_when_boolean_flags_omitted(mock_run_sync, monkeypatch, tmp_path):
    """Omitting --prune/--dry-run/-v must not clobber ARETE_* env vars or config.toml."""
    mock_run_sync.return_value = None
    monkeypatch.setenv("ARETE_PRUNE", "true")
    monkeypatch.setenv("ARETE_DRY_RUN", "true")
    monkeypatch.setenv("ARETE_VERBOSE", "2")

    result = runner.invoke(app, ["sync", str(tmp_path)])
    assert result.exit_code == 0
    cfg = mock_run_sync.call_args[0][0]
    assert cfg.prune is True
    assert cfg.dry_run is True
    assert cfg.verbose == 2

    result = runner.invoke(app, ["sync", str(tmp_path), "--no-prune", "--no-dry-run"])
    assert result.exit_code == 0
    cfg = mock_run_sync.call_args[0][0]
    assert cfg.prune is False
    assert cfg.dry_run is False


@patch("arete.composition.orchestrator.run_sync_logic")
@patch("arete.interface._common.resolve_config")
def test_sync_command_anki_base(mock_resolve_config, mock_run_sync, tmp_path):
    """Test custom Anki base directory option on sync."""
    mock_resolve_config.return_value = MagicMock()
    mock_run_sync.return_value = None

    result = runner.invoke(app, ["sync", str(tmp_path), "--anki-base", str(tmp_path / "anki")])
    assert result.exit_code == 0
    call_args = mock_resolve_config.call_args[0][0]
    assert call_args["anki_base"] == tmp_path / "anki"


@patch("arete.composition.orchestrator.run_sync_logic")
@patch("arete.interface._common.resolve_config")
def test_sync_command_no_path_uses_cwd(mock_resolve_config, mock_run_sync):
    """Test sync without path argument defaults to CWD."""
    mock_config = MagicMock()
    mock_resolve_config.return_value = mock_config
    mock_run_sync.return_value = None

    result = runner.invoke(app, ["sync"])

    assert result.exit_code == 0
    call_args = mock_resolve_config.call_args[0][0]
    assert "root_input" not in call_args or call_args["root_input"] is None


@patch("arete.composition.orchestrator.run_sync_logic")
@patch("arete.interface._common.resolve_config")
def test_sync_command_anki_connect_url(mock_resolve_config, mock_run_sync):
    """Test custom AnkiConnect URL."""
    mock_config = MagicMock()
    mock_resolve_config.return_value = mock_config
    mock_run_sync.return_value = None

    result = runner.invoke(app, ["sync", ".", "--anki-connect-url", "http://custom:9999"])

    assert result.exit_code == 0
    call_args = mock_resolve_config.call_args[0][0]
    assert call_args["anki_connect_url"] == "http://custom:9999"


@patch("arete.composition.orchestrator.run_sync_logic")
@patch("arete.interface._common.resolve_config")
def test_sync_command_clear_cache(mock_resolve_config, mock_run_sync):
    """Test --clear-cache flag."""
    mock_config = MagicMock()
    mock_resolve_config.return_value = mock_config
    mock_run_sync.return_value = None

    result = runner.invoke(app, ["sync", ".", "--clear-cache"])

    assert result.exit_code == 0
    call_args = mock_resolve_config.call_args[0][0]
    assert call_args["clear_cache"] is True


@patch("arete.composition.orchestrator.run_sync_logic")
@patch("arete.interface._common.resolve_config")
def test_only_yes_confirms_a_prune(mock_resolve_config, mock_run_sync, tmp_path):
    """--force re-sends cards; --yes is the one flag that confirms a prune."""
    from arete.interface.sync_commands import _confirm_prune_at_prompt

    mock_resolve_config.return_value = MagicMock()
    mock_run_sync.return_value = None

    runner.invoke(app, ["sync", str(tmp_path), "--prune", "--force"])
    kwargs = mock_run_sync.call_args.kwargs
    assert kwargs["confirm_prune"] is False
    assert kwargs["prompt"] is _confirm_prune_at_prompt

    runner.invoke(app, ["sync", str(tmp_path), "--prune", "--yes"])
    assert mock_run_sync.call_args.kwargs["confirm_prune"] is True


# --- sync --json ---


def _json_sync(execute, *args: str, keep_going: bool = False):
    """Run `arete sync --json <args>` with execute_sync replaced; return the result."""
    config = MagicMock(keep_going=keep_going)
    with (
        patch("arete.interface.sync_commands.resolve_cli_config", return_value=config),
        patch("arete.composition.orchestrator.execute_sync", execute),
    ):
        return runner.invoke(app, ["sync", ".", "--json", *args])


def test_json_never_prompts_and_passes_yes_through():
    from arete.application.sync.pipeline import RunStats

    execute = AsyncMock(return_value=RunStats(1, 1, 0))
    _json_sync(execute, "--prune")
    assert execute.call_args.kwargs == {
        "confirm_prune": False,
        "prompt": None,
        "progress_tracker": None,
    }
    _json_sync(execute, "--prune", "--yes")
    assert execute.call_args.kwargs == {
        "confirm_prune": True,
        "prompt": None,
        "progress_tracker": None,
    }


def test_json_stdout_holds_the_report_alone():
    from arete.application.sync.pipeline import RunStats

    async def chatty(*_a, **_k):
        print("a library that prints")
        return RunStats(2, 1, 0)

    result = _json_sync(chatty)
    assert result.exit_code == 0
    assert json.loads(result.stdout)["changed"] == 1
    assert "a library that prints" in result.stderr


def test_json_errors_exit_1_with_a_message_unless_keep_going():
    from arete.application.sync.pipeline import RunStats

    execute = AsyncMock(return_value=RunStats(3, 1, 2))
    result = _json_sync(execute)
    assert result.exit_code == 1
    report = json.loads(result.stdout)
    assert report["ok"] is False
    assert report["errors"] == 2
    assert report["message"] == "2 errors during sync"

    result = _json_sync(execute, keep_going=True)
    assert result.exit_code == 0
    assert json.loads(result.stdout)["ok"] is True


def test_json_a_run_that_stops_early_still_prints_its_reason(caplog):
    from arete.domain.models import AddonOutdated

    outdated = AddonOutdated("Update the arete_ankiconnect add-on and restart Anki.")
    result = _json_sync(AsyncMock(side_effect=outdated))
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {
        "ok": False,
        "generated": 0,
        "changed": 0,
        "errors": 0,
        "message": "Update the arete_ankiconnect add-on and restart Anki.",
        "prune": None,
    }

    result = _json_sync(AsyncMock(side_effect=RuntimeError("disk on fire")))
    assert result.exit_code == 1
    assert json.loads(result.stdout)["message"] == "disk on fire"
    assert any(r.exc_info for r in caplog.records), "the traceback goes to the log"


def test_the_prompt_accepts_only_yes():
    from arete.interface.sync_commands import _confirm_prune_at_prompt

    for answer, expected in [("yes", True), (" YES ", True), ("y", False), ("", False)]:
        with patch("builtins.input", return_value=answer):
            assert _confirm_prune_at_prompt(None) is expected

    with patch("builtins.input", side_effect=EOFError):
        assert _confirm_prune_at_prompt(None) is False


def test_cli_and_sync_logging_do_not_duplicate_output(tmp_path, capsys):
    from arete.application.utils.logging import close_run_log, setup_logging
    from arete.interface._common import configure_cli_logging

    configure_cli_logging(0)
    log, _, _ = setup_logging(tmp_path, verbose=1)
    try:
        log.info("single-line-check")
    finally:
        close_run_log(log)

    captured = capsys.readouterr()
    assert captured.err.count("single-line-check") == 1
    assert captured.out == ""


def test_configure_cli_logging_survives_closed_stderr_stream():
    """A closed temporary sys.stderr (e.g. CliRunner) must not break later logging calls."""
    import io
    import logging
    import sys

    from arete.application.utils.logging import close_run_log
    from arete.interface._common import configure_cli_logging

    arete_logger = logging.getLogger("arete")
    close_run_log(arete_logger)
    orig_stderr = sys.stderr
    try:
        temp_err = io.StringIO()
        sys.stderr = temp_err
        configure_cli_logging(0)
        temp_err.close()

        next_err = io.StringIO()
        sys.stderr = next_err
        # Even before configure_cli_logging is called again, emitting must not hit closed stream.
        logging.getLogger("arete.test").info("after-close")
        assert "after-close" in next_err.getvalue()
    finally:
        sys.stderr = orig_stderr
        close_run_log(arete_logger)


def test_json_a_locked_sync_exits_75_with_the_line():
    from arete.composition.orchestrator import SyncLocked

    result = _json_sync(AsyncMock(side_effect=SyncLocked(Path("/c/cache.db.lock"))))

    assert result.exit_code == 75
    report = json.loads(result.stdout)
    assert report["ok"] is False
    assert report["message"].startswith("Another Arete sync is running")
    assert "Another Arete sync is running" in result.stderr


def test_json_a_terminated_sync_exits_143_with_the_line():
    import asyncio

    from arete.composition.orchestrator import SYNC_TERMINATED_MESSAGE

    result = _json_sync(AsyncMock(side_effect=asyncio.CancelledError()))

    assert result.exit_code == 143
    report = json.loads(result.stdout)
    assert report["ok"] is False
    assert report["message"] == SYNC_TERMINATED_MESSAGE
    assert SYNC_TERMINATED_MESSAGE in result.stderr


def test_sync_nonexistent_path_exits_1(tmp_path):
    missing = tmp_path / "does-not-exist"
    res = runner.invoke(app, ["sync", str(missing)])
    assert res.exit_code == 1
    assert "Path not found" in res.stderr

    json_res = runner.invoke(app, ["sync", str(missing), "--json"])
    assert json_res.exit_code == 1
    assert "Path not found" in json_res.stderr
    payload = json.loads(json_res.stdout)
    assert payload["ok"] is False
    assert "Path not found" in payload["message"]


def test_json_vault_root_unknown_exits_1_without_traceback(caplog):
    from arete.application.config import VaultRootUnknown

    err = VaultRootUnknown(Path("/tmp/lone.md"))
    result = _json_sync(AsyncMock(side_effect=err))
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["message"] == str(err)
    assert not any(r.exc_info for r in caplog.records)
