"""quality review: leases, and undone decisions

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-29 20:30:00.000000
"""

# Written by hand and checked against the models: basic, not strict, type checking.
# pyright: basic

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "quality_leases",
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("reviewer", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_quality_leases_item_id_items"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("item_id", name=op.f("pk_quality_leases")),
    )
    with op.batch_alter_table("reviews") as batch:
        batch.add_column(sa.Column("undone_at", sa.DateTime(), nullable=True))
    op.create_index(
        "ix_reviews_kind_decision_undone_at_item_id",
        "reviews",
        ["kind", "decision", "undone_at", "item_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_reviews_kind_decision_undone_at_item_id", table_name="reviews")
    with op.batch_alter_table("reviews") as batch:
        batch.drop_column("undone_at")
    op.drop_table("quality_leases")
