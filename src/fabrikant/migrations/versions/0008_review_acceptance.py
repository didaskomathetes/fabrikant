"""Review acceptance criteria: table ``review_acceptance`` (ADR 0013 stage 2).

One row per checked criterion of a review result. ``review``/``pr_review`` steps always emitted
``review.acceptance``, which the store rejected, so older databases hold nothing to backfill.

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-28
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "review_acceptance",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("step_idx", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("criterion", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=True),
        sa.CheckConstraint("status IN ('met', 'unmet', 'unverifiable')", name=op.f("ck_review_acceptance_status")),
        sa.ForeignKeyConstraint(
            ["run_id", "step_idx"],
            ["review_results.run_id", "review_results.step_idx"],
            name=op.f("fk_review_acceptance_run_id_review_results"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("run_id", "step_idx", "seq", name=op.f("pk_review_acceptance")),
    )


def downgrade() -> None:
    op.drop_table("review_acceptance")
