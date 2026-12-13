"""Tests for the vault check CLI command."""

import json
from unittest.mock import patch

import pytest
from typer.testing import CliRunner
from yaml import YAMLError
from yaml.error import Mark

from arete.interface.cli import app

runner = CliRunner()


# --- Parametrized: write content -> run vault check -> assert exit code + output ---


@pytest.mark.parametrize(
    "content,exit_code,expected_output",
    [
        # Valid files
        (
            "---\narete: true\ndeck: Default\ncards:\n  - Front: A\n    Back: B\n---\nContent",
            0,
            "Valid arete file",
        ),
        (
            "---\narete: true\ndeck: Default\ncards: [{Front: Q, Back: A}]\n---\nContent",
            0,
            "Valid arete file",
        ),
        ("# Just Markdown", 0, "Valid arete file"),
        # YAML syntax errors
        ("---\ndeck: D\n  bad_indent: v\n---\n", 1, "Indentation Error"),
        (
            "---\ntitle: Bad Indent\ncards:\n  - Front: Good\n   Back: Bad Indent\n---\nOneline",
            1,
            "expected <block end>, but found",
        ),
        (
            "---\ntitle: Syntax in List\ncards: [Front: A, Back: B]\ncards_broken: [Front: A, Back: B\n---\nOneline",
            1,
            "expected ',' or ']'",
        ),
        ("---\nkey: : value\n---\n", 1, "Validation Failed"),
        # Missing cards
        ("---\narete: true\ndeck: Default\n---\n", 1, "missing 'cards' list"),
        ("---\ndeck: D\ncards:\n  - Front: A\n    Back: B\n---\n", 1, "no 'arete: true'"),
        # Tab handling
        ("---\ndeck: Default\ncards:\n\t- Front: A\n\t  Back: B\n---\n", 1, "Tab Character Error"),
        # Duplicate keys
        ("---\ndeck: A\ndeck: B\n---\n", 1, "Duplicate Key Error"),
        # Card validation
        ("---\ncards: not_a_list\n---\n", 1, "Expected a list"),
        ("---\ncards:\n  - not_a_dict\n---\n", 1, "Expected a dictionary"),
        ("---\ntitle: Null Card\ncards:\n- null\n---\nOneline", 1, "got NoneType"),
        ("---\ncards:\n  - {}\n---\n", 1, "is empty"),
        ("---\ncards:\n  - Back: only back\n---\n", 1, "Missing 'Front'?"),
        ("---\ncards:\n  - Front: f1\n  - Back: b2\n---\n", 1, "missing 'Front' field"),
        ("---\ncards:\n  - Text: t1\n  - Back: b2\n---\n", 1, "missing 'Text' field"),
        # Missing deck with arete flag
        ("---\narete: true\ncards: []\n---\n", 1, "missing 'deck' field"),
        # Split card error
        ("---\narete: true\ndeck: D\ncards:\n- Front: Q\n- Back: A\n---\n", 1, "Split Card Error"),
    ],
    ids=[
        "valid_basic",
        "valid_minimal",
        "no_frontmatter",
        "yaml_indent_error",
        "bad_indent_in_card_block",
        "unclosed_flow_list",
        "yaml_scanner_error",
        "missing_cards_with_deck",
        "cards_without_arete",
        "tab_in_frontmatter",
        "duplicate_keys",
        "cards_not_list",
        "card_not_dict",
        "null_card_entry",
        "card_empty",
        "card_missing_front",
        "inconsistent_front",
        "inconsistent_text",
        "missing_deck",
        "split_card",
    ],
)
def test_check_file(tmp_path, content, exit_code, expected_output):
    """Test via new 'vault check' path."""
    f = tmp_path / "test.md"
    f.write_text(content, encoding="utf-8")
    result = runner.invoke(app, ["vault", "check", str(f)])
    assert result.exit_code == exit_code
    assert expected_output in result.stdout


# --- File not found ---


def test_check_file_not_found():
    result = runner.invoke(app, ["vault", "check", "nonexistent.md"])
    assert result.exit_code == 1
    assert "File not found" in result.stderr


def test_check_file_directory_exits_1_cleanly(tmp_path):
    text_res = runner.invoke(app, ["vault", "check", str(tmp_path)])
    assert text_res.exit_code == 1
    assert text_res.exception is None or isinstance(text_res.exception, SystemExit)
    assert "Path is a directory" in text_res.stderr

    json_res = runner.invoke(app, ["vault", "check", str(tmp_path), "--json"])
    assert json_res.exit_code == 1
    data = json.loads(json_res.stdout)
    assert data["ok"] is False
    assert "Path is a directory" in data["errors"][0]["message"]


