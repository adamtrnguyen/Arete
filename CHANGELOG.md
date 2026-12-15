# Changelog

## 4.3.0

Unified `VaultSnapshot` and pure sync planner (`plan_sync`), security and Anki
data-safety hardening across Python, `arete_ankiconnect`, and the Obsidian plugin,
warm-sync and graph performance wins, Typer CLI contract unification, and a
Z3/Hypothesis/fast-check formal verification and QA suite.

### Added

- **Unified `VaultSnapshot` and pure `plan_sync` domain planner.** Consolidated
  three separate vault validation/parsing passes into a single immutable
  `VaultSnapshot` and extracted sync reconciliation, duplicate/field safety, and
  pruning decisions into a pure `domain/planner.py` core executed identically by
  both Anki backends.
- **AnkiConnect API key authentication (`anki_connect_api_key`).** Added
  `anki_connect_api_key` to `AppConfig`, forwarded it on all `AnkiConnectClient`
  requests (including `multi` sub-actions), validated it with `hmac.compare_digest`
  in `arete_ankiconnect`, and raised `AnkiConnectAuthError` on rejection so `auto`
  mode never silently falls back to direct SQLite access while Anki holds the
  collection lock.
- **Formal verification & property-testing suite (`just verification`).** Added
  Z3 AST-lifted proofs covering sync reconciliation, field/prune safety, FSRS math,
  and add-on HTTP/SSRF guards; Hypothesis stateful and differential fuzzers across
  sync backends, stats repositories, ID write-back, media, queue builder, and
  validation; and TypeScript `fast-check` stateless/stateful suites for plugin
  domain and services.
- **Expanded QA & security gates.** Added `deptry` dependency hygiene, expanded
  Ruff security rules (`S`), ESLint complexity ceiling and security rules
  (`@microsoft/sdl`, `no-unsanitized`), `knip` dead-code gating for the Obsidian
  plugin, tightened Python/TypeScript coverage ratchets, and concurrent
  `just security` (`uv audit` + `npm audit`).

### Fixed

- **Security hardening across plugin, add-on, and media sync:**
  - Escaped 3D graph `nodeLabel` tooltips in `ForceGraph3D` to prevent Electron DOM
    XSS.
  - Prevented CLI flag injection in plugin spawns (`--` separator and
    `--query=`/`--deck=` forms) and passed `windowsHide: true` on Windows.
  - Hardened `arete_ankiconnect` package import/export behind `apiKey` or explicit
    `allowPackageFileAccess`, enforced public-IP SSRF checks (including redirects)
    and 64 MiB download/read caps, and blocked `/tmp`, overly broad `vault_root`,
    and hidden dot-paths in `storeMediaFile`.
  - Closed a symlink vault-escape bypass in `FilenameIndex`, stopped repeated
    re-copies on hashed media filename collisions, and unified wikilink and Markdown
    image rewrites into a single pass supporting balanced parentheses and
    angle-bracket destinations.
- **Anki data integrity, undo history, and scheduling safety:**
  - Preserved Anki 26 undo history across `arete_ankiconnect` actions (dropped
    `skip_undo_entry=True`, batched note/card updates, wrapped `createFilteredDeck`
    and `setHomeDeck` in merged custom undo entries, and replaced raw SQL
    `remFromDyn`).
  - Prevented silent card loss when retyping sparse-ordinal notes (e.g. Cloze
    `{{c2::...}}` at `ord=1` to Basic) by reading real `card.ord` from
    `getHomeDecks` and enforcing template-count guards in `NoteSync` and
    `changeNoteType`.
  - Filed newly generated cards into the destination deck when deck moves combine
    with retypes or card-expanding field edits.
  - Switched filtered-deck ordering (`create_topo_deck` / `createFilteredDeck`) to
    strictly negative due values (preserving `odue == 0` cards) and `cid:1,2,...`
    queries to avoid SQLite's `SQLITE_MAX_EXPR_DEPTH` limit at >= 1,000 cards.
  - Enforced empty-first-field parity on `AnkiDirect`, deduplicated NIDs across
    stats repositories, rejected whitespace-only deck names and internal `__*` keys
    during validation/extraction, and fixed `CardParserService`,
    `DependencyResolver`, and `TemplateRenderer` edge cases surfaced by fuzzing.
