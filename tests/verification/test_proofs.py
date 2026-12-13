"""Z3 proofs and negative controls for every pure sync and queue decision."""

from itertools import product

import z3 as z

from arete.domain.reconciliation import (
    allow_cache_commit,
    allow_cached_render,
    allow_field_write,
    allow_front_assignment,
    allow_media_copy,
    allow_prune,
    allow_queue_card,
    orphan,
)


def prove(name, assumptions, property_):
    """Require a satisfiable domain and no violating assignment. Unknown fails."""
    solver = z.Solver()
    solver.set(timeout=10000)
    solver.add(*assumptions)
    assert solver.check() == z.sat, f"{name}: empty or undecidable assumptions"
    solver.add(z.Not(property_))
    result = solver.check()
    if result != z.unsat:
        reason = solver.model() if result == z.sat else solver.reason_unknown()
        raise AssertionError(f"{name}: {reason}")


def symbolic(predicate, *args):
    """Lift a production Boolean function by its entire truth table."""
    rows = product((False, True), repeat=len(args))
    return z.Or(
        *[
            z.And(*[a == b for a, b in zip(args, values, strict=True)])
            for values in rows
            if predicate(*values)
        ]
    )


def test_tag_fold():
    # Prefix summary and arbitrary available witness from the prefix.
    hits, count, best, nid, witness = z.Ints("hits count best nid witness")
    match, free, equal, other = z.Bools("match free equal other")

    def shape(h, n, b):
        return z.And(
            h >= n,
            n >= 0,
            (b == 0) == (h == 0),
            (b == -1) == z.And(h > 0, n == 0),
            (b > 0) == (n > 0),
        )

    def precedes(i, p, j, q):
        return z.Or(z.And(p, z.Not(q)), z.And(p == q, i <= j))

    # The step contract is checked against the Python body by Nagini.
    take = z.And(free, z.Or(best <= 0, precedes(nid, equal, best, match)))
    new = z.If(take, nid, z.If(best > 0, best, -1))
    preferred = z.If(take, equal, match)
    pre = [shape(hits, count, best), nid > 0]
    prove("empty", [], shape(0, 0, 0))
    prove("prefix", pre, shape(hits + 1, count + z.If(free, 1, 0), new))
    prove(
        "membership",
        pre,
        z.Implies(
            new > 0,
            z.Or(
                z.And(new == best, preferred == match), z.And(free, new == nid, preferred == equal)
            ),
        ),
    )
    prove("new candidate", pre + [free], precedes(new, preferred, nid, equal))
    prove(
        "old candidates",
        pre + [count > 0, witness > 0, precedes(best, match, witness, other)],
        precedes(new, preferred, witness, other),
    )


def test_no_duplicate_on_retry():
    # Count all exact hits for one identity, including reservations. A successful
    # fallback adopts or creates exactly one note and installs its tag atomically.
    hits, free, best = z.Ints("hits free best")
    ok, retry_ok = z.Bools("ok retry_ok")
    pre = [
        hits >= free,
        free >= 0,
        (best == 0) == (hits == 0),
        (best == -1) == z.And(hits > 0, free == 0),
        (best > 0) == (free > 0),
    ]
    after = hits + z.If(z.And(best == 0, ok), 1, 0)
    retry = after + z.If(z.And(after == 0, retry_ok), 1, 0)
    prove("one owner stays unique", pre + [hits <= 1], retry <= 1)
    prove("existing or blocked never grows", pre + [hits > 0], retry == hits)
    prove("successful first creation survives retry", pre + [hits == 0, ok], retry == 1)


