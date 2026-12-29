"""Resolved sandbox image reference per run (#415).

Additive, nullable: old runs keep NULL (= empty/unknown), runs with the sandbox off store an empty string.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-29
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("sandbox_image", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "sandbox_image")