- **Obsidian plugin reliability:**
  - Preserved ISO date scalars in YAML AST edits, hardened `CardYamlEditorView`
    drag-drop MIME/bounds checks and write serialization, aligned card indices when
    non-mapping entries precede a card, and registered `GlobalGraphView` observers
    before async data loads.

### Changed

- **Warm-sync, CLI startup, graph, and plugin performance:**
  - Skipped unchanged Stage 4 write-backs and switched `id_writeback` composition
    to `libyaml`, eliminating redundant vault reads/parses on warm no-op syncs.
  - Reused `ContentCache` rendered fields in `vault_claims`, slice-scanned Markdown
    code segments, removed `O(N)` linear scans on `DependencyGraph.canonical_id`
    misses, deferred heavy CLI startup imports, paused hidden 3D graph WebGL loops,
    and reused an empty `cardRangesField` singleton.
- **CLI contract & wiring cleanup.** Adopted shared Typer option types
  (`interface/_options.py`), exit-code parity across plain and `--json` modes,
  centralized config paths and lazy Anki probing (`composition/`), and pruned dead
  code across Python and TypeScript.

## 4.2.0

Unified YAML 1.2 Core Schema + `yaml` v2 AST parsing across Python and the Obsidian
plugin, 37% smaller plugin bundle, native `obsidian://arete` add-on navigation,
cross-deck queue controls, and Windows/Linux CI hardening.

### Added

- **Unified YAML 1.2 Core Schema & `yaml` v2 AST across Python and Obsidian.**
  - Python frontmatter loading now follows YAML 1.2 Core Schema (no YAML 1.1
    `yes`/`no`/`on`/`off` boolean coercion or silent duplicate keys), preserves
    tabs inside block scalars, and preserves falsy scalar fields (`0`, `false`).
  - The Obsidian plugin (`CardParserService`, `CardYamlHighlight`,
    `FrontmatterService`, `GraphService`, `LinkCheckerService`, and `StatsService`)
    now uses the `yaml` v2 AST for parsing, syntax highlighting, and comment- and
    style-preserving frontmatter edits, backed by a shared cross-runtime parity
    fixture tested in both Pytest and Jest.
- **Cross-deck prerequisites toggle in Dashboard Queue Builder.** `QueueBuilderTab`
  and `AreteClient` expose `--cross-deck`, and `arete anki queue-deck` unifies on
  the default `Arete::Queue` deck name.
- **Native `obsidian://arete` protocol in `arete_ankiconnect`.** The Anki "Open in
  Obsidian" shortcut now uses Arete's built-in protocol instead of requiring the
  third-party `obsidian://advanced-uri` plugin.

### Fixed

- **FSRS-6 forgetting curve in `CardStatsModal`.** Exports the resolved FSRS-6
  power-law decay from `MetricsCalculator.enrich` and computes the forgetting curve
  and optimal interval with FSRS-6 math instead of hardcoded FSRS-4.0.
- **Windows cache auto-recovery & cross-platform reliability.**
  - Fixed `ContentCache._open_conn()` leaking an open SQLite handle when `PRAGMA`
    fails on a corrupt database (which triggered `WinError 32` during rebuild on
    Windows).
  - Normalized Windows paths in `obsidian-plugin/scripts/min-app-version.cjs` and
    fixed Linux UID permissions when seeding Dockerized Anki integration data.
- **Plugin & YAML edge cases.** Fixed indentless PyYAML list handling and empty
  `cards: []` ranges, propagated settings changes to `AreteClient` and
  `TemplateRenderer` on save, and cleared the `debugLog` toggle on `onunload()`.

### Changed

- **37% smaller Obsidian plugin bundle.** Lazy-loaded the 3D force graph and trimmed
  redundant dependencies and dead code across Python, the Anki add-on, and the
  Obsidian plugin.
- Consolidated backend sync CLI/orchestrator, `PrunePort`, and `AnkiConnectClient`
  lifecycle, plus plugin `AreteProcesses.exec` and shared graph/editor scaffolding.
- Modernized the developer toolchain (`ty`, `zensical`, `prek`, Node 26, Python 3.14)
  and tightened `import-linter`, `vulture`, complexity, and Anki version-pin parity
  gates.

## 4.1.0

FSRS-6 forgetting-curve support, broad sync/add-on/plugin hardening across Python,
`arete_ankiconnect`, and the Obsidian plugin, responsive plugin views, and Obsidian
Community Plugin release readiness.

### Breaking

