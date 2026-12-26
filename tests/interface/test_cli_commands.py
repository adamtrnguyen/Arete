"""Tests for CLI commands: help, init, config, anki subcommands, queue, graph, and humanize_error."""

import json
from pathlib import Path

import httpx
import respx
from typer.testing import CliRunner

from arete.application.config import AppConfig
from arete.application.queue.builder import QueueBuildResult
from arete.application.validation import humanize_error
from arete.domain.graph import CardNode, DependencyGraph
from arete.domain.stats.models import CardStatsAggregate, FsrsMemoryState
from arete.interface.cli import app
from tests.fakes.stats import FakeStatsRepository

runner = CliRunner()


class _FakeQueueBridge:
    """Minimal typed bridge double for queue algorithm dispatch tests."""

    def __init__(self, due_nids: list[int], arete_ids: list[str]) -> None:
        self._due_nids = due_nids
        self._arete_ids = arete_ids
        self.closed = False

    async def get_due_cards(
        self, deck_name: str | None = None, include_new: bool = False
    ) -> list[int]:
        del deck_name, include_new
        return list(self._due_nids)

    async def map_nids_to_arete_ids(self, nids: list[int]) -> list[str]:
        del nids
        return list(self._arete_ids)

    async def close(self) -> None:
        self.closed = True


# --- Help ---


def test_cli_help():
    """Test that help text is displayed correctly."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "arete: Pro-grade Obsidian to Anki sync tool" in result.stdout
    assert "sync" in result.stdout
    assert "init" in result.stdout
    assert "config" in result.stdout


def test_cli_help_shows_new_subgroups():
    """Subgroups (vault, anki, graph, queue) appear in --help."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "vault" in result.stdout
    assert "anki" in result.stdout
    assert "graph" in result.stdout
    assert "queue" in result.stdout


def test_cli_version_flag():
    for flag in ("--version", "-V"):
        result = runner.invoke(app, [flag])
        assert result.exit_code == 0
        assert result.stdout.strip().startswith("arete ")


def test_subgroups_display_help_when_invoked_without_args():
    for group in ("config", "vault", "anki", "graph"):
        result = runner.invoke(app, [group])
        assert "Commands" in result.output, group


# --- Init ---


def test_init_command(monkeypatch):
    """Test init command calls the wizard."""
    calls: list[bool] = []

    def fake_wizard() -> bool:
        calls.append(True)
        return True

    monkeypatch.setattr("arete.interface.wizard.run_init_wizard", fake_wizard)
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 0
    assert calls == [True]


def test_init_command_exits_1_on_wizard_failure(monkeypatch):
    calls: list[bool] = []

    def fake_wizard() -> bool:
        calls.append(True)
        return False

    monkeypatch.setattr("arete.interface.wizard.run_init_wizard", fake_wizard)
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 1
    assert calls == [True]


# --- Config ---


def test_config_show_command(monkeypatch, tmp_path):
    """Test config show command displays resolved JSON."""
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("ARETE_ROOT_INPUT", str(vault))
    monkeypatch.setenv("ARETE_BACKEND", "auto")

    result = runner.invoke(app, ["config", "show"])

    assert result.exit_code == 0
    output_data = json.loads(result.stdout)
    assert Path(output_data["root_input"]) == vault.resolve()
    assert output_data["backend"] == "auto"


# --- Anki Subcommands ---


def _sample_stats() -> list[CardStatsAggregate]:
    return [
        CardStatsAggregate(
            card_id=123,
            note_id=1,
            deck_name="Default",
            lapses=0,
            ease=2500,
            interval=1,
            due=123456,
            reps=5,
            fsrs=FsrsMemoryState(stability=5.0, difficulty=0.5),
            last_review=1000000,
        )
    ]