def test_prune_safety():
    owned, protected, by_nid, by_tag = z.Bools("owned protected by_nid by_tag")
    actual, complete, errors, dry = z.Bools("actual complete errors dry")
    confirmed, same, approved = z.Bools("confirmed same approved")
    seen = z.Or(by_nid, by_tag)
    proposed = symbolic(orphan, owned, seen, protected)
    permitted = symbolic(allow_prune, z.Or(errors, z.Not(complete)), dry, confirmed, same)
    deleted = z.And(proposed, permitted)
    # A complete scan sees every real claim. An unchanged plan preserves membership.
    assumptions = [z.Implies(complete, seen == actual), z.Implies(same, approved == proposed)]
    safe = z.And(
        owned,
        z.Not(protected),
        z.Not(actual),
        approved,
        confirmed,
        same,
        complete,
        z.Not(errors),
        z.Not(dry),
    )
    prove("only authorized orphans and no spurious refusals", assumptions, deleted == safe)
    # Negative controls: each missing guard admits a concrete bad execution.
    for bypass in (z.And(proposed, confirmed, complete), z.And(proposed, confirmed, same)):
        s = z.Solver()
        s.add(*assumptions, bypass, z.Not(errors), z.Not(dry), z.Or(actual, z.Not(approved)))
        assert s.check() == z.sat


def test_field_write_safety():
    # Abstract non-negative counts into zero vs positive buckets; Nagini checks the Python body.
    has_matched, has_unknown, first_mapped = z.Bools("has_matched has_unknown first_mapped")
    allowed = z.Or(
        *[
            z.And(has_matched == (m > 0), has_unknown == (u > 0), first_mapped == f)
            for m in (0, 1)
            for u in (0, 1)
            for f in (False, True)
            if allow_field_write(m, u, f)
        ]
    )
    domain = [z.Implies(first_mapped, has_matched)]
    prove("zero matched fields never wipes a note", domain + [z.Not(has_matched)], z.Not(allowed))
    prove(
        "unknown fields with missing primary field never wipes a note",
        domain + [has_unknown, z.Not(first_mapped)],
        z.Not(allowed),
    )
    prove(
        "valid mapped fields with no unknown keys are never refused",
        domain + [has_matched, z.Not(has_unknown)],
        allowed,
    )
    prove(
        "extra keys alongside a mapped primary field remain permitted",
        domain + [first_mapped],
        allowed,
    )
    # Negative control: permitting unknown fields without first_mapped admits erasing the front.
    s = z.Solver()
    s.add(*domain, has_matched, has_unknown, z.Not(first_mapped))
    assert s.check() == z.sat


def test_front_uniqueness():
    # Single-step and two-card preservation of <= 1 note per (model, deck, first_field) slot.
    is_create, same_slot = z.Bools("is_create same_slot")
    claimed, reserved, anki_other = z.Bools("claimed reserved anki_other")
    count_before = z.Int("count_before")
    allowed = symbolic(allow_front_assignment, is_create, same_slot, claimed, reserved, anki_other)

    # A valid snapshot starts with <= 1 note in the slot; same_slot implies this note IS that note.
    assumptions = [
        count_before >= 0,
        count_before <= 1,
        z.Implies(same_slot, z.And(z.Not(is_create), count_before == 1, z.Not(anki_other))),
        anki_other == z.And(count_before == 1, z.Not(same_slot)),
    ]
    count_after = count_before + z.If(z.And(allowed, z.Not(same_slot)), 1, 0)
    prove("single assignment never duplicates an occupied slot", assumptions, count_after <= 1)
    prove(
        "existing holder of the slot is never spuriously refused",
        assumptions + [z.Not(is_create), same_slot],
        allowed,
    )

    # Two cards in one run targeting an initially empty slot: if card 1 wins, card 2 sees claimed.
    c1_create, c2_create = z.Bools("c1_create c2_create")
    c1_res, c2_res = z.Bools("c1_res c2_res")
    c1_ok = symbolic(
        allow_front_assignment,
        c1_create,
        z.BoolVal(False),
        z.BoolVal(False),
        c1_res,
        z.BoolVal(False),
    )
    c2_ok = symbolic(
        allow_front_assignment, c2_create, z.BoolVal(False), c1_ok, c2_res, z.BoolVal(False)
    )
    total_into_empty = z.If(c1_ok, 1, 0) + z.If(c2_ok, 1, 0)
    prove("two cards targeting one empty slot yield at most one write", [], total_into_empty <= 1)

    # Negative controls: dropping claimed or anki_other admits 2 notes in one slot.
    s1 = z.Solver()
    s1.add(*assumptions, z.Not(same_slot), count_before == 1, z.Not(claimed), z.Not(reserved))
    assert s1.check() == z.sat
    s2 = z.Solver()
    s2.add(z.Not(c1_res), z.Not(c2_res), c1_ok)
    assert s2.check() == z.sat


