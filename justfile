# Arete Project Automation
set shell := ["sh", "-cu"]

# --- Project Constants ---
# Skip concurrent `uv` lock/editable-wheel rebuilds across `just qa` and parallel workers
# once `.venv` is present; fresh checkouts still fall back to `uv run`.
uv_run     := if path_exists(".venv/bin/python") == "true" { "uv run --no-sync" } else if path_exists(".venv/Scripts/python.exe") == "true" { "uv run --no-sync" } else { "uv run" }
PY         := uv_run + " python"
PYTEST     := uv_run + " pytest"
RUFF       := uv_run + " ruff"
NPM        := "npm --prefix obsidian-plugin"
SRC        := "src"
TESTS      := "tests"
ADDON      := "arete_ankiconnect"
PLUGIN     := "obsidian-plugin"
RELEASE    := "release_artifacts"

# pytest-xdist workers for the container-free suites (bounded for concurrent `just qa`);
# override with ARETE_TEST_WORKERS.
WORKERS    := env("ARETE_TEST_WORKERS", "2")

# Every suite that needs no container. `test` and `coverage` both read this, so the
# two cannot drift apart.
UNIT       := TESTS + " --ignore=" + TESTS/"integration"

# Default: List all available tasks
default:
    @just --list

# --- Setup ---

# Install dependencies for both Python (uv) and Obsidian (npm)
[group('setup')]
@install:
    uv sync
    # Required until eslint-plugin-obsidianmd's transitive plugins declare ESLint 10 peers.
    {{NPM}} install --legacy-peer-deps
    {{uv_run}} prek install

# --- Development ---

# Start plugin dev watcher
[group('development')]
@dev-plugin:
    {{NPM}} run dev

# --- Backend (Python) ---

# Run offline backend tests (socket-blocked via pyproject.toml addopts)
[group('test')]
[doc("Offline Python unit, e2e, and verification suite (socket-blocked)")]
test *args:
    @echo "== pytest =="
    {{PYTEST}} -q {{UNIT}} -n {{WORKERS}} {{args}}

# Focused verification (Z3 proofs, Hypothesis planner fuzzers, real-adapter state machines).
# The ordinary test recipe already discovers tests/verification.
[group('test')]
[doc("Z3 proofs, Hypothesis fuzzers, and stateful adapter verification suite")]
verification *args:
    @echo "== verification =="
    {{PYTEST}} -q tests/verification -n {{WORKERS}} {{args}}

# Swarm-safe fast inner-loop check: ruff + ty + targeted pytest (-n 0) with --no-sync
[group('test')]
[doc("Fast inner-loop check: ruff + ty + targeted pytest (-n 0)")]
check-fast *tests:
    @echo "== check-fast =="
    {{RUFF}} check --no-fix {{SRC}} {{TESTS}} {{ADDON}} scripts/
    {{uv_run}} ty check {{SRC}} scripts/
    @if [ -n "{{tests}}" ]; then \
        {{PYTEST}} -q -n 0 {{tests}}; \
    else \
        {{PYTEST}} -q {{UNIT}} -n {{WORKERS}}; \
    fi

# Run backend integration tests (auto-starts Docker, random port)
[group('test')]
[doc("Integration tests against Dockerized Anki (network enabled)")]
test-integration *args:
    {{PYTEST}} --force-enable-socket {{TESTS}}/integration {{args}}

# Run offline tests with coverage
[group('quality assurance')]
[doc("Offline Python coverage report (enforces pyproject.toml fail_under)")]
coverage *args:
    @echo "== pytest --cov =="
    {{PYTEST}} -q --cov=src/arete --cov-report=xml --cov-report=term-missing {{UNIT}} -n {{WORKERS}} {{args}}

# Integration tests with coverage
[group('test')]
test-integration-coverage *args:
    {{PYTEST}} --force-enable-socket --cov=src/arete --cov-report=term-missing {{TESTS}}/integration {{args}}

