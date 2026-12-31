"""Recorded origin of a run's note (#1197).

Additive, nullable: old runs keep NULL (legacy fallback: MCP detection by trigger/actor);
new runs record ``mcp`` (untrusted data) or ``operator`` (trusted operator instructions).

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-29
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("note_origin", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "note_origin")