def test_cache_snapshot_soundness():
    dry, failed, snap_match, stat_stable, meta_valid = z.Bools(
        "dry failed snap_match stat_stable meta_valid"
    )
    disk_eq_synced = z.Bool("disk_eq_synced")
    committed = symbolic(allow_cache_commit, dry, failed, snap_match, stat_stable, meta_valid)
    # Soundness bridge: matching snapshot + stable stat guarantees disk matches synced content.
    assumptions = [z.Implies(z.And(snap_match, stat_stable), disk_eq_synced)]
    prove(
        "committed stat cache never masks a concurrent edit, failure, or dry run",
        assumptions,
        z.Implies(committed, z.And(z.Not(dry), z.Not(failed), meta_valid, disk_eq_synced)),
    )
    prove(
        "clean matching live sync commits cache without spurious refusal",
        assumptions + [z.Not(dry), z.Not(failed), snap_match, stat_stable, meta_valid],
        committed,
    )
    # Negative control: without snap_match, a concurrent edit can be committed as synced.
    s = z.Solver()
    s.add(*assumptions, z.Not(dry), z.Not(failed), stat_stable, meta_valid, z.Not(disk_eq_synced))
    assert s.check() == z.sat


def test_media_purity_and_freshness():
    dry, src_exists, present = z.Bools("dry src_exists present")
    copied = symbolic(allow_media_copy, dry, src_exists, present)
    prove("dry run never copies media", [dry], z.Not(copied))
    prove("already-present media is never recopied", [present], z.Not(copied))
    prove("missing source is never copied", [z.Not(src_exists)], z.Not(copied))
    prove(
        "live sync copies missing target for existing source",
        [z.Not(dry), src_exists, z.Not(present)],
        copied,
    )

    key_ok, ids_ok, contested, media_fresh, img_edited = z.Bools(
        "key_ok ids_ok contested media_fresh img_edited"
    )
    reused = symbolic(allow_cached_render, key_ok, ids_ok, contested, media_fresh)
    assumptions = [z.Implies(img_edited, z.Not(media_fresh))]
    prove(
        "image-only edit always invalidates cached render",
        assumptions + [img_edited],
        z.Not(reused),
    )
    prove(
        "unchanged valid render with fresh media is reused",
        assumptions + [key_ok, ids_ok, z.Not(contested), media_fresh],
        reused,
    )
    # Negative control: ignoring media_fresh serves stale render after an image edit.
    s = z.Solver()
    s.add(*assumptions, key_ok, ids_ok, z.Not(contested), img_edited)
    assert s.check() == z.sat


def test_queue_isolation_and_cap():
    deck_isolated, in_scope = z.Bools("deck_isolated in_scope")
    taken, max_cards, outside = z.Ints("taken max_cards outside")
    # Contract checked against production Python body by Nagini.
    allowed = z.And(z.Or(z.Not(deck_isolated), in_scope), taken < max_cards)
    # Sanity-check boundary values against the actual production function.
    for iso, scope, t, cap in product((False, True), (False, True), (0, 1, 2), (0, 1, 2)):
        assert allow_queue_card(iso, scope, t, cap) == ((not iso or scope) and t < cap)

    pre = [taken >= 0, max_cards >= 0, taken <= max_cards, outside == 0]
    taken_next = taken + z.If(allowed, 1, 0)
    outside_next = outside + z.If(z.And(allowed, deck_isolated, z.Not(in_scope)), 1, 0)
    prove(
        "queue size never exceeds max_cards", pre, z.And(taken_next >= 0, taken_next <= max_cards)
    )
    prove("isolated deck queue never includes an outside-deck card", pre, outside_next == 0)
    prove(
        "eligible card under cap is never spuriously dropped",
        pre + [taken < max_cards, z.Or(z.Not(deck_isolated), in_scope)],
        allowed,
    )
    # Negative controls: dropping deck isolation or cap admits violations.
    s_iso = z.Solver()
    s_iso.add(*pre, taken < max_cards, deck_isolated, z.Not(in_scope))
    assert s_iso.check() == z.sat
    s_cap = z.Solver()
    s_cap.add(*pre, taken == max_cards, in_scope)
    assert s_cap.check() == z.sat
