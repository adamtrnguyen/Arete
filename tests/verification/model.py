"""Finite reference semantics. Uses only mathematical sets, order and note identities."""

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
