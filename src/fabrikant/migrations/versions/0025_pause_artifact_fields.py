"""Pause artifact record fields (ADR 0075, #141): ``runs.pause_store``, ``pause_digest``, ``agent_state_digest``.

The paused run's record names the run-artifact store its workspace and agent-state artifacts were written to and the
SHA-256 digests of their bytes, so a resume reads from that store and verifies what it restores.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-18
"""

import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Native ADD COLUMN (nullable, no constraint): no batch mode, which would recreate `runs` (and cascade).
    op.add_column("runs", sa.Column("pause_store", sa.Text(), nullable=True))
    op.add_column("runs", sa.Column("pause_digest", sa.Text(), nullable=True))
    op.add_column("runs", sa.Column("agent_state_digest", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "agent_state_digest")  # SQLite ≥ 3.35 / PostgreSQL: native DROP COLUMN
    op.drop_column("runs", "pause_digest")
    op.drop_column("runs", "pause_store")
