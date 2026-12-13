# Contributing to arete

One maintainer. Commit to `main` and push. No branch, no pull request.

If you are an outside contributor, fork the repo and open a pull request. The rest of
this file applies to you too.

## The one gate

```bash
just qa
```

It runs these checks at once and names every one that fails. It never rewrites a file:
the fixers are `just fix`.

| Check | Recipe |
|---|---|
| Python lint | `just lint` |
| Python format | `just fmt-check` |
| Types (ty) | `just types` |
| Import contracts | `just layers` |
| Dead code (vulture) | `just dead` |
| Dependency hygiene (deptry) | `just deps` |
| Python tests | `just test` |
| Generated docs | `just check-docs` |
| Version agreement | `just check-versions` |
| Plugin lint | `just lint-obsidian` |
| Plugin format | `just fmt-check-obsidian` |
| Plugin import rules | `just lint-deps-obsidian` |
| Plugin dead code (knip) | `just dead-obsidian` |
| Plugin min app version | `just min-app-version-obsidian` |
| Plugin types | `just types-obsidian` |
| Plugin tests | `just test-obsidian` |

**If `just qa` passes, push.**

`just qa` does not run `tests/integration`. Those need Docker. Run them when you touch
the sync path, the bridge, or anything the container exercises:

```bash
just test-integration
```

## Setup

```bash
just install
```

Or step by step:

```bash
uv sync
uv run prek install      # pre-commit fixers, `just qa` on pre-push
cd obsidian-plugin && npm install --legacy-peer-deps
```

## Individual commands

| Task | Command |
|---|---|
| Lint Python | `just lint` |
| Autofix (ruff, prettier) | `just fix` |
| Type check | `just types` |
| Python unit tests | `just test` (6 pytest-xdist workers; `ARETE_TEST_WORKERS=0 just test` for one process) |
| Python coverage | `just coverage` |
| Integration tests | `just test-integration` (one process, one container) |
| Build the plugin | `just build-obsidian` |
| Plugin tests | `just test-obsidian` (no coverage) |
| Plugin coverage | `just coverage-obsidian` (enforces the threshold) |
| Plugin lint | `just lint-obsidian` |
| Plugin dead code | `just dead-obsidian` |
| Python dependency hygiene | `just deps` |
| Supply-chain CVE audit | `just security` (network; runs in CI + release) |
| Duplication scan | `just dupes` (on-demand `jscpd`) |
| 7,000-note sync benchmark | `just bench` (on-demand, requires Docker) |

## Testing

Every fix gets a test that fails without it.

| Suite | Location | Scope |
|---|---|---|
| Python unit | `tests/`, mirroring `src/arete/` | One function or class. External systems mocked. |
| Python e2e | `tests/e2e/` | A whole sync against a collection in `tmp_path`. No container. |
| Python integration | `tests/integration/` | The bridge over AnkiConnect, against a container. |
| Plugin | `obsidian-plugin/tests/` | UI logic, settings parsing, command invocation. |

Python tests run in parallel, so a test must not share state with another: no fixed port, no
fixed path outside `tmp_path`, no environment change outside `monkeypatch`. The two guards that
check the real `~/.config/arete` and the real Anki collection run once in the controller, not
per worker. Hypothesis runs without a wall-clock deadline (`tests/conftest.py`). Plugin tests
are transpile-only via esbuild (`obsidian-plugin/scripts/jest-esbuild-transform.cjs`); `just types-obsidian` is the type check.

The plugin mocks Obsidian's API via `jest.mock('obsidian', ...)` in `obsidian-plugin/tests/test-setup.ts` (`obsidian-plugin/tests/obsidian-mock.ts` is the empty `moduleNameMapper` stub in `jest.config.js`).

> [!warning] Never point a test at a collection you study from
> `tests/conftest.py` gives every test a throwaway `HOME`, and a session guard fails
> the run if a real `collection.anki2` moves. Every connection to port 8765 is refused,
> so a test cannot reach a running Anki. Setting `ANKI_CONNECT_URL` bypasses the
> container and defeats the first of those. The guard fires after the write, not
> before.

## Architecture

- **One-way sync.** Obsidian is the source of truth. We push to Anki and never pull back.
- **The plugin wraps the CLI.** Keep logic in the CLI, where a test can reach it. The
  plugin handles the interface and the process.

See [ARCHITECTURE.md](./ARCHITECTURE.md) for the system design.
