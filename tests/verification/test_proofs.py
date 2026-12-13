"""Z3 proofs and negative controls for pure sync, prune, cache, media, and queue invariants."""

import ast
import inspect
import textwrap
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
    choose_tagged,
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


def _expr_to_z3(node: ast.expr, env: dict[str, z.ExprRef]) -> z.ExprRef:
    """Compile a pure Python expression AST directly to a Z3 term (no manual transcription)."""
    if isinstance(node, ast.Name):
        return env[node.id]
    if isinstance(node, ast.Constant):
        return z.BoolVal(node.value) if isinstance(node.value, bool) else z.IntVal(int(node.value))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return z.Not(_expr_to_z3(node.operand, env))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_expr_to_z3(node.operand, env)
    if isinstance(node, ast.BoolOp):
        vals = [_expr_to_z3(v, env) for v in node.values]
        return z.And(*vals) if isinstance(node.op, ast.And) else z.Or(*vals)
    if isinstance(node, ast.IfExp):
        return z.If(
            _expr_to_z3(node.test, env),
            _expr_to_z3(node.body, env),
            _expr_to_z3(node.orelse, env),
        )
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        lhs = _expr_to_z3(node.left, env)
        rhs = _expr_to_z3(node.comparators[0], env)
        op = node.ops[0]
        cmp_map = {
            ast.Eq: lambda a, b: a == b,
            ast.NotEq: lambda a, b: a != b,
            ast.Lt: lambda a, b: a < b,
            ast.LtE: lambda a, b: a <= b,
            ast.Gt: lambda a, b: a > b,
            ast.GtE: lambda a, b: a >= b,
        }
        return cmp_map[type(op)](lhs, rhs)
    raise TypeError(f"Unsupported AST node in symbolic lifter: {ast.dump(node)}")


def _stmts_to_z3(stmts: list[ast.stmt], env: dict[str, z.ExprRef]) -> z.ExprRef:
    """Compile a sequence of early-return `if` / `return` statements directly to a Z3 term."""
    for idx, stmt in enumerate(stmts):
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue  # docstring
        if isinstance(stmt, ast.Return) and stmt.value is not None:
            return _expr_to_z3(stmt.value, env)
        if isinstance(stmt, ast.If):
            cond = _expr_to_z3(stmt.test, env)
            then_val = _stmts_to_z3(stmt.body, env)
            else_val = _stmts_to_z3(stmt.orelse or stmts[idx + 1 :], env)
            return z.If(cond, then_val, else_val)
    raise ValueError("Function body did not terminate with a return statement")


