"""Durable run checkpoints (ADR 0082): table ``run_artifact_chunks`` and ``runs.checkpoint_store``/``checkpoint_sha``.

``run_artifact_chunks`` holds a run's durable bytes — its checkpoint bundle — as ordered ``BLOB``/``bytea`` chunks (the
``database`` adapter of :mod:`fabrikant.runartifacts`, the default on Kubernetes). The run record names the store that
holds the checkpoint and the commit it must carry: recovery reads only from that store and accepts only that commit,
whichever store the installation uses now.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-13
"""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Native ADD COLUMN (nullable, no constraint): no batch mode, which would recreate `runs` (and cascade).
    op.add_column("runs", sa.Column("checkpoint_store", sa.Text(), nullable=True))
    op.add_column("runs", sa.Column("checkpoint_sha", sa.Text(), nullable=True))
    op.create_table(
        "run_artifact_chunks",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.CheckConstraint("kind <> ''", name=op.f("ck_run_artifact_chunks_kind_not_empty")),
        sa.CheckConstraint("seq >= 0", name=op.f("ck_run_artifact_chunks_seq_non_negative")),
        sa.ForeignKeyConstraint(
            ["run_id"], ["runs.id"], name=op.f("fk_run_artifact_chunks_run_id_runs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("run_id", "kind", "seq", name=op.f("pk_run_artifact_chunks")),
    )


def downgrade() -> None:
    op.drop_table("run_artifact_chunks")
    op.drop_column("runs", "checkpoint_sha")  # SQLite ≥ 3.35 / PostgreSQL: native DROP COLUMN
    op.drop_column("runs", "checkpoint_store")
