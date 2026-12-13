"""Vault file validation: check YAML frontmatter for arete compatibility."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from arete.application.utils.common import sanitize
from arete.domain.constants import ARETE_CARD_KEYS, PRIMARY_FIELD_NAMES

# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------


@dataclass
class ValidationResult:
    """Structured result of validating a single arete file."""

    ok: bool = True
    errors: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, Any] = field(
        default_factory=lambda: {"deck": None, "model": None, "cards_found": 0}
    )


# ---------------------------------------------------------------------------
# Error translation
# ---------------------------------------------------------------------------


def humanize_error(msg: str) -> str:
    """Translate technical PyYAML errors into user-friendly advice."""
    if "mapping values are not allowed here" in msg:
        return (
            "Indentation Error: You likely have a nested key (like 'bad_indent') "
            "at the wrong level. Check your spaces."
        )
    if "found character '\\t' that cannot start any token" in msg:
        return "Tab Character Error: YAML does not allow tabs. Please use spaces only."
    if "did not find expected key" in msg:
        return "Syntax Error: You might be missing a key name or colon."
    if "found duplicate key" in msg:
        return f"Duplicate Key Error: {msg}"
    if "scanner error" in msg:
        return f"Syntax Error: {msg}"
    if "expected <block end>, but found '?'" in msg:
        return (
            "Indentation Error: A key (like 'Back:') is likely aligned "
            "with the card's dash '-'. It must be indented further to belong to that card."
        )
    return msg


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------


def _check_arete_flags(meta: dict, result: ValidationResult) -> None:
    """Validate the arete flag, the cards list and the deck."""
    if meta.get("arete") is not True:
        if "cards" in meta or "card" in meta:
            result.ok = False
            result.errors.append(
                {"line": 1, "message": "Has cards but no 'arete: true'; Arete skips this file."}
            )
        return

    if "cards" not in meta:
        result.ok = False
        result.errors.append(
            {"line": 1, "message": "File marked 'arete: true' but missing 'cards' list."}
        )
        if "card" in meta:
            result.errors.append(
                {"line": 1, "message": "Found 'card' property. Did you mean 'cards'?"}
            )

    cards = meta.get("cards")
    has_card_decks = (
        isinstance(cards, list)
        and bool(cards)
        and all(isinstance(c, dict) and bool(c.get("deck")) for c in cards)
    )
    if not meta.get("deck") and not has_card_decks:
        result.ok = False
        result.errors.append(
            {
                "line": meta.get("__line__", 1),
                "message": "File marked 'arete: true' but missing 'deck' field.",
            }
        )


def _check_split_cards(cards: list, result: ValidationResult) -> None:
    """Detect cards accidentally split into separate Front/Back list items."""
    _FRONT_KEYS = ("Front", "Text")
    _BACK_KEYS = ("Back", "Back Extra")

    for i in range(len(cards) - 1):
        curr, nxt = cards[i], cards[i + 1]
        if not isinstance(curr, dict) or not isinstance(nxt, dict):
            continue

        has_front = any(k in curr for k in _FRONT_KEYS)
        has_back = any(k in curr for k in _BACK_KEYS)
        next_has_front = any(k in nxt for k in _FRONT_KEYS)
        next_has_back = any(k in nxt for k in _BACK_KEYS)

        if has_front and not has_back and next_has_back and not next_has_front:
            result.ok = False
            result.errors.append(
                {
                    "line": curr.get("__line__", 0),
                    "message": (
                        f"Split Card Error (Item #{i + 1}): "
                        "It looks like 'Front' and 'Back' are separated into two list items. "
                        "Ensure they are under the same dash '-'."
                    ),
                }
            )


def _check_card_consistency(
    keys: set[str], i: int, cards: list, line: int, result: ValidationResult
) -> bool:
    """Report missing Front/Text compared to card #1 or lone Back; return True if flagged."""
    if keys.intersection(PRIMARY_FIELD_NAMES):
        return False

    if i > 0 and isinstance(cards[0], dict):
        card0_keys = set(cards[0].keys())
        for field_name in ("Front", "Text"):
            if field_name in card0_keys and field_name not in keys:
                result.ok = False
                result.errors.append(
                    {
                        "line": line,
                        "message": (
                            f"Card #{i + 1} is missing '{field_name}' field "
                            "(present in first card)."
                        ),
                    }
                )
                return True

    if len(keys) == 1 and "Back" in keys:
        result.ok = False
        result.errors.append(
            {"line": line, "message": f"Card #{i + 1} has only 'Back' field. Missing 'Front'?"}
        )
        return True
    return False


def _check_model_fields(
    card: dict[str, Any],
    keys: set[str],
    i: int,
    line: int,
    model: str,
    result: ValidationResult,
) -> None:
    """Mirror `MarkdownParser._extract_card_fields` so skipped cards fail validation too."""
    mlow = model.lower()
    if mlow == "basic":
        if not sanitize(card.get("Front")) or not sanitize(card.get("Back")):
            result.ok = False
            result.errors.append(
                {
                    "line": line,
                    "message": f"Card #{i + 1}: Basic card requires non-empty 'Front' and 'Back'.",
                }
            )
    elif mlow == "cloze":
        if not sanitize(card.get("Text")):
            result.ok = False
            result.errors.append(
                {
                    "line": line,
                    "message": f"Card #{i + 1}: Cloze card requires non-empty 'Text'.",
                }
            )
    elif not (keys - ARETE_CARD_KEYS):
        result.ok = False
        result.errors.append(
            {
                "line": line,
                "message": f"Card #{i + 1}: custom model '{model}' has no content fields.",
            }
        )


