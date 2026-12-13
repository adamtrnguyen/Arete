# Sync and queue verification specification

This branch verifies nine pure safety decisions in [reconciliation.py](../src/arete/domain/reconciliation.py) across sync reconciliation, prune authorization, field mapping, duplicate-front uniqueness, cache snapshot commits, media purity/freshness, and queue isolation.

Run `just verification` from the checkout. `just qa` runs Nagini as a separate check and discovers all Z3 proofs, Hypothesis state machines, and end-to-end invariant regressions in `tests/verification/`. The isolated Nagini invocation fetches its own Python, Java runtime, and solver dependencies with `uv` on first use.

## 1. Exact-tag reconciliation (`choose_tagged`)

Let \(S=(V,N,T,R,P,c,e,d,A)\) be one snapshot:

- \(V\) is the set of vault entries, each with a canonical Arete ID, an optional Anki note ID, and a first-field key.
- \(N\) is the finite set of positive note IDs in scope. \(T(n)\) is the set of valid case-folded Arete ID tags on note \(n\). A note is managed iff \(T(n)\ne\varnothing\).
- \(R(v)\) contains notes reserved by another entry or already taken in the run. \(P\) contains notes with a card in the protected `Default` subtree.
- \(c,e,d\) mean a complete whole-vault scan, any error, and dry run. \(A\) is either absent or a previously approved target set.

For an entry \(v\) still unresolved after the note-ID lookup, define \(H=\{n\in N:id(v)\in T(n)\}\), \(F=H\setminus R(v)\), and \(M\) as the set with a matching first field.

| Condition | Transition |
|---|---|
| \(H=\varnothing\) | Continue to content resolution. Creation is possible only after that also fails to match. |
| \(H\ne\varnothing,\ F=\varnothing\) | Record conflict. Forbid fallback and creation for this entry. |
| Otherwise | Adopt \(\min(F\cap M)\) if available, else \(\min(F)\). |

`choose_tagged` folds candidates into a signed integer (`0` = empty prefix, `-1` = nonempty prefix with no free note, `> 0` = selected NID). Ranking by `(unequal first field, NID)` yields the same minimum in any order. For a single canonical ID with \(h=|H|\), serialized execution with atomic tag publication preserves \(h\le 1\Rightarrow h'\le 1\) and \(h>0\Rightarrow h'=h\).

## 2. Prune authorization (`orphan`, `allow_prune`)

Let \(O=\{n:T(n)\ne\varnothing\}\). A note belongs to \(C\) if a vault entry claims its NID or any of its tags. Let \(Q=O\setminus(C\cup P)\). A preview proposes \(Q\) without deleting anything.

\[
D=\begin{cases}
Q & c\land\neg e\land\neg d\land A\ne\bot\land A=\text{targets}(S)\\
\varnothing & \text{otherwise.}
\end{cases}
\qquad N'=N\setminus D
\]

The plugin binds consent across processes via `--confirm-plan DIGEST` over sorted `(nid, arete_id, deck)` tuples and sorted top-level deck names. Unreadable directories (`os.walk(..., onerror=...)`) and malformed `cards:` YAML mark the scan incomplete (\(c=\text{false}\)), refusing prune before planning.

## 3. Field-mapping safety (`allow_field_write`)

Let \(m\ge 0\) be the number of user-supplied fields matching the target note type (case-insensitively, excluding `_obsidian_source`), \(u\ge 0\) the number of unrecognized user fields, and \(f\) whether the note type's primary (first) field mapped.

\[
\text{allow\_field\_write}(m, u, f) \iff m > 0 \land (u = 0 \lor f)
\]

- A card with zero recognized user fields (such as misspelled custom-model keys `Frnot:` / `Bcack:`) is refused before clearing omitted fields, preserving existing Anki values.
- Unknown keys accompanied by a missing primary field are refused, preventing accidental erasure of the primary field.
- Intentionally omitted optional fields (`u = 0`, `m > 0`) remain permitted so Invariant 1 clears removed fields.

## 4. Duplicate-first-field uniqueness (`allow_front_assignment`)

