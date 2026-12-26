"""faces: recognition's candidate person for a borderline face

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-26 10:00:00.000000
"""

# Written by hand: basic, not strict, type checking.
# pyright: basic

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("faces", schema=None) as batch_op:
        batch_op.add_column(sa.Column("candidate_person_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("candidate_similarity", sa.Float(), nullable=True))
        batch_op.create_foreign_key(
            op.f("fk_faces_candidate_person_id_people"),
            "people",
            ["candidate_person_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index("ix_faces_candidate_person_id", ["candidate_person_id"])


def downgrade() -> None:
    with op.batch_alter_table("faces", schema=None) as batch_op:
        batch_op.drop_index("ix_faces_candidate_person_id")
        batch_op.drop_constraint(op.f("fk_faces_candidate_person_id_people"), type_="foreignkey")
        batch_op.drop_column("candidate_similarity")
        batch_op.drop_column("candidate_person_id")
