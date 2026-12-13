"""Inductive proof of the tag fold and pointwise proof of prune authorization."""

from itertools import product

import z3 as z

from arete.domain.reconciliation import allow_prune, orphan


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


def symbolic(predicate, *args):
    """Lift the production Boolean function by its entire truth table."""
    rows = product((False, True), repeat=len(args))
    return z.Or(
        *[
            z.And(*[a == b for a, b in zip(args, values, strict=True)])
            for values in rows
            if predicate(*values)
        ]
    )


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
