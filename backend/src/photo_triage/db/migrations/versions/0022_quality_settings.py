"""quality settings: weights and thresholds saved from the Quality page

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-22 21:00:00.000000
"""

# Written by hand and checked against the models: basic, not strict, type checking.
# pyright: basic

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "quality_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("weights", sa.JSON(), nullable=False),
        sa.Column("quality_threshold", sa.Float(), nullable=False),
        sa.Column("junk_threshold", sa.Float(), nullable=False),
        sa.Column("actor", sa.String(length=255), nullable=False),
        sa.Column("changed_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_quality_settings")),
    )


def downgrade() -> None:
    op.drop_table("quality_settings")
