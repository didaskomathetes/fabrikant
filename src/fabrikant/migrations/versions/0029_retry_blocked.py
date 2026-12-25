"""Explicit retry block for failures whose class stays meaningful (#1092).

Adds nullable ``retry_blocked`` flags to ``runs`` and ``steps``: a known failure class
(typically ``transient``) whose automatic retries are nevertheless withheld, e.g. a lost sandbox
for an agent with a ``github_identity`` that may already have pushed or replied.

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("retry_blocked", sa.Boolean(), nullable=True))
    op.add_column("steps", sa.Column("retry_blocked", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("steps", "retry_blocked")
    op.drop_column("runs", "retry_blocked")
