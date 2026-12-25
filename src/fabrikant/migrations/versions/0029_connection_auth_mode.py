"""Explicit authentication mode for CLI agent connection secrets (ADR 0052 amendment 2026-12-24, #878).

Adds ``connections.auth_mode`` (``api_key`` or ``subscription``; empty = unset). Existing rows stay
empty: a claude_code connection with a secret then fails as ``environment`` until an admin sets its
mode or removes the secret.

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("connections", sa.Column("auth_mode", sa.Text(), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("connections", "auth_mode")
