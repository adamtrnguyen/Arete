"""CLI integration tests — typer.testing.CliRunner against real Anki."""

import re

from typer.testing import CliRunner

from arete.interface.cli import app

runner = CliRunner()


def test_cli_sync(vault_factory, anki_url, setup_anki):
    """Basic CLI sync via CliRunner."""
    vault = vault_factory(
        {
            "cli_test.md": """\
---
deck: IntegrationTest
arete: true
cards:
  - nid: null
    Front: CLI Sync Card
    Back: Via CliRunner
---
"""
        }
    )
    result = runner.invoke(
        app,
        ["-v", "sync", str(vault), "--anki-connect-url", anki_url, "--clear-cache"],
    )
    assert result.exit_code == 0, f"CLI failed:\n{result.output}"
    assert "updated/added=" in result.output or "summary" in result.output

    content = (vault / "cli_test.md").read_text()
    assert re.search(r"nid:\s*['\"]?\d+['\"]?", content), "NID not written back"


def test_cli_sync_dry_run(vault_factory, anki_url, setup_anki):
    """CLI sync with --dry-run produces no mutations."""
    vault = vault_factory(
        {
            "dry.md": """\
---
deck: IntegrationTest
arete: true
cards:
  - nid: null
    Front: Dry Run Card
    Back: Should not sync
---
"""
        }
    )
    result = runner.invoke(
        app,
        [
            "-v",
            "sync",
            str(vault),
            "--anki-connect-url",
            anki_url,
            "--dry-run",
            "--clear-cache",
        ],
    )
    assert result.exit_code == 0, f"CLI failed:\n{result.output}"

    content = (vault / "dry.md").read_text()
    assert not re.search(r"nid:\s*['\"]?\d+['\"]?", content), "NID should not appear in dry-run"
