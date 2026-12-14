"""Branch overrides in the store (ADR 0004, ADR 0034 follow-up: remaining state).

Table ``branch_overrides`` (one row per project: the runtime target branch laid over the
spec default). It replaces ``state/branch-overrides.json``; :mod:`fabrikant.branches`
imports the legacy file once (then renames it aside) — no dual write.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "branch_overrides",
        sa.Column("project", sa.Text(), nullable=False),
        sa.Column("branch", sa.Text(), nullable=False),
        sa.CheckConstraint("project <> ''", name=op.f("ck_branch_overrides_project_not_empty")),
        sa.CheckConstraint("branch <> ''", name=op.f("ck_branch_overrides_branch_not_empty")),
        sa.PrimaryKeyConstraint("project", name=op.f("pk_branch_overrides")),
    )


def downgrade() -> None:
    op.drop_table("branch_overrides")
