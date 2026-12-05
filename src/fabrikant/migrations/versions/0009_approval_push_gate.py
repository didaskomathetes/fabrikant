"""Protected-path push gate (ADR proposal 0078): ``approvals.push_branch``, ``push_sha``, ``push_base`` and ``diff``.

Nullable columns, native ADD COLUMN on SQLite and PostgreSQL; older approvals have none of them.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

_COLUMNS = ("push_branch", "push_sha", "push_base", "diff")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column("approvals", sa.Column(name, sa.Text(), nullable=True))


def downgrade() -> None:
    # Native DROP COLUMN (SQLite >= 3.35, as in 0004), not batch mode: batch mode rebuilds `approvals` on SQLite,
    # and dropping the old table cascade-deletes the rows of `approval_permissions`.
    for name in reversed(_COLUMNS):
        op.drop_column("approvals", name)
