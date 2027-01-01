# Task runner (docs/dev-reference.md §2). `just` lists recipes.

# List recipes
default:
    @just --list --unsorted

# Verify the dev environment (tool versions, lockfiles, weights, Docker, mounts), then .env and the settings it gives
doctor:
    #!/usr/bin/env bash
    status=0
    ./scripts/bootstrap.sh --check || status=1
    # Ollama where `just dev` runs it (scripts/dev.sh), unless set in the environment.
    OLLAMA_URL="${OLLAMA_URL:-http://localhost:11434}" \
      uv run --no-sync --project backend python scripts/check_env.py || status=1
    exit "$status"

# Migrate, then the API, worker, Vite dev server and Ollama together; Ctrl-C stops them all. Extra arguments go to Vite
dev *args:
    scripts/dev.sh {{args}}

# API on APP_PORT with reload. Runs from the repo root so `.env` and `./data` resolve here.
api *args:
    uv run --no-sync --project backend python -m photo_triage.api --reload {{args}}

# Worker, from the repo root like `just api`. `--once` drains the queue and exits; `noop N` queues N noop jobs
worker *args:
    uv run --no-sync --project backend python -m photo_triage.worker {{args}}

# Vite dev server, proxying /api to the API on APP_PORT (run `just api` alongside)
[working-directory: 'frontend']
web *args:
    pnpm exec vite {{args}}

# A scratch copy of the app on free ports, with empty photo, trash and data dirs and no .env; Ctrl-C stops it and deletes them
preview:
    scripts/scratch_stack.sh --state .screenshots/preview.json

# Screenshots of a page at desktop and phone widths into .screenshots/ (`just shot --help`). Uses a running preview, or a scratch stack of its own
[positional-arguments]  # so a selector with spaces stays one argument
shot *args:
    scripts/frontend-run.sh exec node scripts/screenshot.ts "$@"

# Upgrade the database in DATA_DIR to head, backing it up to DATA_DIR/backups first (the API and worker never migrate)
db-migrate:
    uv run --no-sync --project backend python -m photo_triage.db migrate

# Drop and re-migrate the database in DATA_DIR (from `.env`, like `just api`)
db-reset:
    uv run --no-sync --project backend alembic -c backend/alembic.ini downgrade base
    uv run --no-sync --project backend alembic -c backend/alembic.ini upgrade head

# Regenerate the tier-1 synthetic fixtures in backend/tests/fixtures/synthetic/ (needs the pinned exiftool and ffmpeg)
fixtures *args:
    uv run --no-sync --project backend python scripts/make_synthetic_fixtures.py {{args}}

# Install backend dependencies exactly as locked
[working-directory: 'backend']
sync:
    uv sync --locked

# Format and auto-fix lint where possible
[working-directory: 'backend']
fmt:
    uv run --no-sync ruff format . ../scripts ../tools
    uv run --no-sync ruff check --fix . ../scripts ../tools

# Formatting, lint, file-mutation guard, import contracts
[working-directory: 'backend']
lint:
    uv run --no-sync ruff format --check . ../scripts ../tools
    uv run --no-sync ruff check . ../scripts ../tools
    python3 ../scripts/check_file_mutation.py
    uv run --no-sync lint-imports

# pyright (strict for src/, basic for tests/ and scripts/)
[working-directory: 'backend']
typecheck:
    uv run --no-sync pyright

# Unit, integration, and safety tests with coverage gates (fake ML; fast).
# `just test PATH…` or `just test -k EXPR` runs only those, without coverage. Paths
# are relative to where you run it, or to backend/.
[working-directory: 'backend']
[positional-arguments]  # so a quoted -k expression stays one
test *args:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ $# -eq 0 ]; then
        uv run --no-sync pytest --cov=photo_triage
        # ≥ 90% branch coverage on identity and move detection (dev-environment §8)
        uv run --no-sync coverage report --fail-under=90 --include='src/photo_triage/pipeline/identity.py,src/photo_triage/pipeline/scan.py'
        # ≥ 90% branch coverage on the purge, and the file deletes it makes (dev-environment §8)
        uv run --no-sync coverage report --fail-under=90 --include='src/photo_triage/pipeline/purge.py,src/photo_triage/worker/purge_schedule.py,src/photo_triage/files/trash.py'
        exit
    fi
    selected=()
    for arg in "$@"; do
        # A path from the directory `just` ran in, e.g. backend/tests/... from the root.
        path="${arg%%::*}"
        if [[ "$arg" != -* && ! -e "$path" && -e "{{invocation_directory()}}/$path" ]]; then
            arg="{{invocation_directory()}}/$arg"
        fi
        selected+=("$arg")
    done
    uv run --no-sync pytest --no-cov "${selected[@]}"

