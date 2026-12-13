"""Single source of truth for vault frontmatter classification, card schema, and snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from arete.domain.constants import ARETE_CARD_KEYS

FileStatus = Literal[
    "plain",
    "valid",
    "empty_cards",
    "invalid_yaml",
    "invalid_cards",
]


def sanitize_scalar(value: Any) -> str:
    """Normalize a YAML scalar to a right-stripped string; None becomes empty."""
    return "" if value is None else str(value).rstrip()


def classify_frontmatter(meta: dict[str, Any] | None) -> FileStatus:
    """Classify parsed YAML frontmatter for sync, validation, and prune completeness.

    `invalid_yaml` and `invalid_cards` mark an Arete file whose cards cannot be trusted,
    so sync records an error and prune refuses to delete anything.
    """
    if meta is None or "__yaml_error__" in meta:
        return "invalid_yaml"
    if not meta or meta.get("arete") is not True:
        return "plain"
    cards = meta.get("cards", [])
    if not isinstance(cards, list) or any(not isinstance(c, dict) for c in cards):
        return "invalid_cards"
    if not cards:
        return "empty_cards"
    return "valid"


def extract_card_fields(
    card: dict[str, Any], model: str
) -> tuple[dict[str, str] | None, str | None]:
    """Extract Anki fields for `card` under `model`, or `(None, reason)` when required fields miss.

    Shared by frontmatter validation (`validation.py`) and card parsing (`parser.py`) so
    `arete check` and `arete sync` never disagree on whether a card is valid.
    """
    mlow = model.lower()
    if mlow == "basic":
        fields = {
            "Front": sanitize_scalar(card.get("Front")),
            "Back": sanitize_scalar(card.get("Back")),
        }
        if not fields["Front"] or not fields["Back"]:
            return None, "Basic card requires non-empty 'Front' and 'Back'."
        return fields, None
    if mlow == "cloze":
        fields = {
            "Text": sanitize_scalar(card.get("Text")),
            "Back Extra": sanitize_scalar(card.get("Back Extra")),
        }
        if not fields["Text"]:
            return None, "Cloze card requires non-empty 'Text'."
        return fields, None
    fields = {k: sanitize_scalar(v) for k, v in card.items() if k not in ARETE_CARD_KEYS}
    if not fields:
        return None, f"custom model '{model}' has no content fields."
    return fields, None


@dataclass(frozen=True)
class ScannedFile:
    """One compatible Arete file observed during a vault scan."""

    path: Path
    meta: dict[str, Any]
    is_fresh: bool
    text: str | None = None
    mtime_ns: int = 0
    size: int = 0


@dataclass(frozen=True)
class VaultSnapshot:
    """Immutable inventory of one vault scan, including any unreadable files or folders."""

    files: tuple[ScannedFile, ...]
    unreadable: tuple[tuple[Path, str], ...]

    @property
    def is_complete(self) -> bool:
        """True iff every directory and Arete file in the vault was read cleanly."""
        return not self.unreadable
