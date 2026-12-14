"""Run log in the store (ADR 0083): tables ``run_log_heads`` and ``run_log_chunks``.

The ``database`` adapter of :mod:`fabrikant.runlog` — a run's raw log as ordered ``BLOB``/``bytea`` chunks, so a
run orchestrator in a Kubernetes Job (ADR 0075) can stream output where the server can read it. The head row
(next chunk sequence + total size) serialises concurrent appends; no foreign key to ``runs``, because a line
can be appended before the run record exists.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "run_log_heads",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("project", sa.Text(), nullable=False),
        sa.Column("next_seq", sa.Integer(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.CheckConstraint("run_id <> ''", name=op.f("ck_run_log_heads_id_not_empty")),
        sa.CheckConstraint("project <> ''", name=op.f("ck_run_log_heads_project_not_empty")),
        sa.CheckConstraint("next_seq >= 0", name=op.f("ck_run_log_heads_next_seq_non_negative")),
        sa.CheckConstraint("size >= 0", name=op.f("ck_run_log_heads_size_non_negative")),
        sa.PrimaryKeyConstraint("run_id", name=op.f("pk_run_log_heads")),
    )
    op.create_index("ix_run_log_heads_project", "run_log_heads", ["project"], unique=False)
    op.create_table(
        "run_log_chunks",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("start_offset", sa.Integer(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.CheckConstraint("seq >= 0", name=op.f("ck_run_log_chunks_seq_non_negative")),
        sa.CheckConstraint("start_offset >= 0", name=op.f("ck_run_log_chunks_start_offset_non_negative")),
        sa.PrimaryKeyConstraint("run_id", "seq", name=op.f("pk_run_log_chunks")),
    )


def downgrade() -> None:
    op.drop_table("run_log_chunks")
    op.drop_index("ix_run_log_heads_project", table_name="run_log_heads")
    op.drop_table("run_log_heads")
