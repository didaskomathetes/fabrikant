"""Gate-fix rounds used by a shell step: column ``steps.fix_rounds`` (ADR 0097).

A shell gate that opts into the gate-fix round records how many repair rounds it ran before
passing, so the UI can show it and cost exporters can attribute the extra fix sessions.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-17
"""

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Native ADD COLUMN (nullable, without constraint) instead of batch mode: batch rebuilds
    # `steps`, and the DROP of the old table with active foreign keys triggered the CASCADE
    # deletion of the child tables (usage, review, verify). Same pattern as 0003 (steps.verdict).
    op.add_column("steps", sa.Column("fix_rounds", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("steps", "fix_rounds")  # SQLite ≥ 3.35 / PostgreSQL: native DROP COLUMN