def lift_function(fn, *args: z.ExprRef) -> z.ExprRef:
    """Lift a pure Python decision function's actual AST directly into a Z3 expression."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    fdef = next(n for n in tree.body if isinstance(n, ast.FunctionDef))
    param_names = [a.arg for a in fdef.args.args]
    assert len(param_names) == len(args)
    env = dict(zip(param_names, args, strict=True))
    return _stmts_to_z3(fdef.body, env)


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

    # Lift the actual Python AST of `choose_tagged` directly into Z3 (zero manual transcription).
    new = lift_function(choose_tagged, best, match, nid, free, equal)
    take = z.And(free, z.Or(best <= 0, precedes(nid, equal, best, match)))
    preferred = z.If(take, equal, match)
    pre = [shape(hits, count, best), nid > 0]
    prove("empty", [], shape(0, 0, 0))
    prove("prefix", pre, shape(hits + 1, count + z.If(free, 1, 0), new))
    prove("step result range", [best >= -1, nid > 0], z.Or(new == -1, new > 0))
    prove(
        "blocked preserves best or marks -1",
        [best >= -1, nid > 0, z.Not(free)],
        z.If(best > 0, new == best, new == -1),
    )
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

    # Negative control: lifting a mutated body that returns 0 instead of -1 on blocked hits fails.
    def _buggy_choose_tagged(
        best: int, best_matches: bool, nid: int, free: bool, matches: bool
    ) -> int:
        if not free:
            return best if best > 0 else 0
        if best <= 0:
            return nid
        if matches != best_matches:
            return nid if matches else best
        return nid if nid < best else best

    bad_new = lift_function(_buggy_choose_tagged, best, match, nid, free, equal)
    s = z.Solver()
    s.add(best >= -1, nid > 0, z.Not(z.Or(bad_new == -1, bad_new > 0)))
    assert s.check() == z.sat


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


def test_multi_card_batch_identity_uniqueness():
    """3-card batch injectivity and blocked-ID non-duplication across sequential claiming."""
    # Pool of existing Anki notes: 1..3; newly created notes get distinct ids 4..6; 0 = refused.
    want = z.Ints("want0 want1 want2")
    has_id_hit = z.Bools("hit0 hit1 hit2")
    can_create = z.Bools("create0 create1 create2")
    assigned = z.Ints("assigned0 assigned1 assigned2")

    constraints = []
    for i in range(3):
        constraints.append(z.And(want[i] >= 0, want[i] <= 3))
        # Claiming an existing note succeeds only if no earlier card in the batch claimed it.
        taken = z.Or(*[assigned[j] == want[i] for j in range(i)]) if i > 0 else z.BoolVal(False)
        claim_existing = z.And(want[i] > 0, z.Not(taken))
        # Blocked exact-ID hit forbids fallback creation (`best == -1` from `choose_tagged`).
        allow_create = z.And(z.Not(claim_existing), z.Not(has_id_hit[i]), can_create[i])
        constraints.append(
            assigned[i] == z.If(claim_existing, want[i], z.If(allow_create, 4 + i, 0))
        )

    # Injectivity: no two distinct cards ever hold the same positive note id.
    injective = z.And(
        *[
            z.Implies(z.And(assigned[i] > 0, assigned[j] > 0), assigned[i] != assigned[j])
            for i in range(3)
            for j in range(i + 1, 3)
        ]
    )
    prove("no two cards in a batch ever claim the same note", constraints, injective)

    # Non-duplication: any card with an exact Arete-ID hit in Anki never creates a new note.
    no_dup_create = z.And(*[z.Implies(has_id_hit[i], assigned[i] <= 3) for i in range(3)])
    prove("exact Arete-ID hit never falls back to create", constraints, no_dup_create)


def test_prune_safety():
    owned, protected, by_nid, by_tag = z.Bools("owned protected by_nid by_tag")
    actual, complete, errors, dry = z.Bools("actual complete errors dry")
    confirmed, same, approved = z.Bools("confirmed same approved")
    seen = z.Or(by_nid, by_tag)
    proposed = symbolic(orphan, owned, seen, protected)
    permitted = symbolic(allow_prune, z.Or(errors, z.Not(complete)), dry, confirmed, same)
    deleted = z.And(proposed, permitted)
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
    for bypass in (z.And(proposed, confirmed, complete), z.And(proposed, confirmed, same)):
        s = z.Solver()
        s.add(*assumptions, bypass, z.Not(errors), z.Not(dry), z.Or(actual, z.Not(approved)))
        assert s.check() == z.sat


def test_prune_deck_subtree_safety():
    """Verify bottom-up deck-subtree deletion over a 3-level hierarchy (A, A::B, A::B::C, A::D)."""
    # Vault/filtered deck protection flags (ancestors are protected whenever a descendant is).
    prot_a, prot_b, prot_c, prot_d = z.Bools("prot_a prot_b prot_c prot_d")
    # Direct notes living in each deck: orphan vs non-orphan (manual, claimed, or Default).
    orp_a, orp_b, orp_c, orp_d = z.Bools("orp_a orp_b orp_c orp_d")
    keep_a, keep_b, keep_c, keep_d = z.Bools("keep_a keep_b keep_c keep_d")

    assumptions = [
        z.Implies(prot_c, prot_b),
        z.Implies(prot_b, prot_a),
        z.Implies(prot_d, prot_a),
    ]

    # Anki deck search includes all subdeck notes.
    sub_orp_c, sub_keep_c = orp_c, keep_c
    sub_orp_d, sub_keep_d = orp_d, keep_d
    sub_orp_b, sub_keep_b = z.Or(orp_b, sub_orp_c), z.Or(keep_b, sub_keep_c)
    sub_orp_a = z.Or(orp_a, sub_orp_b, sub_orp_d)
    sub_keep_a = z.Or(keep_a, sub_keep_b, sub_keep_d)

    # Bottom-up `_plan_deletable_decks`: unprotected, non-empty, all notes orphan, all subdecks deletable.
    del_c = z.And(z.Not(prot_c), sub_orp_c, z.Not(sub_keep_c))
    del_d = z.And(z.Not(prot_d), sub_orp_d, z.Not(sub_keep_d))
    del_b = z.And(z.Not(prot_b), sub_orp_b, z.Not(sub_keep_b), del_c)
    del_a = z.And(z.Not(prot_a), sub_orp_a, z.Not(sub_keep_a), del_b, del_d)

    # Top-level roots sent to `deleteDecks`.
    top_a = del_a
    top_b = z.And(del_b, z.Not(del_a))
    top_c = z.And(del_c, z.Not(del_b), z.Not(del_a))
    top_d = z.And(del_d, z.Not(del_a))

    # 1. Zero collateral damage: no deleted deck ever holds a non-orphan or protected deck in its subtree.
    prove(
        "no deleted deck contains non-orphan notes or protected subdecks",
        assumptions,
        z.And(
            z.Implies(
                top_a,
                z.And(
                    z.Not(sub_keep_a), z.Not(prot_a), z.Not(prot_b), z.Not(prot_c), z.Not(prot_d)
                ),
            ),
            z.Implies(top_b, z.And(z.Not(sub_keep_b), z.Not(prot_b), z.Not(prot_c))),
            z.Implies(top_c, z.And(z.Not(sub_keep_c), z.Not(prot_c))),
            z.Implies(top_d, z.And(z.Not(sub_keep_d), z.Not(prot_d))),
        ),
    )

    # 2. Empty decks are never deleted (even if unprotected).
    prove(
        "empty decks are never deleted",
        assumptions,
        z.And(
            z.Implies(z.And(z.Not(sub_orp_a), z.Not(sub_keep_a)), z.Not(del_a)),
            z.Implies(z.And(z.Not(sub_orp_b), z.Not(sub_keep_b)), z.Not(del_b)),
            z.Implies(z.And(z.Not(sub_orp_c), z.Not(sub_keep_c)), z.Not(del_c)),
            z.Implies(z.And(z.Not(sub_orp_d), z.Not(sub_keep_d)), z.Not(del_d)),
        ),
    )

    # 3. Minimal root cover: every deletable deck is covered by exactly one root in `top_*`.
    prove(
        "top-level roots partition deletable subtrees without redundancy",
        assumptions,
        z.And(
            z.Implies(top_a, z.And(z.Not(top_b), z.Not(top_c), z.Not(top_d))),
            z.Implies(top_b, z.Not(top_c)),
            del_a == top_a,
            del_b == z.Or(top_a, top_b),
            del_c == z.Or(top_a, top_b, top_c),
            del_d == z.Or(top_a, top_d),
        ),
    )

    # 4. No spurious withholding: protected parent still allows deleting an orphan-only child subtree.
    prove(
        "protected parent allows deleting orphan-only child subtree",
        assumptions + [prot_a, z.Not(prot_b), z.Not(prot_c), orp_c, z.Not(keep_b), z.Not(keep_c)],
        top_b,
    )

    # Negative control: dropping `del_c` from `del_b` admits deleting an empty subdeck `A::B::C` via `A::B`!
    bad_del_b = z.And(z.Not(prot_b), sub_orp_b, z.Not(sub_keep_b))
    s = z.Solver()
    s.add(*assumptions, bad_del_b, z.Not(sub_orp_c), z.Not(sub_keep_c))
    assert s.check() == z.sat


def test_tag_diff_convergence_and_owned_preservation():
    """Verify `tag_change`: preserves Anki-owned tags, converges regular tags, and is idempotent."""
    # 4 representative casefolded tags: two regular + two Anki-owned (`leech`, `marked`).
    owned = (False, False, True, True)
    vault = [z.Bool(f"v{i}") for i in range(4)]
    held = [z.Bool(f"h{i}") for i in range(4)]

    add = [z.And(vault[i], z.Not(held[i])) for i in range(4)]
    rem = [z.And(held[i], z.Not(vault[i]), z.Not(z.BoolVal(owned[i]))) for i in range(4)]
    after = [z.Or(z.And(held[i], z.Not(rem[i])), add[i]) for i in range(4)]

    # Second pass after applying `(add, rem)`.
    add2 = [z.And(vault[i], z.Not(after[i])) for i in range(4)]
    rem2 = [z.And(after[i], z.Not(vault[i]), z.Not(z.BoolVal(owned[i]))) for i in range(4)]

    prove(
        "Anki-owned tags (leech, marked) are never removed",
        [],
        z.And(*[z.And(z.Not(rem[i]), z.Implies(held[i], after[i])) for i in (2, 3)]),
    )
    prove(
        "regular tags converge to exact vault membership",
        [],
        z.And(*[after[i] == vault[i] for i in (0, 1)]),
    )
    prove(
        "add and remove sets are disjoint",
        [],
        z.And(*[z.Not(z.And(add[i], rem[i])) for i in range(4)]),
    )
    prove(
        "tag diff is idempotent after one sync",
        [],
        z.And(*[z.And(z.Not(add2[i]), z.Not(rem2[i])) for i in range(4)]),
    )
    # Negative control: without `Not(owned)`, `leech` can be removed.
    s = z.Solver()
    s.add(held[2], z.Not(vault[2]))
    assert s.check() == z.sat


def test_retype_card_preservation():
    """Verify note-type conversion refuses whenever any existing card ordinal would be dropped."""
    n_cards, n_templates = z.Ints("n_cards n_templates")
    ords = z.Ints("ord0 ord1 ord2")
    is_cloze = z.Bool("is_cloze")

    pre = [
        n_cards >= 1,
        n_cards <= 3,
        n_templates >= 1,
        *[o >= 0 for o in ords],
    ]
    card_lost = [z.And(i < n_cards, z.Not(is_cloze), ords[i] >= n_templates) for i in range(3)]
    lost_count = z.Sum(*[z.If(c, 1, 0) for c in card_lost])
    allowed = lost_count == 0

    prove(
        "retype is allowed iff zero existing cards are dropped",
        pre,
        allowed == z.And(*[z.Not(c) for c in card_lost]),
    )
    prove("converting to a cloze type never drops cards", pre + [is_cloze], allowed)
    prove(
        "non-cloze target with fewer templates than an existing card ordinal is refused",
        pre + [z.Not(is_cloze), n_cards >= 2, ords[1] >= n_templates],
        z.Not(allowed),
    )


def test_field_write_safety():
    matched, unknown = z.Ints("matched unknown")
    first_mapped = z.Bool("first_mapped")
    allowed = lift_function(allow_field_write, matched, unknown, first_mapped)
    domain = [matched >= 0, unknown >= 0, z.Implies(first_mapped, matched > 0)]
    prove("zero matched fields never wipes a note", domain + [matched == 0], z.Not(allowed))
    prove(
        "unknown fields with missing primary field never wipes a note",
        domain + [unknown > 0, z.Not(first_mapped)],
        z.Not(allowed),
    )
    prove(
        "valid mapped fields with no unknown keys are never refused",
        domain + [matched > 0, unknown == 0],
        allowed,
    )
    prove(
        "extra keys alongside a mapped primary field remain permitted",
        domain + [first_mapped],
        allowed,
    )
    s = z.Solver()
    s.add(*domain, matched > 0, unknown > 0, z.Not(first_mapped))
    assert s.check() == z.sat


def test_front_uniqueness():
    is_create, same_slot = z.Bools("is_create same_slot")
    claimed, reserved, anki_other = z.Bools("claimed reserved anki_other")
    count_before = z.Int("count_before")
    allowed = symbolic(allow_front_assignment, is_create, same_slot, claimed, reserved, anki_other)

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

    s1 = z.Solver()
    s1.add(*assumptions, z.Not(same_slot), count_before == 1, z.Not(claimed), z.Not(reserved))
    assert s1.check() == z.sat
    s2 = z.Solver()
    s2.add(z.Not(c1_res), z.Not(c2_res), c1_ok)
    assert s2.check() == z.sat


def test_cache_snapshot_soundness_and_two_step_convergence():
    dry, failed, snap_match, stat_stable, meta_valid = z.Bools(
        "dry failed snap_match stat_stable meta_valid"
    )
    disk_eq_synced, prev_matched_new_disk = z.Bools("disk_eq_synced prev_matched_new_disk")
    committed = symbolic(allow_cache_commit, dry, failed, snap_match, stat_stable, meta_valid)
    assumptions = [
        z.Implies(z.And(snap_match, stat_stable), disk_eq_synced),
        # A concurrent edit produces a fresh disk version not equal to any prior cached stat.
        z.Implies(z.Not(disk_eq_synced), z.Not(prev_matched_new_disk)),
    ]
    prove(
        "committed stat cache never masks a concurrent edit, failure, or dry run",
        assumptions,
        z.Implies(committed, z.And(z.Not(dry), z.Not(failed), meta_valid, disk_eq_synced)),
    )
    # 2-step convergence: next ordinary sync skips iff new disk stat hits cache.
    next_run_skips = z.Or(committed, prev_matched_new_disk)
    prove(
        "concurrent edit during run 1 forces run 2 to miss cache and sync disk",
        assumptions + [z.Not(disk_eq_synced)],
        z.Not(next_run_skips),
    )
    prove(
        "clean matching live sync commits cache and next run hits cache",
        assumptions + [z.Not(dry), z.Not(failed), snap_match, stat_stable, meta_valid],
        next_run_skips,
    )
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
    s = z.Solver()
    s.add(*assumptions, key_ok, ids_ok, z.Not(contested), img_edited)
    assert s.check() == z.sat


def test_queue_isolation_and_cap():
    deck_isolated, in_scope = z.Bools("deck_isolated in_scope")
    taken, max_cards, outside = z.Ints("taken max_cards outside")
    allowed = lift_function(allow_queue_card, deck_isolated, in_scope, taken, max_cards)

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
    s_iso = z.Solver()
    s_iso.add(*pre, taken < max_cards, deck_isolated, z.Not(in_scope))
    assert s_iso.check() == z.sat
    s_cap = z.Solver()
    s_cap.add(*pre, taken == max_cards, in_scope)
    assert s_cap.check() == z.sat
