# Sync and queue verification specification

Arete's sync and prune decisions follow a **functional core, imperative shell** layout inside the domain layer:

- [vault.py](../src/arete/domain/vault.py) — single frontmatter classifier (`classify_frontmatter`), card field extractor (`extract_card_fields`), and immutable `VaultSnapshot` shared by `validation.py`, `vault_service.py`, `parser.py`, and `pipeline.py`.
- [reconciliation.py](../src/arete/domain/reconciliation.py) — nine pure leaf safety predicates lifted directly into Z3 from Python truth tables and ASTs ([test_proofs.py](../tests/verification/test_proofs.py)).
- [planner.py](../src/arete/domain/planner.py) — pure, zero-I/O sync and prune planners (`plan_sync`, `plan_prune_pure`, `compute_note_change`, `tag_change`) called by the thin I/O shells in `note_sync.py` and `prune.py`.

Run `just verification` from the checkout. `just qa` runs all Z3 proofs, Hypothesis planner fuzzers, adapter state machines, and end-to-end invariant regressions in `tests/verification/` with zero JVM or external solver dependencies beyond pure-Python `z3-solver` and `hypothesis`.

## Verified properties

### 1. Identity resolution and batch injectivity (`choose_tagged`, `plan_sync`)

- For an entry unresolved after note-ID lookup, let \(H=\{n\in N:id(v)\in T(n)\}\), \(F=H\setminus R(v)\), and \(M\) be the subset with matching first field.
  - \(H=\varnothing\): continue to content resolution; creation is possible only if content also fails to match.
  - \(H\ne\varnothing,\ F=\varnothing\): record conflict (`-1`); forbid content fallback and creation.
  - Otherwise: adopt \(\min(F\cap M)\) if available, else \(\min(F)\).
