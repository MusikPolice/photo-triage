"""faces: the person index covers the items a person is in

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-25 16:30:00.000000
"""

# Written by hand: basic, not strict, type checking.
# pyright: basic

from collections.abc import Sequence

from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("faces", schema=None) as batch_op:
        batch_op.drop_index("ix_faces_person_id_rejected_at_cluster_id")
        batch_op.create_index(
            "ix_faces_person_id_rejected_at_cluster_id_item_id",
            ["person_id", "rejected_at", "cluster_id", "item_id"],
            unique=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("faces", schema=None) as batch_op:
        batch_op.drop_index("ix_faces_person_id_rejected_at_cluster_id_item_id")
        batch_op.create_index(
            "ix_faces_person_id_rejected_at_cluster_id",
            ["person_id", "rejected_at", "cluster_id"],
            unique=False,
        )
