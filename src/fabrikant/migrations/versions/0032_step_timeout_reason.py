"""Timeout reason and last progress sample on timed-out steps (issue #675).

Adds ``timeout_reason`` (deadline | idle) and ``progress`` (JSON text of the last progress sample) to
``steps`` with plain ALTER TABLE statements (no table rebuild, which would cascade-delete child rows).
Existing records keep NULL and stay valid.

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-29
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("steps", sa.Column("timeout_reason", sa.Text(), nullable=True))
    op.add_column("steps", sa.Column("progress", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("steps", "progress")
    op.drop_column("steps", "timeout_reason")