- **Obsidian command IDs drop the redundant `arete-` prefix** (`arete:sync`,
  `arete:open-dashboard`, `arete:open-yaml-editor`, etc. instead of `arete:arete-sync`)
  to match Obsidian's Community Plugin guidelines. Re-bind any custom Obsidian hotkeys
  for Arete commands after updating.

### Added

- **FSRS-6 forgetting curve and retention adherence.** Stats and `arete_ankiconnect`'s
  `getFSRSStats` now use Anki's 21-parameter FSRS-6 power-law decay curve (`w20`),
  per-deck desired retention, and review duration (`time_ms`), and resolve home-deck
  config safely for cards inside filtered decks.
- **Responsive Dashboard and Global Graph layouts.** CSS `@container` queries stack
  Dashboard deck metrics below `50rem` and the Global Graph detail panel below `35rem`
  so medium and narrow sidebars never crush deck titles or collapse the graph canvas.
- **Obsidian Community Plugin release structure.** Root `versions.json` stays synced
  with `obsidian-plugin/versions.json`, release tags support bare SemVer (`4.1.0`)
  alongside `v*` tags for BRAT, and CI enforces `eslint-plugin-obsidianmd`,
  `check:min-app-version`, and `tsc --noEmit`.
- **CLI additions.** Added `arete --version` / `-V`, `--anki-base` on `arete sync`,
  `--json` and backend flags on `arete report --clear`, and `no_args_is_help` on
  subgroups.

### Fixed

- **Sync, cache, and vault data safety:**
  - Fixed a full-queue deadlock when an outdated add-on aborts a sync mid-run.
  - Keyed duplicate-note claims properly, auto-recovered corrupt `cache.db` files with
    WAL + `busy_timeout`, pruned hidden directories during vault scans, and recorded
    synced state only when files did not change during sync.
  - Fixed unclosed-frontmatter backslash false positives, MathJax `&amp;` / code-fence
    conversion edge cases, tilde expansion in config paths, and `vault check` card-field
    validation parity.
