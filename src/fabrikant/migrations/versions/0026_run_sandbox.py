"""Run sandbox configuration: ``runs.sandbox``.

Stores the sandbox/runtime configuration (enabled, runtime, image) a run executed with as JSON
text, so golden capture/eval and replay can detect an environment mismatch.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-21
"""

import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("sandbox", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "sandbox")
