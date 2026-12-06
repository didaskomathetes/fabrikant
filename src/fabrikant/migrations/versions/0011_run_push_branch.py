"""Bound push branch: column ``runs.push_branch`` (ADR proposal 0078, decision 8).

The one branch a run may push to, bound by the engine at run start from the loop's branch template and trusted
trigger data (or the pull request's head); ``''``/NULL = none bound. Immutable once set (the run store refuses a
change); every push service checks it.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-06
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("push_branch", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "push_branch")