- **CLI reliability:**
  - Fixed `-v`/`--verbose` being a no-op (restoring Obsidian's Debug mode).
  - Stopped default CLI boolean flags from clobbering `config.toml` / `ARETE_*` settings.
  - Removed duplicate sync log lines, routed sync logs cleanly to `stderr`, tightened
    ID validation in `arete anki`, and improved directory and unknown-vault-root handling.
- **Anki add-on (`arete_ankiconnect`):**
  - Replaced raw SQL deck updates with integer card-ID validation and `col.set_deck`,
    and migrated package import/export to Anki 26 native APIs.
  - Prevented Qt modal re-entrancy inside `WebServer.advanceClients()`, fixed
    `deleteDecks` parent+child ghost resurrection, stopped read-only actions from
    creating missing decks, and hardened `retrieveMediaFile` symlink checks without
    deprecation warnings (preserving all 116 AnkiConnect API actions).
- **Obsidian plugin:**
  - Fixed `CardYamlEditorView` debounce/sync metadata clobbering and stale cross-file
    pending-sync leaks.
  - Matched Anki's night-mode specificity in `CardPreviewFrame` so default Anki note
    types render dark in Obsidian dark mode, and capped runaway `100vh` resize loops.
  - Preserved Mustache triple braces (`{{{Field}}}`) and `{{hint:}}` newlines in
    `TemplateRenderer`, restricted `--clear-cache` to full-vault force syncs, synced
    Dashboard and Local Graph on file renames/deletes, normalized malformed `data.json`
    on load, and closed WebGL/popout/timer leaks.

### Changed

- Modularized `arete_ankiconnect` actions, extracted a shared `AnkiConnectClient`, and
  replaced Python `Protocol` definitions with explicit `abc.ABC` ports.
- Upgraded the Obsidian plugin toolchain to TypeScript 6 / ES2022 strict with standalone
  Prettier and esbuild-backed Jest, de-bloated plugin CSS to rely on Obsidian's native
  variables, and published the Anki add-on guide in the MkDocs site.

## 4.0.0

The vault is the single source of truth, and the command line is the single interface.
A sync now sets Anki to what the vault says on every run, the plugin runs the `arete`
command for everything, and the HTTP and MCP servers are gone. Several of the fixes below
could lose or duplicate notes; update the add-on and restart Anki with this release.

### Breaking

- **A sync overwrites Anki.** For every card it sets Anki's fields, tags, deck and note
  type to the vault's, on every sync. An edit made in Anki is overwritten. Anki's own
  `leech` and `marked` tags stay.
- **A card is its id.** A card is matched by its Anki note id, then its Arete id tag, then
  its first field, and created only when none matches. A card without its id is a new
  card. Two cards with the same Arete id are both refused. A card whose first field
  matches another note in the same deck and note type is refused, on both backends.
- **Tags are stored as Anki stores them.** A tag with a space becomes two tags.
- **The servers are removed:** `arete serve daemon` (the HTTP server and every route),
  `arete serve mcp` and the MCP tools. Use the CLI; its JSON commands are listed under
  Added. The plugin's "Execution mode", "Server port" and auto-reload settings are gone.
- **The add-on needs Anki 26.8.1 or later**, and a sync stops with an instruction to update
  when the installed add-on lacks an action it needs. The deprecated `webCorsOrigin`
  setting is ignored; use `webCorsOriginList`.
- **The plugin needs Obsidian 1.7.2 or later.** It sets no default hotkey, and its command
  names are in sentence case.
- **One sync runs at a time.** A second one does nothing and exits with status 75.
- **A single-file sync needs a vault:** a folder holding `.obsidian` above the file, or
  `vault_root` in the config. Otherwise it is refused.
- **`--algo simple` is removed.** Use `static`; the result is the same.
- **Paths in output are vault-relative with `/`** on every system: the queue's JSON `file`
  and `arete graph check`.
- The plugin reads a card's Anki ids from its `anki:` block only; a flat `nid:` beside
  the fields is not read.
- `scripts/install-windows.ps1` and the `just dev-backend` recipe are removed.

### Fixed

- **A sync reformatted your notes.** Writing ids back re-serialised the whole frontmatter,
  dropping comments, changing quoting and turning `|` into `|-`. It now edits only the id
  lines; every other byte, line endings included, stays.
- **With Anki open, a sync could take over a hand-made note.** Anki's search treats `_`
  and `*` as wildcards, so a search for note type `My_Type` also matched `My Type`, and
  the match was converted and overwritten. Names are escaped and results filtered.
- **Two syncs at once created every new card twice.**
- **A confirmed prune could delete a note the vault still declares,** when the card's ids
  had not been written back and the card failed in that run. A note whose Arete id the
  vault declares is never an orphan, and a run with any error deletes nothing.
- **"Sync current file" and sync on save wrote the wrong vault into Anki,** and later
  full syncs kept it. The plugin passes the vault to every command, and cached renders
  are keyed by the vault they were made for.
- **A killed sync could leave a note empty.** Every note write replaces the file whole.
- **Card stats did not load while Anki was open,** and FSRS weights were always empty:
  they were read from a key Anki does not write.
- **A failed Anki read was reported as "nothing due".** It is reported as an error.
- **The plugin's prune command never deleted** and reported success. It now shows what
  would be deleted and asks.
- **Clicking a card in the queue builder did nothing.**
- **The CLI and the plugin could render a card differently.** The markdown library is
  pinned to one version, and a render cached under another is made again.
- **Cards in a note with an accented file name were rewritten on every sync.** Fields
  are compared in NFC, the form Anki stores.
- **Windows:** `vault format` and `vault fix` turned every note's line endings into CRLF;
  `vault check` and `vault fix` crashed printing to a console; a sync left its log and
  cache open, so they could not be cleaned up; the plugin could not start `python3`.
- The plugin no longer marks a sync as done when it failed, and tells you why it failed:
  add-on out of date, Anki not reachable, Arete or Python not found.
- A card with no review data shows as neutral, not healthy, and a deck row takes its
  colour from its cards instead of a summed lapse count.

### Added

- **`arete sync --json`** prints one JSON report of the run, the prune preview included.
- **`arete anki decks`, `arete queue PATH --dry-run --json` and `arete anki queue-deck`,**
  which the plugin uses for the deck list and the queue builder.
- **`arete vault check` reports an Arete id declared twice in one file.**
- **Windows is tested in CI,** for the Python package and for the plugin.
- The plugin follows Obsidian's own look, and low retrievability is a warning.

### Changed

- The `anki` library is pinned to 26.8.1, the version the desktop app runs.
- The add-on calls Anki's current API throughout, so it prints no deprecation warnings.
- Dependency updates clear the security alerts in shipped code (`certifi`, `urllib3`).

## 3.0.1

Found by fact-checking 3.0.0. Two bugs could lose data; update before your next
prune or dry run.

### Fixed

- **A dry run hid your edits from the next sync.** The vault scan marked a file as
  synced before anything was sent, so after a dry run (or a run where one of its
  cards failed) an edited card stayed old in Anki until the file changed again. A
  file is now marked synced only after all its cards reach Anki, never on a dry run.
- **Prune deleted notes the vault still owns.** A deck no vault card names was
  deleted with its cards, even when a vault card's note had been moved there in
  Anki. Such a deck is now kept, with a warning. `Default`'s subdecks, and notes with
  a card under `Default`, are never touched either (only the top-level `Default` was).
- **Prune listed a note once per parent deck** (392 listed for 175 notes). The count
  is now of notes, and includes the notes inside orphan decks.
- **Sync skipped a note whose `arete: true` came after its first 2 KB,** a 3.0.0
  regression; `vault check` passed the same note.
- **Two files claiming one Anki note overwrote each other.** Such cards are now
  skipped with an error naming every file, and prune keeps the note.
- **The docs site's Troubleshooting page was a 404** (a filename's case).
- Last legacy readers: the card editor mapped `ID`/`Model`; the plugin's stats, link
  checker and local graph, and the MCP concept reader, accepted notes without
  `arete: true`.

