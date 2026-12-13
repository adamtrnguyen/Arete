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


def allow_field_write(
    matched_user_fields: int, unknown_user_fields: int, first_field_mapped: bool
) -> bool:
    """Refuse writes with no mapped user fields or unknown keys plus a missing first field."""
    if matched_user_fields <= 0:
        return False
    return not (unknown_user_fields > 0 and not first_field_mapped)


def allow_front_assignment(
    is_create: bool,
    same_slot: bool,
    slot_claimed_in_run: bool,
    slot_reserved_by_other: bool,
    anki_other_holds_slot: bool,
) -> bool:
    """Permit claiming a (model, deck, first_field) slot without creating a duplicate.

    An existing note that already occupies the slot keeps it. Any create, or any update
    moving a note into a new slot, requires the slot to be free in this run, unreserved
    by a higher-priority card, and unoccupied by any other note in Anki.
    """
    if not is_create and same_slot:
        return True
    return not (slot_claimed_in_run or slot_reserved_by_other or anki_other_holds_slot)


def allow_cache_commit(
    dry_run: bool,
    file_failed: bool,
    snapshot_matches: bool,
    stat_stable: bool,
    meta_valid: bool,
) -> bool:
    """Commit a file's stat-cache entry only when the on-disk text matches what was synced."""
    return not dry_run and not file_failed and snapshot_matches and stat_stable and meta_valid


def allow_media_copy(dry_run: bool, source_exists: bool, already_present: bool) -> bool:
    """Copy a vault attachment to Anki media only on live runs when not already present."""
    return not dry_run and source_exists and not already_present


def allow_cached_render(
    render_key_matches: bool,
    ids_match: bool,
    contested_nid: bool,
    media_fresh: bool,
) -> bool:
    """Reuse a cached card render only when context, card ids, and attachments all match."""
    return render_key_matches and ids_match and not contested_nid and media_fresh


def allow_queue_card(deck_isolated: bool, in_scope_deck: bool, taken: int, max_cards: int) -> bool:
    """Include an Anki card in a study queue only within deck isolation and the card cap."""
    return (not deck_isolated or in_scope_deck) and taken < max_cards
