# Arete Project Automation
set shell := ["sh", "-cu"]

# --- Project Constants ---
PY         := "uv run python"
PYTEST     := "uv run pytest"
RUFF       := "uv run ruff"
NPM        := "npm --prefix obsidian-plugin"
SRC        := "src"
TESTS      := "tests"
ADDON      := "arete_ankiconnect"
PLUGIN     := "obsidian-plugin"
RELEASE    := "release_artifacts"

# pytest-xdist workers for the container-free suites. 6 is the fastest inside `just qa`
# (16 checks share the machine); override with ARETE_TEST_WORKERS.
WORKERS    := env("ARETE_TEST_WORKERS", "6")

# Every suite that needs no container. `test` and `coverage` both read this, so the
# two cannot drift apart.
UNIT       := TESTS + " --ignore=" + TESTS/"integration"

# Default: List all available tasks
default:
    @just --list

# --- Setup ---

# Install dependencies for both Python (uv) and Obsidian (npm)
@install:
    uv sync
    # Required until eslint-plugin-obsidianmd's transitive plugins declare ESLint 10 peers.
    {{NPM}} install --legacy-peer-deps
    uv run prek install

# --- Development ---

# Start plugin dev watcher
@dev-plugin:
    {{NPM}} run dev

# --- Backend (Python) ---

# Run backend tests
test *args:
    {{PYTEST}} {{UNIT}} -n {{WORKERS}} {{args}}

# Focused verification (Z3 proofs, Hypothesis planner fuzzers, real-adapter state machines).
# The ordinary test recipe already discovers tests/verification.
verification *args:
    {{PYTEST}} tests/verification -n {{WORKERS}} -q {{args}}

# Run backend integration tests (auto-starts Docker, random port)
test-integration *args:
    {{PYTEST}} {{TESTS}}/integration {{args}}

# Run tests with coverage
coverage *args:
    {{PYTEST}} --cov=src/arete --cov-report=xml --cov-report=term-missing {{UNIT}} -n {{WORKERS}} {{args}}

# Integration tests with coverage
test-integration-coverage *args:
    {{PYTEST}} --cov=src/arete --cov-report=term-missing {{TESTS}}/integration {{args}}

# All tests with coverage (unit + integration + e2e)
coverage-all *args:
    {{PYTEST}} --cov=src/arete --cov-report=term-missing {{TESTS}} {{args}}


# Lint backend code with Ruff (no fixes)
lint:
    {{RUFF}} check --no-fix {{SRC}} {{TESTS}} {{ADDON}} scripts/

# The tree stays formatted (fix with `just format`)
fmt-check:
    {{RUFF}} format --check {{SRC}} {{TESTS}} {{ADDON}} scripts/

# Format backend code with Ruff
@format:
    {{RUFF}} format {{SRC}} {{TESTS}} {{ADDON}} scripts/

# Fixers, opt-in and never part of qa: ruff fixes + format, prettier on the plugin
@fix:
    {{RUFF}} check --fix {{SRC}} {{TESTS}} {{ADDON}} scripts/
    {{RUFF}} format {{SRC}} {{TESTS}} {{ADDON}} scripts/
    {{NPM}} run format

# Static type checking
types:
    uv run ty check {{SRC}} scripts/

# Check architectural layers and isolation
layers:
    uv run lint-imports

# Dead code: vulture, configured in [tool.vulture]
dead:
    uv run vulture

# Dependency hygiene: unused, missing, or transitive runtime deps (deptry)
deps:
    uv run deptry {{SRC}}

# Check that generated docs match the code
@check-docs:
    uv run python scripts/gen_architecture.py --check

# Check every manifest carries the version in pyproject.toml
@check-versions:
    uv run python scripts/sync_versions.py --check

# Write the pyproject version into every manifest (plugin, Anki add-on, package.json)
@sync-versions:
    uv run python scripts/sync_versions.py

# --- Frontend (Obsidian Plugin) ---

