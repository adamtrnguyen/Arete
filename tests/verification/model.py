"""Finite reference semantics. Uses only mathematical sets, order and note identities."""

from collections.abc import Collection
from dataclasses import dataclass


def reconcile(tagged: set[int], reserved: set[int], equal_front: set[int]) -> int | None:
    """None permits fallback, -1 is conflict, otherwise return the chosen note."""
    if not tagged:
        return None
    eligible = tagged - reserved
    return min((eligible & equal_front) or eligible, default=-1)


@dataclass(frozen=True)
class Inventory:
    owned: frozenset[int]
    protected: frozenset[int]
    claimed: frozenset[int]

    @property
    def plan(self) -> frozenset[int]:
        return self.owned - self.protected - self.claimed

    def applied(
        self, approval: frozenset[int] | None, *, complete: bool, dry: bool, errors: bool
    ) -> frozenset[int]:
        if not complete or dry or errors or approval != self.plan:
            return frozenset()
        return self.plan


def field_write_valid(model_fields: tuple[str, ...], user_fields: Collection[str]) -> bool:
    """Independent set specification: valid iff at least one field matches and primary is not lost."""
    folded = {f.casefold() for f in model_fields}
    matched = [f for f in user_fields if f.casefold() in folded]
    unknown = [f for f in user_fields if f.casefold() not in folded]
    first_mapped = bool(
        model_fields and any(f.casefold() == model_fields[0].casefold() for f in user_fields)
    )
    return bool(matched) and (not unknown or first_mapped)


def select_queue_cards(
    cards: list[tuple[int, str]],
    *,
    scope_deck: str | None,
    cross_deck: bool,
    max_cards: int,
) -> list[int]:
    """Independent list specification for deck-isolated, capped queue card selection."""
    isolated = scope_deck is not None and not cross_deck
    eligible = [
        cid
        for cid, deck in cards
        if not isolated
        or deck == scope_deck
        or (scope_deck is not None and deck.startswith(f"{scope_deck}::"))
    ]
    return eligible[: max(0, max_cards)]