def _check_single_card(
    card: Any, i: int, cards: list, result: ValidationResult, *, file_model: str = "Basic"
) -> None:
    """Validate a single card entry within the cards list."""
    if not isinstance(card, dict):
        result.ok = False
        result.errors.append(
            {
                "line": 1,
                "message": (
                    f"Card #{i + 1} is invalid. Expected a dictionary (key: value), "
                    f"but got {type(card).__name__}."
                ),
            }
        )
        return

    keys = {k for k in card.keys() if not k.startswith("__")}
    if not keys:
        result.ok = False
        result.errors.append(
            {"line": card.get("__line__", i + 1), "message": f"Card #{i + 1} is empty."}
        )
        return

    line = card.get("__line__", i + 1)
    if _check_card_consistency(keys, i, cards, line, result):
        return

    model = sanitize(card.get("model") or file_model) or file_model
    _check_model_fields(card, keys, i, line, model, result)


def _validate_cards_list(meta: dict, result: ValidationResult) -> None:
    """Validate the 'cards' field: type, structure, and individual cards."""
    if "cards" not in meta:
        return

    if not isinstance(meta["cards"], list):
        result.ok = False
        result.errors.append(
            {
                "line": 1,
                "message": (
                    f"Invalid format for 'cards'. Expected a list (starting with '-'), "
                    f"but got {type(meta['cards']).__name__}."
                ),
            }
        )
        return

    cards = meta["cards"]
    result.stats["cards_found"] = len(cards)

    if not cards:
        result.ok = False
        msg = (
            "File marked 'arete: true' but 'cards' list is empty."
            if meta.get("arete") is True
            else "'cards' list is empty."
        )
        result.errors.append({"line": 1, "message": msg})

    if len(cards) > 1:
        _check_split_cards(cards, result)

    file_model = sanitize(meta.get("model") or "Basic") or "Basic"
    for i, card in enumerate(cards):
        _check_single_card(card, i, cards, result, file_model=file_model)

    _check_duplicate_ids(cards, result)


def _check_duplicate_ids(cards: list, result: ValidationResult) -> None:
    """Report an Arete id declared by more than one card of this file.

    A sync refuses every card of such an id, so the check names them. Cards in other
    files are out of reach here; `arete graph check` reports those.
    """
    from arete.application.sync.parser import MarkdownParser
    from arete.domain.ownership import group_duplicate_ids

    # `__line__` is already the 1-based file line from `validate_frontmatter`.
    declared = (
        ((i, card.get("__line__", i + 1)), card_id)
        for i, card in enumerate(cards)
        if (card_id := MarkdownParser.declared_id(card))
    )
    for group in group_duplicate_ids(declared).values():
        lines = [line for (_, line), _ in group]
        shown = ", ".join(f"L{n}" for n in lines)
        result.ok = False
        result.errors.append(
            {
                "line": lines[1],
                "message": (
                    f"Duplicate Arete id {group[0][1]}: declared by {len(group)} cards "
                    f"({shown}). A sync refuses all of them."
                ),
            }
        )


# ---------------------------------------------------------------------------
# Top-level validation entry point
# ---------------------------------------------------------------------------


def validate_arete_file(path: Path) -> ValidationResult:
    """Validate a single file for arete compatibility.

    Reads the file, parses YAML frontmatter, and runs all validation checks.
    Returns a structured ``ValidationResult``.
    """
    from yaml import YAMLError

    from arete.application.utils.text import validate_frontmatter

    result = ValidationResult()

    if not path.exists():
        result.ok = False
        result.errors.append({"line": 0, "message": "File not found."})
        return result

    content = path.read_text(encoding="utf-8")

    try:
        meta = validate_frontmatter(content)
    except YAMLError as e_raw:
        e: Any = e_raw
        result.ok = False
        line = e.problem_mark.line + 1 if hasattr(e, "problem_mark") else 1
        col = e.problem_mark.column + 1 if hasattr(e, "problem_mark") else 1
        tech_msg = f"{e.problem}"
        if hasattr(e, "context") and e.context:
            tech_msg += f" ({e.context})"
        result.errors.append(
            {
                "line": line,
                "column": col,
                "message": humanize_error(tech_msg),
                "technical": tech_msg,
            }
        )
    except Exception as e:
        result.ok = False
        result.errors.append({"line": 1, "message": str(e)})
    else:
        _check_arete_flags(meta, result)
        _validate_cards_list(meta, result)
        result.stats["deck"] = meta.get("deck")
        result.stats["model"] = meta.get("model")

    return result


@dataclass(frozen=True)
class FixFileResult:
    """Outcome of attempting to auto-fix a single Arete markdown file."""

    changed: bool
    still_has_errors: bool


def fix_arete_file(path: Path) -> FixFileResult:
    """Apply automatic YAML frontmatter fixes to `path`, preserving line endings atomically."""
    from arete.application.utils.fs import read_text_and_newline, replace_text
    from arete.application.utils.text import apply_fixes

    content, newline = read_text_and_newline(path)
    fixed_content = apply_fixes(content)

    if fixed_content == content:
        return FixFileResult(changed=False, still_has_errors=not validate_arete_file(path).ok)

    replace_text(path, fixed_content, newline)
    return FixFileResult(changed=True, still_has_errors=not validate_arete_file(path).ok)