# Build Obsidian plugin
@build-obsidian:
    {{NPM}} run build

# Lint Obsidian plugin
lint-obsidian:
    {{NPM}} run lint

# Format check Obsidian plugin
fmt-check-obsidian:
    {{NPM}} run fmt:check

# Plugin import rules (dependency-cruiser)
lint-deps-obsidian:
    {{NPM}} run lint:deps

# Plugin dead code / unused exports / unused deps (knip)
dead-obsidian:
    {{NPM}} run lint:dead

# manifest.json minAppVersion covers every Obsidian API the plugin references
min-app-version-obsidian:
    {{NPM}} run check:min-app-version

# Type-check Obsidian plugin
types-obsidian:
    cd {{PLUGIN}} && npx tsc --noEmit

# Test Obsidian plugin
test-obsidian:
    {{NPM}} run test

# Test Obsidian plugin with coverage; enforces the threshold in jest.config.js
coverage-obsidian:
    {{NPM}} run test:coverage

# --- Release & Artifacts ---

# Build Python package (sdist + wheel)
@build-python:
    rm -rf dist/
    uv build

# Zip Anki plugin for distribution
@build-anki:
    rm -rf {{RELEASE}}
    mkdir -p {{RELEASE}}
    cd arete_ankiconnect && zip -r ../{{RELEASE}}/arete_ankiconnect.zip . -x "__pycache__/*" "*/__pycache__/*" "*.pyc" "*.pyo" "*.DS_Store" "meta.json" "*.log" "user_files/*"
    cp {{RELEASE}}/arete_ankiconnect.zip {{RELEASE}}/arete_ankiconnect.ankiaddon

# Everything a release must satisfy, without changing a single file: the qa gate
verify: qa

