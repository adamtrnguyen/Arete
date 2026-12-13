# Arete CLI Guide

Commands, options and configuration for the `arete` command-line tool. `arete <command> --help` lists every flag.

## Installation

`arete` uses [uv](https://github.com/astral-sh/uv) for isolated CLI installs and development environments:

```bash
uv tool install git+https://github.com/adamtrnguyen/Arete
arete init
```

From a local checkout (prefix commands with `uv run`):

```bash
git clone https://github.com/adamtrnguyen/Arete
cd Arete
uv sync
```

## CLI Philosophy & Contract

Arete serves both human terminal users and machine callers (the Obsidian plugin and coding agents). Every command follows one shared contract:

- **Stream separation:** `stdout` carries data only (human report in plain mode, or **one valid JSON value** in JSON mode). Logs, warnings, progress bars, and errors go to `stderr`. JSON commands run library work inside `stdout_to_stderr()` so stray output cannot corrupt `stdout`.
- **Command tiers:**
  - **User commands** (`sync`, `queue`, `report`, `vault check`, `vault fix`, `graph check`): human-readable by default, with opt-in `--json`.
  - **Plumbing commands** (`anki *`, `graph export`, `config show`): JSON by default for programmatic consumers (`anki stats` also accepts `--no-json` for a terminal table).
- **Exit-code parity:** `--json` changes output format, never semantics. Exit codes match across plain and JSON modes:
  - `0` — success / check passed
  - `1` — failure, failed check (`vault check`, `graph check`), or refused operation
  - `2` — invalid CLI usage or parameter value (e.g. invalid `--backend` or negative `--clear`)
  - `75` — sync lock held by another Arete process (`sync`, `vault format`)
  - `143` — terminated cleanly by `SIGTERM`
- **Non-interactive safety:** `--json` never prompts on `stdin` and never draws progress bars. Destructive prune never deletes without `--yes` or an interactive TTY confirmation.
- **Secret hygiene & config paths:** `arete config show` redacts `anki_connect_api_key` (`"***"`), and the API key is configured only via `ARETE_ANKI_CONNECT_API_KEY` or `config.toml` (never as a CLI flag, so secrets stay out of shell history and process lists). Default config/state paths live under `~/.config/arete` so GUI apps (Anki, Obsidian) and terminal runs always agree; global `--config PATH` overrides `config.toml` for any command.

## Commands Reference

### Root Commands

| Command | Description |
| :--- | :--- |
| `arete --version` / `-V` | Print the installed Arete version and exit. |
| `arete -v <cmd>` | Enable `DEBUG` logging (`-v` sets verbosity 2, overriding `config.toml`). |
| `arete --config PATH <cmd>` | Load TOML configuration from `PATH` instead of the default `config.toml`. |
| `arete sync` | Standard sync from Obsidian to Anki. |
| `arete sync --prune` | Sync, then list the Arete notes whose card left the vault and ask before deleting them. |
| `arete sync --prune --yes` | The same, without asking. |
| `arete sync --force` | Re-send every card, ignoring the content cache. It does not confirm a prune. |
| `arete queue` | Build `Arete::Queue` from due cards and resolved prerequisites. |
| `arete init` | Initialize a new vault configuration. |
| `arete logs` | Open the run logs directory. |
| `arete report` | Show or clear card issues reported from Anki review sessions (`--json`, `--clear N`, `--backend`, `--anki-connect-url`, `--anki-base`). Clearing a report unsuspends its card. |

### Vault Maintenance (`arete vault`)

| Command | Description |
| :--- | :--- |
| `arete vault check PATH` | Validate a single file for arete compatibility (`--json`). Exits `1` when invalid in both plain and `--json` modes. Reports an Arete id declared by two cards of the file (case-insensitive). It cannot see ids shared between files: `arete graph check` reports them, and a sync refuses them. |
| `arete vault fix PATH` | Auto-fix common format errors in a file (`--json` outputs `{"changed", "still_has_errors"}`). |
| `arete vault format [PATH]` | Normalize YAML frontmatter serialization (acquires the sync lock; exits `75` if a sync is running). |

### Anki Management (`arete anki`)

| Command | Description |
| :--- | :--- |
| `arete anki stats` | Fetch card statistics for given Note IDs. |
| `arete anki browse` | Open Anki browser with a query. |
| `arete anki decks` | Print every deck name as JSON: `{"decks": [...]}`. |
| `arete anki queue-deck --ids JSON` | Fill a filtered deck with the cards of the given Arete ids, in order. Prints `{"ok", "message"}`. `--deck-name` picks the deck (default `Arete::Queue`); `--no-reschedule` stops reviews in it from counting. |
| `arete anki suspend` | Suspend cards by CID. |
| `arete anki unsuspend` | Unsuspend cards by CID. |
| `arete anki model-css MODEL` | Get CSS styling for a model. |
| `arete anki model-templates MODEL` | Get templates for a model. |

### Other

| Command | Description |
| :--- | :--- |
| `arete config show` | View current resolved configuration. |
| `arete config open` | Open the config file in your editor. |
| `arete graph check [PATH] [--json]` | Check dependency graph health: cycles, isolated cards, unresolved references, duplicate Arete ids (case-insensitive, as the sync compares them), unparsed files. |
| `arete graph export [PATH]` | Print the resolved dependency graph as JSON. |

## Advanced Sync Options

- `--dry-run`: Preview changes without applying to Anki.
- `--confirm-plan DIGEST` with prune confirms only the reviewed target list. The plugin
  takes `prune.plan_digest` from the unconfirmed JSON preview. If the next run proposes
  different targets, it returns `aborted` and deletes nothing. Review a fresh preview.
  Keep the same Anki profile open between calls. The digest covers note IDs, Arete tags
  and deck names, and does not authenticate the caller or identify the profile.
- `--clear-cache`: Empty the content cache first, so every file is parsed again.
- `--prune`: Delete Anki notes Arete created whose card is gone from the vault, and decks
  that hold only such notes. A note without an Arete id tag (`arete_` + 26-char ULID) is
  never deleted, whatever deck it is in, and neither is a note whose Arete id a vault card
  still declares. Empty decks are listed, not deleted. Prune runs only on a whole-vault
  sync. It shows what it will delete and asks; off a terminal it deletes nothing and
  reports the list. A run with any error deletes nothing, even with `--yes`: it lists what
  it would delete and says why. The summary line states the prune's outcome.
- `--yes`, `-y`: Confirm the prune without the prompt.
- `--force`: Re-send every card, ignoring the content cache. It does not confirm a prune.
- `--backend`: Select backend (`auto`, `ankiconnect`, `direct`).
- `--anki-connect-url`: Override the AnkiConnect HTTP endpoint.
- `--anki-media-dir`: Override the Anki `collection.media` directory.
- `--anki-base`: Override the Anki base directory (direct backend).
- `--workers`: Override parallel sync worker count.
- `--json`: Print one JSON object on stdout and nothing else; logs go to stderr. It never
  asks: without `--yes` a prune returns its preview and deletes nothing. Exit codes are
  those of the plain command. A sync refused by the lock (exit 75) or stopped by SIGTERM
  (exit 143) still prints the object, with `ok` false and the line it wrote to stderr as
  `message`.

| Key | Type | Meaning |
| :--- | :--- | :--- |
| `ok` | bool | The run completed without a failure (exit code 0). |
| `generated` | int | Cards compared with Anki. |
| `changed` | int | Cards added or updated in Anki. |
| `errors` | int | Errors recorded during the run. |
| `message` | str or null | Why the run failed or stopped early, such as an outdated add-on. |
| `prune` | object or null | Null without `--prune`. Otherwise `{status, message, notes: [{nid, arete_id, deck}], decks, note_count, deck_count, empty_decks_not_deleted, decks_kept}`. `status` is `deleted` when the listed notes and decks were deleted, `unconfirmed` for a preview, and `failed` when Anki refused a delete (its `message` says which). Any other value means nothing was deleted. |

One sync runs at a time per cache database. A sync started while another holds the lock
(`cache.db.lock` beside the cache) does nothing: it prints one line on stderr, starting
`Another Arete sync is running, so this sync did nothing.`, and exits with status 75. A dry
run takes the lock too. Exit status 1 is a sync that ran and failed.

Every write of a note (ids, `vault format`, `vault fix`) replaces the file whole, so a sync
killed while writing leaves the note as it was or as written, never cut short. Sent SIGTERM,
a sync stops at its next step, between file writes, and exits with status 143.

## Queue (Dependency-Sorted Study Sessions)

Arete supports dependency-aware study queues. By tagging notes with prerequisites, you can generate filtered decks in Anki that ensure you learn concepts in dependency order.

- Queue output deck name is fixed: `Arete::Queue`.
- With `--deck`, the queue is isolated to that deck unless `--cross-deck` is passed.
- `--depth` sets how many prerequisite levels to walk (default 2). `--max-cards` caps the queue size (default 50). `--include-new` adds unreviewed cards.
- `--backend`, `--anki-connect-url`, and `--anki-base` override Anki connection settings.
- `--algo` picks the ordering: `static` (default) collects due cards plus their
  prerequisites in prerequisite order, `dynamic` orders by a ready frontier.

```bash
# Build queue for a specific deck (due cards only)
arete queue --deck "Research Methodology"

# Include new/unreviewed cards
arete queue --deck "Research Methodology" --include-new

# Pull in prerequisites from other decks
arete queue --deck "Research Methodology" --include-new --cross-deck

# Preview without creating deck
arete queue --dry-run

# Print the preview as JSON: deck, due_count, total_with_prereqs, queue
# (each queue item: position, id, title, file as a vault-relative path with "/", is_prereq)
arete queue PATH --dry-run --json

# All due cards across all decks
arete queue

# Use dynamic ready-frontier ordering
arete queue --algo dynamic
```

## Configuration (`~/.config/arete/config.toml`)

```toml
vault_root = "/path/to/vault"
anki_media_dir = "/path/to/anki/collection.media"
backend = "auto"  # 'auto' (default), 'ankiconnect', or 'direct'
prune = false
```

The vault root names the vault in every card's source field and link, and is where images
are looked up. When `vault_root` (or `ARETE_VAULT_ROOT`) is unset, or does not hold the
path given, the vault is the nearest folder at or above the path that holds `.obsidian`.
A folder in no such vault is its own vault. A file in none is refused: set `vault_root`, or
sync the vault folder.

> [!IMPORTANT]
> **WSL media sync**: `arete` copies images into the Anki media directory, so the path must be reachable from WSL, for example `/mnt/c/Users/.../collection.media`.
