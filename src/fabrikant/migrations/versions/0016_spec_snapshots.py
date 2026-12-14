"""Spec snapshot per run (ADR 0075 stage 2): table ``spec_snapshots`` — the run's expanded spec and every
file it references as canonical JSON text (shape owned by :mod:`fabrikant.spec_snapshot`), keyed by run and
read by the orchestrator job / on resume, never as part of run listings.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "spec_snapshots",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("data", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["run_id"], ["runs.id"], name=op.f("fk_spec_snapshots_run_id_runs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("run_id", name=op.f("pk_spec_snapshots")),
    )


def downgrade() -> None:
    op.drop_table("spec_snapshots")
