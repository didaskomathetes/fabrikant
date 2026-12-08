"""Decision requests: ``effect_owner``, the process that runs an approved request's effect (ADR proposal 0078).

Set with ``effect_started_at`` (``host:pid:boot``): startup reconciliation leaves an effect another live process
still runs alone (a CLI approval during server start) instead of applying it a second time.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-06
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("decision_requests", sa.Column("effect_owner", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("decision_requests", "effect_owner")