# All tests with coverage (unit + integration + e2e)
[group('test')]
coverage-all *args:
    {{PYTEST}} --force-enable-socket --cov=src/arete --cov-report=term-missing {{TESTS}} {{args}}

# Lint backend code with Ruff (no fixes)
[group('quality assurance')]
[doc("ruff check over src/, tests/, arete_ankiconnect/, and scripts/")]
lint:
    @echo "== ruff check =="
    {{RUFF}} check --no-fix {{SRC}} {{TESTS}} {{ADDON}} scripts/

# The tree stays formatted (fix with `just format`)
[group('quality assurance')]
[doc("ruff format --check over src/, tests/, arete_ankiconnect/, and scripts/")]
fmt-check:
    @echo "== ruff format --check =="
    {{RUFF}} format --check {{SRC}} {{TESTS}} {{ADDON}} scripts/

# Format backend code with Ruff
[group('development')]
@format:
    {{RUFF}} format {{SRC}} {{TESTS}} {{ADDON}} scripts/

# Fixers, opt-in and never part of qa: ruff fixes + format, prettier on the plugin
[group('development')]
@fix:
    {{RUFF}} check --fix {{SRC}} {{TESTS}} {{ADDON}} scripts/
    {{RUFF}} format {{SRC}} {{TESTS}} {{ADDON}} scripts/
    {{NPM}} run format

# Static type checking
[group('quality assurance')]
[doc("ty strict type check over src/ and scripts/")]
types:
    @echo "== ty check =="
    {{uv_run}} ty check {{SRC}} scripts/

# Check architectural layers and isolation
[group('quality assurance')]
[doc("import-linter DDD layer, purity, single-door, and acyclicity contracts (.importlinter)")]
layers:
    @echo "== import-linter =="
    {{uv_run}} lint-imports --config .importlinter

# Cognitive complexity ceiling (<= 15)
[group('quality assurance')]
[doc("complexipy cognitive complexity ceiling (<= 15) over src/ and scripts/")]
complexity:
    @echo "== complexipy =="
    {{uv_run}} complexipy {{SRC}} scripts --max-complexity-allowed 15 --failed --plain && echo "complexipy: all functions <= 15"

# Dead code: vulture, configured in [tool.vulture]
[group('quality assurance')]
[doc("vulture dead-code scan over src/ and scripts/")]
dead:
    @echo "== vulture =="
    {{uv_run}} vulture && echo "no dead Python"

# Dependency hygiene: unused, missing, or transitive runtime deps (deptry)
[group('quality assurance')]
[doc("deptry dependency hygiene (DEP001-DEP004) over src/")]
deps:
    @echo "== deptry =="
    {{uv_run}} deptry {{SRC}}

# Shell script linting over every tracked .sh script
[group('quality assurance')]
[doc("shellcheck over every tracked .sh script")]
lint-sh:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "== shellcheck =="
    files=()
    while IFS= read -r f; do files+=("$f"); done < <(git ls-files '*.sh')
    [ "${#files[@]}" -gt 0 ] || { echo "No tracked .sh files found."; exit 1; }
    shellcheck -x -P . "${files[@]}"
    echo "shellcheck: ${#files[@]} scripts ok"

# Offline secret scan over the working tree
[group('quality assurance')]
[doc("gitleaks offline secret scan over the working tree (.gitleaks.toml)")]
secrets:
    @echo "== gitleaks =="
    gitleaks dir --no-banner --config .gitleaks.toml .

# Check that generated docs match the code
[group('quality assurance')]
[doc("Check that generated docs/ARCHITECTURE.md stays in sync")]
@check-docs:
    {{PY}} scripts/gen_architecture.py --check

# Check every manifest carries the version in pyproject.toml
[group('quality assurance')]
[doc("Check manifest and Anki pin version agreement across artifacts")]
@check-versions:
    {{PY}} scripts/sync_versions.py --check

# Write the pyproject version into every manifest (plugin, Anki add-on, package.json)
[group('release')]
@sync-versions:
    {{PY}} scripts/sync_versions.py