def test_check_file_not_found_json():
    result = runner.invoke(app, ["vault", "check", "nonexistent.md", "--json"])
    assert result.exit_code == 1
    assert '"ok": false' in result.stdout
    assert "File not found." in result.stdout


# --- JSON output ---


def test_check_file_json_output_failure(tmp_path):
    f = tmp_path / "bad.md"
    f.write_text("---\ndeck: D\n  bad: i\n---\n", encoding="utf-8")

    result = runner.invoke(app, ["vault", "check", str(f), "--json"])
    assert result.exit_code == 1

    data = json.loads(result.stdout)
    assert data["ok"] is False
    assert len(data["errors"]) > 0
    assert data["errors"][0]["line"] > 0


def test_check_file_json_output_success(tmp_path):
    f = tmp_path / "good.md"
    f.write_text("---\narete: true\ndeck: D\ncards: [{Front: Q, Back: A}]\n---\n", encoding="utf-8")

    result = runner.invoke(app, ["vault", "check", str(f), "--json"])
    data = json.loads(result.stdout)
    assert data["ok"] is True
    assert data["stats"]["deck"] == "D"


def test_check_file_valid_card_count(tmp_path):
    f = tmp_path / "valid.md"
    f.write_text(
        "---\narete: true\ndeck: Default\ncards:\n  - Front: A\n    Back: B\n---\nContent",
        encoding="utf-8",
    )
    result = runner.invoke(app, ["vault", "check", str(f)])
    assert result.exit_code == 0
    assert "Cards: 1" in result.stdout


# --- Edge cases with mocking ---


def test_check_file_yaml_error_context(tmp_path):
    f = tmp_path / "test.md"
    f.write_text("---\nfoo: bar\n---\n")

    err = YAMLError()
    err.problem_mark = Mark("name", 0, 0, 0, "", 0)  # type: ignore
    err.problem = "problem"  # type: ignore
    err.context = "context_info"  # type: ignore

    with patch("arete.application.utils.text.validate_frontmatter", side_effect=err):
        result = runner.invoke(app, ["vault", "check", str(f)])
        assert result.exit_code == 1
        assert "context_info" in result.stdout


def test_check_file_generic_exception(tmp_path):
    f = tmp_path / "test.md"
    f.write_text("content")

    with patch(
        "arete.application.utils.text.validate_frontmatter",
        side_effect=Exception("Generic Error"),
    ):
        result = runner.invoke(app, ["vault", "check", str(f), "--json"])
        assert result.exit_code == 1
        assert "Generic Error" in result.stdout


# --- Duplicate Arete ids within one file ---

_DUP = (
    "---\narete: true\ndeck: D\ncards:\n"
    "  - id: arete_01ARZ3NDEKTSV4RRFFQ69G5FAV\n    Front: Q1\n    Back: A1\n"
    "  - id: arete_01ARZ3NDEKTSV4RRFFQ69G5FAW\n    Front: Q2\n    Back: A2\n"
    "  - id: {dup}\n    Front: Q3\n    Back: A3\n---\n"
)


@pytest.mark.parametrize(
    "dup", ["arete_01ARZ3NDEKTSV4RRFFQ69G5FAV", "ARETE_01arz3ndektsv4rrffq69g5fav"]
)
def test_check_file_duplicate_id_text(tmp_path, dup):
    f = tmp_path / "dup.md"
    f.write_text(_DUP.format(dup=dup), encoding="utf-8")

    result = runner.invoke(app, ["vault", "check", str(f)])
    assert result.exit_code == 1
    assert "Duplicate Arete id arete_01ARZ3NDEKTSV4RRFFQ69G5FAV" in result.stdout
    assert "L5, L11" in result.stdout


def test_check_file_duplicate_id_json(tmp_path):
    f = tmp_path / "dup.md"
    f.write_text(_DUP.format(dup="arete_01ARZ3NDEKTSV4RRFFQ69G5FAV"), encoding="utf-8")

    res = runner.invoke(app, ["vault", "check", str(f), "--json"])
    assert res.exit_code == 1
    data = json.loads(res.stdout)
    assert data["ok"] is False
    (err,) = data["errors"]
    assert err["line"] == 11
    assert "arete_01ARZ3NDEKTSV4RRFFQ69G5FAV" in err["message"]
    assert "L5, L11" in err["message"]


def test_check_file_distinct_ids_pass_and_say_what_is_not_checked(tmp_path):
    f = tmp_path / "ok.md"
    f.write_text(_DUP.format(dup="arete_01ARZ3NDEKTSV4RRFFQ69G5FAX"), encoding="utf-8")

    result = runner.invoke(app, ["vault", "check", str(f)])
    assert result.exit_code == 0
    assert "Valid arete file" in result.stdout
    assert "arete graph check" in result.stdout