# Run the built wheel in a throwaway environment and call its console script.
# The Obsidian plugin shells out to `arete`, so a wheel that builds but does not
# expose that entry point is a broken release every other check would pass.
@verify-wheel:
    #!/usr/bin/env bash
    set -euo pipefail
    WHEEL=$(ls -t dist/*.whl | head -1)
    uv run --no-project --with "$WHEEL" arete --help > /dev/null
    echo "  wheel ok: $(basename "$WHEEL") exposes a working arete command"

# Full release build: verify, build all three artifacts, run the wheel
@release: verify build-python build-obsidian build-anki verify-wheel
    @echo "📦 Packaging release artifacts..."
    @cp dist/* {{RELEASE}}/
    @cp {{PLUGIN}}/main.js {{PLUGIN}}/manifest.json {{PLUGIN}}/styles.css {{RELEASE}}/
    @echo "✨ Release ready in {{RELEASE}}/"
    @ls -1 {{RELEASE}}/


# --- QA & CI ---

# The gate: every check at once, every failure named. Each PID is waited on by itself
# (a bare `wait` returns only the last job's status). `failed` is a string because macOS
# bash 3.2 errors on an empty array under `set -u`. It never rewrites files: see `fix`.
# Integration tests (Dockerized Anki) stay out: `just test-integration`.
[doc("the gate: every check at once, every failure named")]
qa:
    #!/usr/bin/env bash
    set -uo pipefail
    names=(lint fmt-check types layers dead deps test check-docs check-versions lint-obsidian fmt-check-obsidian lint-deps-obsidian dead-obsidian min-app-version-obsidian types-obsidian test-obsidian)
    logs=$(mktemp -d "${TMPDIR:-/tmp}/qa.XXXXXX")
    trap 'rm -rf "$logs"' EXIT
    echo "== qa: ${#names[@]} checks, concurrent (${names[*]}); output replayed in that order =="
    pids=()
    for name in "${names[@]}"; do
        just "$name" >"$logs/$name.out" 2>&1 &
        pids+=("$!")
    done
    failed=""
    for i in "${!pids[@]}"; do
        wait "${pids[$i]}" || failed="$failed ${names[$i]}"
    done
    for name in "${names[@]}"; do echo "== $name =="; cat "$logs/$name.out"; echo ""; done
    if [ -n "$failed" ]; then
        echo "QA FAILED:$failed"
        exit 1
    fi
    echo "QA passed: ${names[*]}."

# --- Diagnostics & Audits (on-demand; outside `qa`) ---

# Supply-chain CVE audit for runtime deps (requires network; runs in CI + release).
# Runs Python and npm audits concurrently and reports both failures if either fails.
# orjson 3.11.9 is pulled transitively by anki==26.8.1 and not imported by Arete;
# --ignore-until-fixed re-enables each advisory the moment an upstream fix ships.
security:
    #!/usr/bin/env bash
    set -uo pipefail
    logs=$(mktemp -d "${TMPDIR:-/tmp}/security.XXXXXX")
    trap 'rm -rf "$logs"' EXIT
    uv audit --locked --no-dev --preview-features audit-command \
        --ignore-until-fixed PYSEC-2026-4403 \
        --ignore-until-fixed PYSEC-2026-4405 \
        --ignore-until-fixed PYSEC-2026-4406 >"$logs/python.out" 2>&1 &
    pid_py=$!
    {{NPM}} audit --omit=dev --audit-level=high >"$logs/npm.out" 2>&1 &
    pid_npm=$!
    failed=""
    wait "$pid_py" || failed="$failed python"
    wait "$pid_npm" || failed="$failed npm"
    echo "== security: python (uv audit) =="; cat "$logs/python.out"; echo ""
    echo "== security: obsidian-plugin (npm audit) =="; cat "$logs/npm.out"; echo ""
    if [ -n "$failed" ]; then
        echo "SECURITY AUDIT FAILED:$failed"
        exit 1
    fi
    echo "Security audit passed: python npm."

# Copy-paste duplication scan across Python and TypeScript source trees
dupes:
    npx --yes jscpd --min-tokens 80 --ignore "**/tests/**,**/coverage/**,**/node_modules/**" {{SRC}} {{ADDON}} {{PLUGIN}}/src

# 7,000-note unchanged-sync wall-time benchmark (requires Dockerized Anki)
bench *args:
    ARETE_BENCH=1 {{PYTEST}} {{TESTS}}/integration/test_sync_benchmark.py -s {{args}}

# Locally, run `just test-integration` on its own: the integration conftest starts its
# own container and tears it down after. docker-up / wait-for-anki / docker-down below
# are for CI, which exports ANKI_CONNECT_URL so the conftest uses that container.

# --- System ---

# Clean up build artifacts and caches
@clean:
    @echo "🧹 Cleaning project..."
    rm -rf dist/ {{RELEASE}}/
    find {{SRC}} {{TESTS}} {{ADDON}} scripts -type d -name "__pycache__" -exec rm -rf {} +
    rm -rf .pytest_cache/ .ruff_cache/ .import_linter_cache/ .hypothesis/ .cache/ site/ coverage.xml .coverage .coverage.*
    @echo "✨ Cleaned."

# --- Infrastructure ---

# Seed Anki preferences and media directory for Docker
@setup-anki-data:
    {{PY}} scripts/setup_anki_data.py

# Start Dockerized Anki
@docker-up compose="docker/docker-compose.yml": setup-anki-data
    docker compose -f {{compose}} up -d

# Stop Dockerized Anki
@docker-down compose="docker/docker-compose.yml":
    docker compose -f {{compose}} down

# Wait for Anki to be ready
@wait-for-anki:
    {{PY}} scripts/wait_for_anki.py

# Start Dockerized Anki (optimized for Mac/OrbStack)
@mac-docker-up:
    @echo "🚀 Starting OrbStack..."
    @orb start
    @echo "⌛ Waiting for Docker daemon..."
    @while ! docker info > /dev/null 2>&1; do sleep 1; done
    @just docker-up