def test_anki_stats_command(monkeypatch):
    fake_repo = FakeStatsRepository(card_stats=_sample_stats())

    async def fake_get_repo(_config: AppConfig) -> FakeStatsRepository:
        return fake_repo

    monkeypatch.setattr("arete.composition.factory.get_stats_repo", fake_get_repo)

    result = runner.invoke(
        app,
        [
            "anki",
            "stats",
            "--nids",
            "123",
            "--backend",
            "ankiconnect",
            "--anki-connect-url",
            "http://fake",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload[0]["difficulty"] == 0.5
    assert fake_repo.requested_nids == [[123]]
    assert fake_repo.closed is True


def test_anki_stats_reads_nids_from_stdin(monkeypatch):
    fake_repo = FakeStatsRepository(card_stats=_sample_stats())

    async def fake_get_repo(_config: AppConfig) -> FakeStatsRepository:
        return fake_repo

    monkeypatch.setattr("arete.composition.factory.get_stats_repo", fake_get_repo)

    result = runner.invoke(
        app,
        [
            "anki",
            "stats",
            "--nids",
            "-",
            "--backend",
            "ankiconnect",
            "--anki-connect-url",
            "http://fake",
        ],
        input="[123, 456]",
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload[0]["card_id"] == 123
    assert fake_repo.requested_nids == [[123, 456]]
    assert fake_repo.closed is True


def test_anki_stats_table(monkeypatch):
    fake_repo = FakeStatsRepository(card_stats=_sample_stats())

    async def fake_get_repo(_config: AppConfig) -> FakeStatsRepository:
        return fake_repo

    monkeypatch.setattr("arete.composition.factory.get_stats_repo", fake_get_repo)

    result = runner.invoke(
        app,
        [
            "anki",
            "stats",
            "--nids",
            "123",
            "--no-json",
            "--backend",
            "ankiconnect",
            "--anki-connect-url",
            "http://fake",
        ],
    )
    assert result.exit_code == 0
    assert "Card Stats" in result.stdout
    assert "Default" in result.stdout
    assert "50%" in result.stdout
    assert fake_repo.closed is True


@respx.mock
def test_suspend_cards():
    route = respx.post("http://fake").mock(
        return_value=httpx.Response(200, json={"result": True, "error": None})
    )

    result = runner.invoke(
        app,
        [
            "anki",
            "suspend",
            "--cids",
            "123,456",
            "--backend",
            "ankiconnect",
            "--anki-connect-url",
            "http://fake",
        ],
    )
    assert result.exit_code == 0
    assert '{"ok": true}' in result.stdout
    payload = json.loads(route.calls[0].request.content)
    assert payload["action"] == "suspend"
    assert payload["params"] == {"cards": [123, 456]}


@respx.mock
def test_unsuspend_cards():
    route = respx.post("http://fake").mock(
        return_value=httpx.Response(200, json={"result": True, "error": None})
    )

    result = runner.invoke(
        app,
        [
            "anki",
            "unsuspend",
            "--cids",
            "123",
            "--backend",
            "ankiconnect",
            "--anki-connect-url",
            "http://fake",
        ],
    )
    assert result.exit_code == 0
    assert '{"ok": true}' in result.stdout
    payload = json.loads(route.calls[0].request.content)
    assert payload["action"] == "unsuspend"
    assert payload["params"] == {"cards": [123]}


@respx.mock
def test_model_styling():
    route = respx.post("http://fake").mock(
        return_value=httpx.Response(200, json={"result": {"css": "css"}, "error": None})
    )

    result = runner.invoke(
        app,
        [
            "anki",
            "model-css",
            "Basic",
            "--backend",
            "ankiconnect",
            "--anki-connect-url",
            "http://fake",
        ],
    )
    assert result.exit_code == 0
    assert '{"css": "css"}' in result.stdout
    payload = json.loads(route.calls[0].request.content)
    assert payload["action"] == "modelStyling"
    assert payload["params"] == {"modelName": "Basic"}


@respx.mock
def test_model_templates():
    route = respx.post("http://fake").mock(
        return_value=httpx.Response(200, json={"result": {"Front": "Q"}, "error": None})
    )

    result = runner.invoke(
        app,
        [
            "anki",
            "model-templates",
            "Basic",
            "--backend",
            "ankiconnect",
            "--anki-connect-url",
            "http://fake",
        ],
    )
    assert result.exit_code == 0
    assert '"Front": "Q"' in result.stdout
    payload = json.loads(route.calls[0].request.content)
    assert payload["action"] == "modelTemplates"
    assert payload["params"] == {"modelName": "Basic"}


@respx.mock
def test_anki_browse():
    route = respx.post("http://fake").mock(
        return_value=httpx.Response(200, json={"result": [1], "error": None})
    )

    result = runner.invoke(
        app,
        [
            "anki",
            "browse",
            "--query",
            "deck:Default",
            "--backend",
            "ankiconnect",
            "--anki-connect-url",
            "http://fake",
        ],
    )
    assert result.exit_code == 0
    assert '{"ok": true}' in result.stdout
    payload = json.loads(route.calls[0].request.content)
    assert payload["action"] == "guiBrowse"
    assert payload["params"] == {"query": "deck:Default"}


# --- Queue ---


def test_queue_root_static_default(monkeypatch, tmp_path):
    """Root 'queue' command defaults to static algorithm."""
    bridge = _FakeQueueBridge([101], ["arete_A"])
    called: list[str] = []

    async def fake_get_bridge(_cfg: AppConfig) -> _FakeQueueBridge:
        return bridge

    def fake_static(*_args, **_kwargs) -> QueueBuildResult:
        called.append("static")
        return QueueBuildResult(
            prereq_queue=["arete_P"],
            main_queue=["arete_A"],
            missing_prereqs=[],
            cycles=[],
        )

    def fake_dynamic(*_args, **_kwargs) -> QueueBuildResult:
        called.append("dynamic")
        raise AssertionError("dynamic builder must not be called for default static algo")

    monkeypatch.setattr("arete.composition.factory.get_anki_bridge", fake_get_bridge)
    monkeypatch.setattr("arete.application.queue.service.build_simple_queue", fake_static)
    monkeypatch.setattr("arete.application.queue.service.build_dynamic_queue", fake_dynamic)

    result = runner.invoke(app, ["queue", str(tmp_path), "--dry-run"])

    assert result.exit_code == 0
    assert "Algorithm: static" in result.stdout
    assert called == ["static"]
    assert bridge.closed is True


def test_queue_dynamic_algo(monkeypatch, tmp_path):
    """Queue command can use dynamic algorithm via --algo dynamic."""
    bridge = _FakeQueueBridge([101], ["arete_A"])
    called: list[str] = []

    async def fake_get_bridge(_cfg: AppConfig) -> _FakeQueueBridge:
        return bridge

    def fake_static(*_args, **_kwargs) -> QueueBuildResult:
        called.append("static")
        raise AssertionError("static builder must not be called for --algo dynamic")

    def fake_dynamic(*_args, **_kwargs) -> QueueBuildResult:
        called.append("dynamic")
        return QueueBuildResult(
            prereq_queue=["arete_P"],
            main_queue=["arete_A"],
            missing_prereqs=[],
            cycles=[],
            ordered_queue=["arete_P", "arete_A"],
        )

    monkeypatch.setattr("arete.composition.factory.get_anki_bridge", fake_get_bridge)
    monkeypatch.setattr("arete.application.queue.service.build_simple_queue", fake_static)
    monkeypatch.setattr("arete.application.queue.service.build_dynamic_queue", fake_dynamic)

    result = runner.invoke(app, ["queue", str(tmp_path), "--algo", "dynamic", "--dry-run"])

    assert result.exit_code == 0
    assert "Algorithm: dynamic" in result.stdout
    assert called == ["dynamic"]
    assert bridge.closed is True


def test_queue_rejects_an_unknown_algo(monkeypatch):
    """`--algo` takes static or dynamic only; anything else is a usage error."""

    async def unexpected_bridge(_cfg: AppConfig):
        raise AssertionError("get_anki_bridge must not be called on invalid --algo")

    monkeypatch.setattr("arete.composition.factory.get_anki_bridge", unexpected_bridge)
    result = runner.invoke(app, ["queue", "--algo", "simple", "--dry-run"])
    assert result.exit_code == 2


# --- humanize_error ---


def test_humanize_error_simple():
    assert humanize_error("Some error") == "Some error"


def test_humanize_error_block_end():
    msg = humanize_error("expected <block end>, but found '?'")
    assert "Indentation Error" in msg


def test_humanize_error_scanner():
    msg = humanize_error("scanner error")
    assert "Syntax Error" in msg


# --- Graph ---


def test_graph_check_clean(monkeypatch, tmp_path):
    """Clean graph exits 0."""
    graph = DependencyGraph()
    graph.add_node(CardNode("a", "A", "/a.md", 1))
    graph.add_node(CardNode("b", "B", "/b.md", 1))
    graph.add_requires("a", "b")
    monkeypatch.setattr(
        "arete.application.queue.graph_resolver.build_graph", lambda _root, **_kw: graph
    )

    result = runner.invoke(app, ["graph", "check", str(tmp_path)])
    assert result.exit_code == 0
    assert "Cycles: 0" in result.output
    assert "Unresolved: 0" in result.output


def test_graph_check_with_cycles(monkeypatch, tmp_path):
    """Graph with cycle exits 1 and reports cycles."""
    graph = DependencyGraph()
    graph.add_node(CardNode("a", "A", "/a.md", 1))
    graph.add_node(CardNode("b", "B", "/b.md", 1))
    graph.add_requires("a", "b")
    graph.add_requires("b", "a")
    monkeypatch.setattr(
        "arete.application.queue.graph_resolver.build_graph", lambda _root, **_kw: graph
    )

    result = runner.invoke(app, ["graph", "check", str(tmp_path)])
    assert result.exit_code == 1
    assert "Cycles:" in result.output


def test_graph_check_json_redirects_chatter_to_stderr(monkeypatch, tmp_path):
    def noisy_build(_root, **_kw):
        print("library chatter")
        return DependencyGraph()

    monkeypatch.setattr("arete.application.queue.graph_resolver.build_graph", noisy_build)
    result = runner.invoke(app, ["graph", "check", str(tmp_path), "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["ok"] is True
    assert "library chatter" in result.stderr


def test_graph_and_queue_nonexistent_path_exit_1(tmp_path):
    missing = str(tmp_path / "no-such-vault")
    for argv in (
        ["graph", "check", missing],
        ["graph", "export", missing],
        ["queue", missing, "--dry-run"],
    ):
        result = runner.invoke(app, argv)
        assert result.exit_code == 1, argv
        assert "path not found" in result.stderr, argv


# --- humanize_error ---


def test_humanize_error_extra_cases():
    assert "Syntax Error" in humanize_error("did not find expected key")
    assert "Duplicate Key" in humanize_error("found duplicate key")
