"""jobs: metadata reads ahead of scans, re-prioritising the open jobs

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-22 22:00:00.000000
"""

# Written by hand: basic, not strict, type checking.
# pyright: basic

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# `photo_triage.worker.queue.PRIORITY` before and after, written out: a migration
# mustn't change when the code does.
BEFORE = {
    "metadata_write": 0,
    "walk": 1,
    "scan": 1,
    "metadata_read": 1,
    "frames": 2,
    "thumbnail": 2,
    "layout": 2,
    "atlases": 2,
    "clip": 3,
    "quality": 4,
    "faces": 5,
    "recognize": 5,
    "duplicates": 6,
    "purge": 6,
    "llm_tag": 7,
    "noop": 8,
}
AFTER = {
    "metadata_write": 0,
    "walk": 1,
    "metadata_read": 2,
    "scan": 3,
    "frames": 4,
    "thumbnail": 4,
    "layout": 4,
    "atlases": 4,
    "clip": 5,
    "quality": 6,
    "faces": 7,
    "recognize": 7,
    "duplicates": 8,
    "purge": 8,
    "llm_tag": 9,
    "noop": 10,
}


def _set(priorities: dict[str, int]) -> None:
    # Every job, not only open ones: a finished job retried by hand keeps its row.
    jobs = sa.table("jobs", sa.column("stage", sa.String), sa.column("priority", sa.Integer))
    case = sa.case(priorities, value=jobs.c.stage, else_=jobs.c.priority)
    op.execute(jobs.update().values(priority=case))


def upgrade() -> None:
    _set(AFTER)


def downgrade() -> None:
    _set(BEFORE)