### Added

- **Changing a card's `model` converts its Anki note in place,** keeping its cards
  and review history. Before, a card whose model no longer matched its note (say,
  Cloze in the vault and Basic in Anki) silently stopped updating. Fields carry over
  by name, then Front↔Text and Back↔Back Extra. A change that would delete cards (a
  3-card Cloze note to Basic keeps one) is refused with an error. Over AnkiConnect
  this needs the add-on from this release (new `changeNoteType` action). Anki treats
  a type change as a schema change: its next AnkiWeb sync asks for a one-way upload,
  so sync your other devices to AnkiWeb first.

### Corrected

Statements in the 3.0.0 notes that were wrong, now fixed below:
- An ordinary sync after upgrading does not re-send every card: files whose stat is
  unchanged are skipped. `arete sync --clear-cache` (or `--force`) re-sends all.
- Check File and Fix were broken in both plugin modes, not only CLI mode.
- Through the bundled add-on, card difficulty was always empty, not "from a
  fallback": its `cardsInfo` has no difficulty.
- Prune checks every deck the vault uses and their parent decks, and shows notes as
  a count, not a list.

## 3.0.0

### Added

- **Organized highlighting of the `cards:` block in Source mode.** Each card sits on its
  own band; question keys (`Front`, `Text`) are blue with a bold value, answer keys
  (`Back`, `Back Extra`) green, `deps` purple, and `id`/`anki`/`model` dimmed. Cloze
  deletions get a chip colored by `cN`; `$math$` is tinted. Text inside a `|-` block is
  never mistaken for a key.

### Fixed

- **The plugin's Check File, Fix, suspend and unsuspend failed** with "No such
  command": they called commands removed in 2.4.0. (Check File and Fix in both
  plugin modes, suspend and unsuspend in CLI mode; corrected in 3.0.1.)
- **`arete vault fix` moved `nid:` out of a synced card's `anki:` block.**
- **Card stats never used the add-on's FSRS answer.** The add-on did not send
  stability and arete required it, so through the bundled add-on difficulty was
  always empty (corrected in 3.0.1). Update the Anki add-on to get stability.

### Removed

Breaking. Every note in a real vault was checked first; none relied on these.

- A note must have `arete: true`. A note with `cards:` and a deck but no marker was
  still synced.
- Lowercase field names (`front`, `back`, `text`, `extra`) and `Extra` for Cloze. Use
  `Front`, `Back`, `Text`, `Back Extra`.
- Card-level `nid`, `cid` and `markdown` keys. Arete keeps ids under `anki:`.
- `~/.arete.toml`. The config file is `~/.config/arete/config.toml`.
- The `O2A_` environment prefix, from the project's old name. It is `ARETE_` now,
  e.g. `ARETE_ANKI_CONNECT_URL`.
- The plugin's "Arete Script Path" setting (the old `arete/main.py`). Use Python
  Executable and Project Root.
- Anki add-on fallbacks for Anki versions from before FSRS.

### Changed

