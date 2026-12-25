"""Branch-scoped artifact storage for retained step artifacts (issue #1128).

Adds ``run_artifact_branch_chunks``: the latest artifact per (project, branch, kind),
not tied to a run record. Run-scoped ``run_artifact_chunks`` is unchanged.

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "run_artifact_branch_chunks",
        sa.Column("project", sa.Text(), nullable=False),
        sa.Column("branch", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.PrimaryKeyConstraint("project", "branch", "kind", "seq"),
        sa.CheckConstraint("project <> ''", name="project_not_empty"),
        sa.CheckConstraint("branch <> ''", name="branch_not_empty"),
        sa.CheckConstraint("kind <> ''", name="kind_not_empty"),
        sa.CheckConstraint("seq >= 0", name="seq_non_negative"),
    )


def downgrade() -> None:
    op.drop_table("run_artifact_branch_chunks")