- Z3 proves the prefix fold invariant, order independence, retry non-duplication (\(h\le 1\Rightarrow h'\le 1\)), and 3-card batch injectivity (no two cards in a batch ever claim the same Anki note).
- Foreign Arete-owned notes (carrying an Arete ID not declared by any vault card) are never adopted or overwritten.

### 2. Prune authorization and deck-subtree safety (`orphan`, `allow_prune`, `plan_prune_pure`)

- Note deletion requires: Arete-owned, unclaimed by NID or casefolded Arete ID, outside `Default::*`, complete whole-vault scan, zero run errors, not dry run, and explicit confirmation (or matching `--confirm-plan DIGEST`).
- Bottom-up deck-subtree deletion (`_plan_deletable_decks`) deletes a deck only when it is unprotected (not `Default`, not a vault or filtered deck, and not an ancestor of one), non-empty, holds exclusively orphan notes, and every subdeck is deletable by the same rule. Top-level roots partition deletable subtrees without redundancy.
- Z3 proves both pointwise note safety and full 3-level hierarchy subtree safety (`A`, `A::B`, `A::B::C`, `A::D`), including negative controls showing missing guards admit collateral deletion.

### 3. Field-mapping, tag convergence, and retype card preservation

- `allow_field_write(matched, unknown, first_mapped) ⇔ matched > 0 ∧ (unknown = 0 ∨ first_mapped)` prevents typoed custom-model fields from erasing existing Anki field values while preserving intentional omission clearing (Invariant 1).
- `tag_change` is proved in Z3 and fuzzed in Hypothesis to preserve `ANKI_OWNED_TAGS` (`leech`, `marked`), converge regular tags to exact vault membership (case-insensitively), keep add/remove disjoint, and reach a fixed point in one sync.
- Note-type conversion (`compute_note_change`) refuses whenever any existing card ordinal `ord >= target.n_templates` on a non-cloze target; Z3 proves zero cards are dropped.

### 4. Duplicate-first-field uniqueness (`allow_front_assignment`)

- `allow_front_assignment(is_create, same_slot, claimed, reserved, anki_other)` holds iff an existing note already occupies `(model, deck, first_field_key)`, or the slot is unclaimed in this run, unreserved by a higher-priority/staying vault card, and (for creates) unoccupied in Anki.
- Editing two existing vault cards to identical fronts in one `(model, deck)` permits at most one update and refuses the duplicate.

### 5. Cache snapshot soundness and 2-step convergence (`allow_cache_commit`)

- `VaultService` binds each scanned file to its exact LF-normalized text snapshot (`_snapshots`) and warm stat (`_warm_stats`), committing to the stat cache only when `allow_cache_commit(dry_run, file_failed, snapshot_matches, stat_stable, meta_valid)` holds.
- Z3 proves 2-step convergence: a concurrent edit during run 1 prevents cache commit and forces run 2 to miss the cache and sync the newer disk version.

### 6. Media dry-run purity and attachment freshness (`allow_media_copy`, `allow_cached_render`)

- Dry runs resolve attachment target names read-only without creating directories or copying bytes.
- Each rendered `AnkiNote` records its attachment dependencies `(src, dest, mtime_ns, size, md5)`. Any edit to a referenced image (or missing copy in Anki media) sets `media_fresh = False` and invalidates the cached render. An embed that found no file is recorded as unresolved and is never fresh, so an attachment that arrives after its note reaches Anki on the next sync.

### 7. Queue deck isolation and card cap (`allow_queue_card`)

- `allow_queue_card(deck_isolated, in_scope_deck, taken, max_cards)` enforces `(¬deck_isolated ∨ in_scope_deck) ∧ taken < max_cards`.
- Both `AnkiDirectAdapter` and `AnkiConnectAdapter` scope `get_card_ids_for_arete_ids` with `deck:` when `--deck` is set without `--cross-deck`, and `create_queue_deck` caps Anki card IDs to `max_cards`.

### 8. FSRS statistics math & Obsidian plugin domain (`metrics_calculator.py`, `obsidian-plugin/src/domain/`)

- Z3 proves the overlearning gate (`stability >= 90`, non-empty reviews, non-negative gap), 4-tier decay resolution precedence (`card.fsrs.decay` > `weights[20]` > FSRS-5 `0.5` > `0.1542`), ratio bounds (`press_fatigue ∈ [0, 1]`, `lapse_rate >= 0`), and `cardState` severity monotonicity (worsening judged metrics never improves state; modal-only metrics never alter `cardState.state`).
- Hypothesis fuzzes `_forgetting_curve`, `_predicted_interval`, and `MetricsCalculator.enrich` for exact inverse identity (`R(predicted_interval(S, r, d), S, d) == r`), anchor values (`R(0, S) = 1`, `R(S, S) = 0.9`), monotonicity, overflow/NaN resilience, and non-negative variance.
- Property-based tests using `fast-check` (with automatic shrinking and stateful `fc.commands` / `fc.asyncModelRun` models) in [domain.properties.test.ts](../obsidian-plugin/tests/domain/domain.properties.test.ts), [services.stateful.test.ts](../obsidian-plugin/tests/application/services/services.stateful.test.ts), and [services.properties.test.ts](../obsidian-plugin/tests/application/services/services.properties.test.ts) verify lossless `splitFrontmatter` reconstruction, FSRS inverse/monotonicity laws, `cardState` monotonicity, `shouldReplaceNoteFallback` strict weak ordering, `statsCache` serialize/normalize idempotence, math-safe `renderCloze`, `parseSyncReport` / `pendingPrune` contracts, `CardParserService` fast-path/full-parse equivalence, `DependencyResolver` cyclic BFS/center-exclusion/cache-race invariants, `TemplateRenderer` collision-free filter expansion and HTML-escaped `<summary>` hints, `SyncScheduler` mutual exclusion and save coalescing, `FrontmatterService` comment/EOL/body preservation, and `StatsService` deck-tree conservation laws.
- Differential stats fuzzing in [test_stats_differential.py](../tests/verification/test_stats_differential.py) verifies field-for-field parity between `DirectStatsRepository` and `ConnectStatsRepository` (via `AddonHost` on real SQLite collections) across FSRS states, revlog histories, filtered home decks, and deck configs; [test_validation_properties.py](../tests/verification/test_validation_properties.py) fuzzes `validation.py` parity with `domain/vault.py` and `fix_arete_file` idempotence/EOL preservation.
- Dead-code and unused-export checks run on both languages inside `just qa`: `vulture` on Python (`just dead`) and `knip` on TypeScript (`just dead-obsidian`).

### 9. Bundled AnkiConnect HTTP add-on (`arete_ankiconnect/web.py`, `util.py`, `__init__.py`)

- Z3 proves CORS/origin dispatch isolation, API-key authentication policy (`_apiKeyMatches`), bounded SSRF redirect + streaming byte-cap enforcement, and HTTP framing rejection of duplicate `Content-Length`, `Transfer-Encoding`, negative lengths, and oversized headers/bodies.
- Hypothesis fuzzes raw HTTP framing prefixes and smuggling headers (`WebClient.parseRequest`), CRLF header sanitization, JSON request validation (`_validate_request`), arbitrary IPv4/IPv6/mapped-IPv4 SSRF addresses (`_isPublicIp`, `validateDownloadUrl`), and `.apkg`/`.colpkg` path validation (`validatePackagePath`).

### 10. External Anki mutations and crash recovery (`test_machine.py`)

- Randomized external-actor traces mutate real SQLite Anki collections between syncs and prunes (adding manual notes into prune-targeted decks, adding `leech` tags, moving notes, editing fields, deleting claimed notes) across both `direct` and `addon`.
- Hypothesis fuzzes lost `create_notes` replies (`OutcomeUnknown`) with optional transient `find_by_arete_ids` outages, verifying zero duplicate notes on retry and idempotent convergence.

## Verification layers and limits

| Layer | File | What it checks |
|---|---|---|
| SMT proofs (Z3) | [test_proofs.py](../tests/verification/test_proofs.py), [test_fsrs_verification.py](../tests/verification/test_fsrs_verification.py), [test_addon_verification.py](../tests/verification/test_addon_verification.py) | 20 theorem suites with direct Python truth-table & AST lifting, satisfiable-assumption checks, and negative controls |
| Pure planner & domain fuzzing (Hypothesis) | [test_planner_properties.py](../tests/verification/test_planner_properties.py), [test_fsrs_verification.py](../tests/verification/test_fsrs_verification.py), [test_addon_verification.py](../tests/verification/test_addon_verification.py) | High-volume randomized tests on `plan_sync` (single & multi-batch), `plan_prune_pure`, `tag_change`, vault schema parity, FSRS math, and add-on HTTP/CORS/SSRF |
| Pure boundary fuzzing (Hypothesis) | [test_validation_properties.py](../tests/verification/test_validation_properties.py), [test_id_properties.py](../tests/application/sync/test_id_properties.py), [test_media.py](../tests/application/utils/test_media.py), [test_graph_properties.py](../tests/application/queue/test_graph_properties.py) | Frontmatter validation/auto-fix parity, line-preserving YAML ID writeback, media traversal/collision idempotence, and cyclic dependency queue builders |
| TypeScript domain & service fuzzing (`fast-check` + Jest) | [domain.properties.test.ts](../obsidian-plugin/tests/domain/domain.properties.test.ts), [services.stateful.test.ts](../obsidian-plugin/tests/application/services/services.stateful.test.ts), [services.properties.test.ts](../obsidian-plugin/tests/application/services/services.properties.test.ts) | Shrinking property suites and stateful `fc.commands` / `fc.asyncModelRun` machines over `frontmatter.ts`, `stats.ts`, `cloze.ts`, `syncReport.ts`, `CardParserService`, `DependencyResolver`, `TemplateRenderer`, `SyncScheduler`, `FrontmatterService`, and `StatsService` |
| Real-adapter conformance (Hypothesis) | [test_machine.py](../tests/verification/test_machine.py), [test_stats_differential.py](../tests/verification/test_stats_differential.py) | Stateful `SyncMachine`, `direct`-vs-`addon` sync and stats differential equivalence, external Anki mutation safety, and `OutcomeUnknown` crash-recovery fuzzing |
| End-to-end invariant regressions | [test_invariants_e2e.py](../tests/verification/test_invariants_e2e.py) | All 20 audit failure reproductions across `direct` and `addon` |

Outside the formal proofs: Anki's compiled Rust scheduler internals, OS/hardware crashes mid-SQLite commit, Windows-only `msvcrt` file locking on non-Windows hosts, and concurrent profile switches between cross-process `--confirm-plan` calls. Keep boundary, crash-window, and adapter-contract tests alongside `tests/verification/`.

## Static assurance, ratchets, and on-demand diagnostics

Beyond formal proofs and property tests, `just qa` enforces symmetric static gates on both Python and TypeScript:

- **Architecture & dead code**: `import-linter` + `scripts/gen_architecture.py --check` + `vulture` on Python; `dependency-cruiser` + `check:min-app-version` + `knip` on TypeScript.
- **Dependency hygiene**: `deptry` (`just deps`) on Python; `knip` (`just dead-obsidian`) on TypeScript.
- **Static security**: Ruff expanded Bandit `S` rules on Python (`pyproject.toml`); `@microsoft/sdl` and `no-unsanitized` via `eslint-plugin-obsidianmd` on TypeScript.
- **Complexity ceilings**: Ruff `C901 <= 10` on Python; ESLint `complexity <= 15` (`src/domain/`) and `<= 25` (`src/`) on TypeScript.
- **Coverage ratchets**: `pytest-cov` `fail_under = 92` (`just coverage`); Jest `branches/functions >= 82%`, `lines/statements >= 88%` (`just coverage-obsidian`).
- **Supply-chain CVE audit**: `just security` runs `uv audit --locked --no-dev` and `npm --prefix obsidian-plugin audit --omit=dev --audit-level=high` (wired into CI on PR/push/weekly schedule and into `release.yml`; kept out of `just qa` so local pre-push stays offline).
- **On-demand diagnostics**: `just dupes` (copy-paste scan via `npx --yes jscpd`), `just bench` (7,000-note Docker sync benchmark), mutation testing (`uv run --with mutmut mutmut` on `src/arete/domain/` + `arete_ankiconnect/web.py`; `npx @stryker-mutator/core` on `obsidian-plugin/src/domain/`), and profiling (`uvx py-spy` / `scalene` / `memray` for Python; `.agents/skills/gui-test` for the live Obsidian plugin).