- **Prune over AnkiConnect checks every note in the vault's decks and their
  parents,** as the direct backend always did. It used to see only notes whose type
  had an `nid` field (the old `O2A_Basic`), so Basic and Cloze orphans were never
  found. A note you made by hand in such a deck is now a prune candidate; prune
  shows the count and asks first (unless `--force`).
- **Run `arete sync --clear-cache` once after upgrading** (corrected in 3.0.1: an
  ordinary sync skips unchanged files). The content hash no longer renders the card
  in apy's editor-note format, and fields lose the unused `<!-- arete markdown -->`
  comment. Fields are updated in place; review history is kept. The add-on reads
  only the 4-part `vault|path|line|id` source link, which that re-sync writes.

## 2.5.0

### Added

- **Card preview in the Obsidian YAML editor.** The Preview pane now renders the
  actual Anki card — the model's own CSS and card template, with fields run
  through the Markdown renderer so MathJax works — with a Front/Back toggle. The
  card is drawn inside a sandboxed iframe, so the model CSS cannot leak into the
  rest of the UI, and card images and links resolve against the vault.
- **Cloze and type-in cards preview too.** `{{cloze:Text}}` shows the active
  deletion hidden on the front and revealed on the back; `{{type:Field}}` shows an
  answer box. Math inside a deletion still renders.
- **`obsidian://arete?vault=…&file=…&card=<id or position>`** opens a note at one
  card in the card editor, so an agent in a terminal can show you the card it wrote.
- **The card editor follows edits made outside Obsidian.** It reloaded before
  Obsidian re-parsed the file, so an agent's edit appeared one edit late.
- **`arete graph export`** and `POST /graph` return the resolved dependency graph.
  The plugin's graph views now draw that instead of resolving references
  themselves, so they get every resolver fix below.

### Fixed

- **Sync could lose notes and review history.** Prune deleted notes created in the
  same run, deleted the notes of cards that failed validation, and ran while files
  could not be read. A failed or dry-run sync marked cards as sent. The id
  write-back matched cards by position, not id.
- **Card rendering:** `$n$1` leaked a math placeholder; stray backticks, `>` in
  callout math and `<` in math broke cards; a `---` inside a field split the
  frontmatter.
- **Dependency graph and queue:** a cycle anywhere scrambled the study order;
  prerequisites were collected depth-first; a deck filter matched name prefixes;
  a note name shared by two files resolved to one at random; scalar and numeric
  refs were dropped; duplicate card ids overwrote each other silently.
- **Stats:** difficulty fell back to the wrong scale; review intervals mixed
  seconds and days; "Gain" divided by a learning step (x288); card tag edits and
  an empty card `deck:` were ignored; an unchanged vault re-sent every card.
- **Obsidian plugin views:** the global graph never drew (no stylesheet; its "Fit"
  button only re-rendered); hidden graph views re-rendered every 100 ms; the local
  graph showed another note's graph for unsynced cards; the due badge read day
  numbers as timestamps ("20721d ago"); dependency chips were unstyled.
- **MCP servers hid failure reasons** after the mcp 2.x migration: a tool error
  now says why it failed.

- **The plugin asked the CLI for model data under the wrong command names.** It
  sent `models-styling` / `models-templates`; the CLI registers `model-css` /
  `model-templates`. The card preview could never fetch a model.
- **Server mode never started.** The plugin spawned `arete server --port`, but
  there is no `server` command — it is `arete serve daemon`. The `--reload` flag
  was also passed before the subcommand instead of after it.
- **The card renderer passed a null `Component` to `MarkdownRenderer`.**

## 2.4.0

A correctness release. Several bugs in this list could put cards in the wrong
place, or create copies of cards you already had, without telling you.

### Fixed

- **Notes were filed into `Default` instead of the deck their note declares.**
  The bundled AnkiConnect add-on set the deck on a copy of the note type and
  then called Anki's legacy `addNote`, which on Anki 25 reads the note type's
  stored deck. It now passes the deck to `collection.add_note` directly.
- **`--dry-run` was not dry.** It called Anki, wrote the cache, and rewrote
  files to assign Arete ids. Only the id write-back and the prune stage
  honoured the flag. A dry run now changes nothing and reports what it would do.
- **Sync created copies instead of finding the card it had already written.**
  A card whose note id was missing or stale was matched only within its target
  deck, so a copy that had landed elsewhere was invisible. Sync now looks up the
  card by its Arete id tag across the whole collection, then by content, and
  moves the card it finds to the right deck. A stale note id is logged instead
  of silently becoming a new note.