# Copy the model weights (scripts/bootstrap.sh puts them in ~/.cache/photo-triage/models)
# to DEST, the stack's MODELS_DIR host folder, e.g. to carry them to the NUC
models dest:
    @test -f ~/.cache/photo-triage/models/clip/ViT-B-32/clip.json || { echo "No CLIP export in ~/.cache/photo-triage/models: run scripts/bootstrap.sh first" >&2; exit 1; }
    mkdir -p "{{dest}}"
    cp -a ~/.cache/photo-triage/models/. "{{dest}}/"
    @echo "Copied the models to {{dest}}. Set MODELS_DIR={{dest}} in the stack's .env."

# Tests that run the real ML models on cached weights (slow)
[working-directory: 'backend']
test-models *args:
    uv run --no-sync pytest -m models {{args}}

# Benchmarks on large synthetic data, printing their timings (slow; not in `just check`)
[working-directory: 'backend']
bench *args:
    uv run --no-sync pytest -m bench -s {{args}}

# Known vulnerabilities in runtime dependencies
[working-directory: 'backend']
audit:
    #!/usr/bin/env bash
    set -euo pipefail
    req="$(mktemp)"; trap 'rm -f "$req"' EXIT
    uv export --locked --no-dev --no-group export --no-emit-project --format requirements-txt -o "$req" >/dev/null
    # Ignored advisories (dev-environment §8): each has no fixed release and is in
    # code photo-triage never calls. Remove each one when its fix ships.
    # - GHSA-rr9w-vmjp-9cg9 (Pillow <= 13.0.0): ImageMath integer divide/modulo
    #   of INT32_MIN by -1 crashes. We don't use ImageMath. (#186)
    uv run --no-sync pip-audit --disable-pip --require-hashes -r "$req" \
        --ignore-vuln GHSA-rr9w-vmjp-9cg9
    # The frontend's runtime dependencies (deck.gl), from its lockfile: high and critical
    cd ../frontend && pnpm audit --prod --audit-level high

# Install frontend dependencies exactly as locked
[working-directory: 'frontend']
web-sync:
    pnpm install --frozen-lockfile

# Format and auto-fix frontend lint where possible
[working-directory: 'frontend']
web-fmt:
    pnpm exec prettier --write .
    pnpm exec eslint --fix .

# Frontend: svelte-check (strict), eslint, prettier, Vitest, production build
[working-directory: 'frontend']
web-check:
    pnpm run check
    pnpm run lint
    pnpm run format:check
    pnpm run test
    pnpm run build

# Regenerate the frontend's API types from the backend's OpenAPI schema
api-types:
    scripts/api_types.sh

# Fail if the committed API types are out of date (as the CI contract job does)
contract:
    scripts/api_types.sh --check

# Lint the Dockerfile (as pre-commit does), build the image and smoke-test it (as the CI docker job does)
image tag="photo-triage:dev":
    scripts/mise-run.sh hadolint docker/Dockerfile
    docker build $(scripts/image_pins.sh --build-arg) -f docker/Dockerfile -t {{tag}} .
    scripts/docker_smoke.sh {{tag}}

# The Compose stack from an image of this checkout, against `.stack/` (`up` by default; other args go to `docker compose`)
[positional-arguments]  # so a quoted argument stays one
stack *args:
    scripts/stack.sh "$@"

# The app on a synthetic library of N items (default 100k), on the LAN at MAP_STACK_PORT (8100), for trying the map on phones; Ctrl-C stops it
map-stack count="100000":
    scripts/map_stack.sh {{count}}

# End-to-end tests: Playwright at desktop and phone sizes against the Compose stack,
# on a fresh copy of the tier-1 fixtures with the fake embedder (scripts/e2e.sh).
# Arguments go to Playwright, e.g. `just e2e --project phone`
[positional-arguments]  # so a quoted argument stays one
e2e *args:
    scripts/e2e.sh "$@"

# The stack against the whole library at /mnt/pictures, read-only, for measuring at
# scale; `just dry-run-full report` prints the numbers so far, `… down` stops it
[positional-arguments]  # so a quoted argument stays one
dry-run-full *args:
    scripts/dry_run_full.sh "$@"

# Quality scores and flagged counts at candidate thresholds, read-only, numbers only (#179)
quality-report *args:
    uv run --no-sync --project backend python scripts/quality_report.py {{args}}

# Folders of the dry run's thumbnails by kind of flag, outside the repo, for judging (#179)
junk-folders *args:
    uv run --no-sync --project backend python scripts/junk_folders.py {{args}}

# Folders of the dry run's face crops by band, outside the repo, for judging (#211)
face-folders *args:
    uv run --no-sync --project backend python scripts/face_folders.py {{args}}

# Each tagging model on a sample of the dry run, under the NUC's CPU cap, and a page to judge them on, outside the repo (#267)
tag-bakeoff *args:
    uv run --no-sync --project backend python scripts/tag_bakeoff.py {{args}}

# Every pre-commit hook against every file
pre-commit:
    pre-commit run --all-files

# Migrations: up from empty, down, up again; alembic check; none already on main changed
migrations-check:
    scripts/check_migrations.sh

# The gate before a PR merges (CI doesn't run on PRs): everything CI runs on main
# except the image build, the model tier and E2E (dev-environment §8)
check: pre-commit lint typecheck test web-check contract migrations-check audit