For any card targeting slot \(s=(\text{model}, \text{deck}, \text{first\_field\_key})\):

\[
\text{allow\_front\_assignment}(\text{create}, \text{same}, \text{claimed}, \text{reserved}, \text{anki\_other}) \iff (\neg\text{create}\land\text{same}) \lor \neg(\text{claimed}\lor\text{reserved}\lor\text{anki\_other})
\]

- An existing note that already occupies \(s\) keeps it and may update non-key fields without spurious refusal.
- Any create or update moving into a new slot \(s\) requires \(s\) to be unclaimed in this run, unreserved by a higher-priority or staying vault card, and (for creates) unoccupied in Anki.
- Within a vault, editing two existing cards to identical first fields in the same deck and note type permits at most one update and refuses the duplicate.

## 5. Cache snapshot soundness (`allow_cache_commit`)

Let \(\text{snap}\) hold iff the file's normalized on-disk text at commit time still equals the snapshot scanned (or written back by Arete) in this run, and \(\text{stable}\) hold iff `(st_mtime_ns, st_size)` did not change across the commit read.

\[
\text{allow\_cache\_commit}(d, \text{failed}, \text{snap}, \text{stable}, \text{valid}) \iff \neg d \land \neg\text{failed} \land \text{snap} \land \text{stable} \land \text{valid}
\]

Under \(\text{snap}\land\text{stable}\implies \text{disk}=\text{synced}\), a committed stat-cache entry never masks an edit made while the sync was in flight; the next ordinary sync misses the cache and converges.

## 6. Media purity and attachment freshness (`allow_media_copy`, `allow_cached_render`)

\[
\text{allow\_media\_copy}(d, \text{exists}, \text{present}) \iff \neg d \land \text{exists} \land \neg\text{present}
\]

\[
\text{allow\_cached\_render}(\text{key\_ok}, \text{ids\_ok}, \text{contested}, \text{media\_fresh}) \iff \text{key\_ok} \land \text{ids\_ok} \land \neg\text{contested} \land \text{media\_fresh}
\]

- Dry runs resolve attachment target names read-only without creating directories or copying bytes into Anki's media folder.
- Every rendered card records its resolved attachment dependencies `(src, dest, mtime_ns, size, md5)`. Any edit to a referenced image (or removal of its copy from Anki media) sets `media_fresh = False`, invalidating the cached render on the next ordinary sync.

## 7. Queue isolation and card cap (`allow_queue_card`)

For each resolved Anki card ID with `taken >= 0` already selected and cap `max_cards >= 0`:

\[
\text{allow\_queue\_card}(\text{isolated}, \text{in\_scope}, \text{taken}, \text{max\_cards}) \iff (\neg\text{isolated} \lor \text{in\_scope}) \land \text{taken} < \text{max\_cards}
\]

When `--deck` is set without `--cross-deck`, both `AnkiDirectAdapter` and `AnkiConnectAdapter` scope card lookup to `deck:<scope> tag:<arete_id>`, and `create_queue_deck` enforces `taken < max_cards` over Anki card IDs so multi-card notes never leak sibling cards from outside decks or exceed the queue cap.

## Evidence and limits

- [Reference model](../tests/verification/model.py) implements independent set/list specifications for tag reconciliation, prune plans, field validation, and queue selection.
- [Nagini harness](../verification/nagini_check.py) instruments a temporary AST copy of [reconciliation.py](../src/arete/domain/reconciliation.py) with contracts and verifies every production body against Viper/Z3.
- [Z3 proofs](../tests/verification/test_proofs.py) prove all nine decision properties and include negative controls confirming that dropping any required guard admits a concrete counterexample.
- [State machines](../tests/verification/test_machine.py) and [end-to-end invariant regressions](../tests/verification/test_invariants_e2e.py) check both real adapters (`direct` and `addon`) on disposable Anki collections across all 10 audit scenarios.
- Outside the formal proofs: deck subtree deletion semantics, Anki profile switches between cross-process runs, external writers mutating Anki directly mid-sync, YAML parser fidelity, and Anki scheduler internals. Keep boundary and crash tests alongside the formal suite.