- **`arete report --clear` reported an unsuspend that had failed.** It printed
  "unsuspended N cards" while the cards stayed suspended. It now reports the
  failure, names the cards, gives the command to unsuspend them, and exits 1.
- **A failed statistics lookup marked every card "mature",** which blocked
  deletes and warned on edits to brand-new cards. It now reports "unknown".
  Anki being closed still means "mature", which is the safe reading.
- **An AnkiConnect outage produced an empty study queue** and the message
  "nothing due". The error now surfaces.
- **A note that could not be parsed vanished from the dependency graph**
  with only a log line. `arete graph check` now lists the files it could not
  read and reports the graph as unhealthy.
- **A corrupt `reports.json` silently became an empty report list.**
- **`--max-cards` was ignored by the default queue algorithm,** which always
  used 50. Which prerequisites survived the cap also depended on set iteration
  order, so it varied between runs. It is now sorted and deterministic.
- **The two backends reported FSRS difficulty on different scales.** Both now
  return the 0.0 to 1.0 the domain model documents. Learning insights report
  the card's deck instead of its note type.
- **The setup wizard offered a backend named `apy`,** which the config rejects.
  It is `direct`.

### Changed

- `AnkiBridge` is now four role ports: `SyncPort`, `QueuePort`, `CardStatsPort`
  and `AnkiAdminPort`. `AnkiBridge` remains as the composite that adapters
  implement. Each use-case takes only the role it uses.
- The adapter owns its own concurrency. `AnkiBridge.is_sequential` is gone.
- `vault format` and the HTTP and MCP servers use the same cache as `sync`.
  They previously read a second database, so they could disagree.
- The cache carries a schema version and rebuilds itself on a mismatch. Your
  existing cache rebuilds once on the first run of this version, which is a
  full re-read of the vault and no re-sync.
- `--algo` offers `simple` alongside `static` and `dynamic`. It always accepted
  `simple` and never listed it. The HTTP and MCP surfaces take `algo` too.
- Every exception handler that used to swallow a failure now logs it.

### Removed

Breaking, though nothing in the Obsidian plugin used any of it.

- CLI flag `--include-related`. It parsed the flag and then exited with
  "not implemented yet".
- Config fields `run` (`sync_enabled`), `no_move_deck`, `show_config`,
  `open_logs`, `open_config`. Nothing read them. Unknown keys in `config.toml`
  are ignored, so an old file still loads.
- The `ANKI_CONNECT_HOST` environment variable. The URL has one source now:
  `--anki-connect-url`, `config.toml`, or `O2A_ANKI_CONNECT_URL`.
- Port methods with no caller: `ContentCache.set_hash` and `get_file_meta`,
  `AnkiBridge.get_model_names`, `ensure_deck` and `find_all_arete_nids`.
- 613 lines of source that nothing reached: the snapshot module, the queue
  session writer, the weak-prerequisite queue path (its criteria object was
  never constructed, so it never filtered anything), a duplicate id assigner,
  two unused math helpers, an unreachable report section, and five unread
  configuration and result fields.

### Testing

- A hermetic end-to-end suite. It drives the real config, composition root,
  pipeline and adapter against a real Anki collection built in a temp
  directory. It needs no Docker, no network and no running Anki, and takes
  under a second. The 2645 lines of integration tests that came before it have
  never run, because each waits on a container image that was never published.
- Fixtures drawn from what a real vault contains: three note types, nested
  decks, a card-level deck override, math, an image embed, a callout, a code
  fence, a dependency pair and an accented filename.
- `ARETE_TEST_VAULT` points the invariant check at a real vault. It parses
  only, and asserts that everything parses, that no card falls back to
  `Default`, and that an Arete id identifies one card.
- Tests can no longer touch `~/.config/arete`. A guard fails the run if they do.
  A test run had previously wiped a real cache.

### Internal

- `factory` and `orchestrator` moved to `arete/composition/`. The import
  contracts could not see the adapter packages before, because four of them had
  no `__init__.py`, so the rule against the application layer reaching
  infrastructure had never been enforced. Four contracts now hold.
- The lint gate passes. It could not before: the configuration selected two
  mutually exclusive pairs of docstring rules. Complexity debt is pinned file by
  file, so a new complex function still fails.