# --- Frontend (Obsidian Plugin) ---

# Build Obsidian plugin
[group('obsidian')]
@build-obsidian:
    {{NPM}} run build

# Lint Obsidian plugin
[group('obsidian')]
lint-obsidian:
    {{NPM}} run lint

# Format check Obsidian plugin
[group('obsidian')]
fmt-check-obsidian:
    {{NPM}} run fmt:check

# Plugin import rules (dependency-cruiser)
[group('obsidian')]
lint-deps-obsidian:
    {{NPM}} run lint:deps

# Plugin dead code / unused exports / unused deps (knip)
[group('obsidian')]
dead-obsidian:
    {{NPM}} run lint:dead

# manifest.json minAppVersion covers every Obsidian API the plugin references
[group('obsidian')]
min-app-version-obsidian:
    {{NPM}} run check:min-app-version

# Type-check Obsidian plugin
[group('obsidian')]
types-obsidian:
    cd {{PLUGIN}} && npx tsc --noEmit

# Test Obsidian plugin
[group('obsidian')]
test-obsidian:
    {{NPM}} run test

# Test Obsidian plugin with coverage; enforces the threshold in jest.config.js
[group('obsidian')]
coverage-obsidian:
    {{NPM}} run test:coverage

# --- Release & Artifacts ---

# Build Python package (sdist + wheel)
[group('release')]
@build-python:
    rm -rf dist/
    uv build

# Zip Anki plugin for distribution
[group('release')]
@build-anki:
    rm -rf {{RELEASE}}
    mkdir -p {{RELEASE}}
    cd arete_ankiconnect && zip -r ../{{RELEASE}}/arete_ankiconnect.zip . -x "__pycache__/*" "*/__pycache__/*" "*.pyc" "*.pyo" "*.DS_Store" "meta.json" "*.log" "user_files/*"
    cp {{RELEASE}}/arete_ankiconnect.zip {{RELEASE}}/arete_ankiconnect.ankiaddon

# Everything a release must satisfy, without changing a single file: the qa gate
[group('release')]
verify: qa

