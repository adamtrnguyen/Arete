"""Pure decisions shared by sync and the verification harness."""


def choose_tagged(best: int, best_matches: bool, nid: int, free: bool, matches: bool) -> int:
    """Fold exact-tag hits. Zero means no hit yet, -1 means every hit was blocked.

    Among available matches, prefer equal first fields, then the smallest note id.
    """
    if not free:
        return best if best > 0 else -1
    if best <= 0:
        return nid
    if matches != best_matches:
        return nid if matches else best
    return nid if nid < best else best


def orphan(owned: bool, claimed: bool, protected: bool) -> bool:
    """A deletion candidate must be owned, unclaimed and outside protected decks."""
    return owned and not (claimed or protected)


def allow_prune(errors: bool, dry_run: bool, confirmed: bool, same_plan: bool) -> bool:
    """Final permission for a whole-vault scan that reached the prune stage."""
    return not errors and not dry_run and confirmed and same_plan
