# Reconciliation and prune specification

This experiment verifies two decisions inside a sync. Run `just verification` from the checkout. `just qa` runs Nagini as a separate check and discovers the Z3 and Hypothesis tests in the ordinary Python suite. The isolated Nagini invocation fetches its own Python, Java runtime and solver dependencies with uv on first use.

## State

Let \(S=(V,N,T,R,P,c,e,d,A)\) be one snapshot.

- \(V\) is the set of vault entries, each with a canonical Arete ID, an optional Anki note ID and a first-field key.
- \(N\) is the finite set of positive note IDs in scope. \(T(n)\) is the set of valid case-folded Arete ID tags on note \(n\). A note is managed iff \(T(n)\ne\varnothing\).
- \(R(v)\) contains notes reserved by another entry or already taken by another entry in the run. \(P\) contains notes with a card in the protected Default subtree.
- \(c,e,d\) mean a complete whole-vault scan, any error and dry run. \(A\) is either absent or a previously approved target set. Approval of an empty set differs from absent approval.

## Exact-tag transition

For an entry \(v\) still unresolved after the note-ID lookup, define
\(H=\{n\in N:id(v)\in T(n)\}\), \(F=H\setminus R(v)\), and \(M\) as the set with a matching first field.

| Condition | Transition |
|---|---|
| \(H=\varnothing\) | Continue to content resolution. Creation is possible only after that also fails to match. |
| \(H\ne\varnothing,\ F=\varnothing\) | Record conflict. Forbid fallback and creation for this entry. |
| Otherwise | Adopt \(\min(F\cap M)\) if available, else \(\min(F)\). |

The implementation folds candidates into a signed integer. Zero denotes an empty prefix, minus one a nonempty prefix with no free note, and positive values the selected NID. Ranking by (unequal first field, NID) gives the same minimum in any enumeration. The prefix invariant requires this minimum to be a member of the free set and no worse than any free witness. The empty prefix, insertion and preservation obligations are in [test_proofs.py](../tests/verification/test_proofs.py).

For a single canonical ID let \(h=|H|\). Under serialized execution, complete lookup and atomic publication of a new tag, \(h'=h+[h=0\land success]\), where success denotes adoption or creation that establishes ownership. Consequently \(h\le1\Rightarrow h'\le1\) and \(h>0\Rightarrow h'=h\). An immediate retry after successful creation cannot grow the count. This permits existing duplicate tags to persist. It does not prove the implementation supplies a complete lookup or serializes all writers.

## Prune transition

Let \(O=\{n:T(n)\ne\varnothing\}\). A note belongs to \(C\) if a vault entry claims its NID or any of its tags. Let \(Q=O\setminus(C\cup P)\). A preview proposes \(Q\) without deleting anything. A new run computes its own set.

\[
D=\begin{cases}
Q & c\land\neg e\land\neg d\land A\ne\bot\land A=targets(S)\\
\varnothing & \text{otherwise.}
\end{cases}
\qquad N'=N\setminus D
\]

Here \(D\) denotes authorized note deletions. Storage failures can prevent actual completion. The plugin binds consent to a canonical digest over sorted (NID, owner tag, deck name) tuples and sorted top-level deck names. An in-process prompt approves the current report. Legacy Boolean preapproval means approval of the current run and supplies no cross-run guarantee.

The proof works pointwise for an arbitrary note. It assumes the completeness signal is truthful, a complete scan observes the true claims, and equal plans imply equal membership. Deleting a claimed or unapproved note must be impossible. A second direction requires every authorized orphan to be eligible, so simply rejecting everything fails. Negative controls permit a counterexample when either completeness or matching approval is dropped.

## Evidence and limits

- [Reference model](../tests/verification/model.py) uses sets and minimum selection independently of the production fold.
- [Nagini harness](../verification/nagini_check.py) inserts contracts into a temporary AST copy of [the production functions](../src/arete/domain/reconciliation.py). It verifies those bodies under the contracts. The correspondence between the Z3 step and the Nagini contracts is reviewed manually.
- [State machines](../tests/verification/test_machine.py) compare both actual adapters with the model on disposable collections. Actions include creation, loss of links, retry, edits, contradictory IDs, incomplete scans, dry runs and changed approvals. A fixed trace exercises the audit cases even when random generation misses them.
- The model covers note identity and deletion eligibility. Deck subtree deletion, profile switches, intervening writers, parsing correctness, cache freshness, field loss, media, scheduling and queue correctness remain outside the proofs. The digest assumes the same profile and collision resistance. It is neither a credential nor a lock.
- Keep boundary and crash tests. Consolidate examples only after showing that removing one leaves the same faulty implementations detectable.
