#!/usr/bin/env bash
# The migrations check (dev-environment §8), run by `just check` and CI's
# migrations job: upgrade from empty, downgrade, upgrade again; `alembic check`;
# and, off main, no migration already on origin/main modified, renamed or deleted.
# It uses a scratch DATA_DIR, never the one in `.env`.
set -euo pipefail
cd "$(dirname "$0")/.."

scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
export DATA_DIR="$scratch/data" PHOTO_DIR="$scratch/photos"

alembic() { uv run --no-sync --project backend alembic -c backend/alembic.ini "$@"; }
alembic upgrade head
alembic downgrade base
alembic upgrade head
alembic check

# A migration that's on main may already have run against real databases.
# Changing it would leave those databases out of step with fresh ones, so a
# branch may add migrations but not modify, rename or delete existing ones.
if git rev-parse --verify --quiet origin/main >/dev/null; then
    base="$(git merge-base origin/main HEAD)"
    if [ "$base" != "$(git rev-parse HEAD)" ]; then
        changed="$(git diff --name-status --diff-filter=MDR "$base" HEAD \
            -- backend/src/photo_triage/db/migrations/versions/)"
        if [ -n "$changed" ]; then
            echo "Migrations already on main were changed. Add a new migration instead:" >&2
            echo "$changed" >&2
            exit 1
        fi
    fi
fi
echo "Migrations OK"
