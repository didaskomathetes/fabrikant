"""Named connections: ``models``, the list of models one connection serves (ADR 0052 amendment 2026-12-09).

A provider endpoint serves many models under one credential set. ``models`` is a JSON list of model
entries (``id`` plus optional per-model pricing, USD); the existing ``model`` column stays the
connection's default model. Stored as JSON text (server_default ``[]``) so existing rows and the
SQLite default store keep working — see the ``connections`` table note in :mod:`fabrikant.runschema`.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-09
"""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("connections", sa.Column("models", sa.Text(), nullable=False, server_default="[]"))


def downgrade() -> None:
    op.drop_column("connections", "models")