# Run the built wheel in a throwaway environment and call its console script.
# The Obsidian plugin shells out to `arete`, so a wheel that builds but does not
# expose that entry point is a broken release every other check would pass.
[group('release')]
@verify-wheel:
    #!/usr/bin/env bash
    set -euo pipefail
    WHEEL=$(ls -t dist/*.whl | head -1)
    uv run --no-project --with "$WHEEL" arete --help > /dev/null
    echo "  wheel ok: $(basename "$WHEEL") exposes a working arete command"

# Full release build: verify, build all three artifacts, run the wheel
[group('release')]
@release: verify build-python build-obsidian build-anki verify-wheel
    @echo "📦 Packaging release artifacts..."
    @cp dist/* {{RELEASE}}/
    @cp {{PLUGIN}}/main.js {{PLUGIN}}/force-graph-3d.js {{PLUGIN}}/manifest.json {{PLUGIN}}/styles.css {{RELEASE}}/
    @echo "✨ Release ready in {{RELEASE}}/"
    @ls -1 {{RELEASE}}/

# --- QA & CI ---

# The gate: every check at once, every failure named. Each PID is waited on by itself
# (a bare `wait` returns only the last job's status). `failed` is a string because macOS
# bash 3.2 errors on an empty array under `set -u`. It never rewrites files: see `fix`.
# Integration tests (Dockerized Anki) stay out: `just test-integration`.
[group('quality assurance')]
[doc("The gate: every offline check at once, every failure named")]
qa:
    #!/usr/bin/env bash
    set -uo pipefail
    names=(lint fmt-check types layers complexity dead deps lint-sh secrets test check-docs check-versions lint-obsidian fmt-check-obsidian lint-deps-obsidian dead-obsidian min-app-version-obsidian types-obsidian test-obsidian)
    logs=$(mktemp -d "${TMPDIR:-/tmp}/arete-qa.XXXXXX")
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
[group('quality assurance')]
[doc("Supply-chain CVE audit of production Python (`uv audit`) and Node (`npm audit`) deps (online, standalone from offline `just qa`)")]
qa-sec *args:
    #!/usr/bin/env bash
    set -uo pipefail
    logs=$(mktemp -d "${TMPDIR:-/tmp}/arete-sec.XXXXXX")
    trap 'rm -rf "$logs"' EXIT
    uv audit --locked --no-dev \
        --ignore-until-fixed PYSEC-2026-4403 \
        --ignore-until-fixed PYSEC-2026-4405 \
        --ignore-until-fixed PYSEC-2026-4406 {{args}} >"$logs/python.out" 2>&1 &
    pid_py=$!
    {{NPM}} audit --omit=dev --audit-level=high >"$logs/npm.out" 2>&1 &
    pid_npm=$!
    failed=""
    wait "$pid_py" || failed="$failed python"
    wait "$pid_npm" || failed="$failed npm"
    echo "== qa-sec: python (uv audit) =="; cat "$logs/python.out"; echo ""
    echo "== qa-sec: obsidian-plugin (npm audit) =="; cat "$logs/npm.out"; echo ""
    if [ -n "$failed" ]; then
        echo "SECURITY AUDIT FAILED:$failed"
        exit 1
    fi
    echo "Security audit passed: python npm."

# Alias kept for CI workflow compatibility (.github/workflows/ci.yml calls `just security`)
[group('quality assurance')]
[doc("Alias for `just qa-sec`")]
security *args:
    @just qa-sec {{args}}

# Copy-paste duplication scan across Python and TypeScript source trees
[group('quality assurance')]
dupes:
    npx --yes jscpd --min-tokens 80 --ignore "**/tests/**,**/coverage/**,**/node_modules/**" {{SRC}} {{ADDON}} {{PLUGIN}}/src

# 7,000-note unchanged-sync wall-time benchmark (requires Dockerized Anki)
[group('test')]
bench *args:
    ARETE_BENCH=1 {{PYTEST}} --force-enable-socket {{TESTS}}/integration/test_sync_benchmark.py -s {{args}}

# Locally, run `just test-integration` on its own: the integration conftest starts its
# own container and tears it down after. docker-up / wait-for-anki / docker-down below
# are for CI, which exports ANKI_CONNECT_URL so the conftest uses that container.

# --- System ---

# Clean up build artifacts and caches
[group('system')]
@clean:
    @echo "🧹 Cleaning project..."
    rm -rf dist/ {{RELEASE}}/
    find {{SRC}} {{TESTS}} {{ADDON}} scripts -type d -name "__pycache__" -exec rm -rf {} +
    rm -rf .pytest_cache/ .ruff_cache/ .import_linter_cache/ .grimp_cache/ .complexipy_cache/ .hypothesis/ .cache/ site/ coverage.xml .coverage .coverage.*
    @echo "✨ Cleaned."

# --- Infrastructure ---

# Seed Anki preferences and media directory for Docker
[group('infra')]
@setup-anki-data:
    {{PY}} scripts/setup_anki_data.py

# Start Dockerized Anki
[group('infra')]
@docker-up compose="docker/docker-compose.yml": setup-anki-data
    docker compose -f {{compose}} up -d

# Stop Dockerized Anki
[group('infra')]
@docker-down compose="docker/docker-compose.yml":
    docker compose -f {{compose}} down

# Wait for Anki to be ready
[group('infra')]
@wait-for-anki:
    {{PY}} scripts/wait_for_anki.py

# Start Dockerized Anki (optimized for Mac/OrbStack)
[group('infra')]
@mac-docker-up:
    @echo "🚀 Starting OrbStack..."
    @orb start
    @echo "⌛ Waiting for Docker daemon..."
    @while ! docker info > /dev/null 2>&1; do sleep 1; done
    @just docker-up
