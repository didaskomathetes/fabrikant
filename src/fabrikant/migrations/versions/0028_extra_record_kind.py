"""Stable machine-readable kind for extra step records (ADR 0097, #682).

Adds ``step_records.kind`` (e.g. ``fix``, ``retry``, ``review_round``, ``check``) so derived
metrics classify stored records without matching localized names. Old rows stay NULL and use the
name-pattern fallback.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-23
"""

import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("step_records", sa.Column("kind", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("step_records", "kind")
