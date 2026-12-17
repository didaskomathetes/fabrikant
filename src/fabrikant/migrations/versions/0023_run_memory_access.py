"""Agent memory access during a run (ADR 0095): ``run_memory_gaps``, ``run_memory_proposals``, ``run_memory_tokens``.

- ``run_memory_gaps``: versions a replay should get from its frozen set but cannot (deleted or sealed);
- ``run_memory_proposals``: what agent sessions proposed, scanned, shared within the run and its retry chain, filed
  as ``memory_change`` requests after the run;
- ``run_memory_tokens``: the memory gateway's per-session run tokens (SHA-256 of the secret only).

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-17
"""

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def _run_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(["run_id"], ["runs.id"], name=op.f(f"fk_{table}_run_id_runs"), ondelete="CASCADE")


def upgrade() -> None:
    op.create_table(
        "run_memory_gaps",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("memory_id", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("noted_at", sa.Text(), nullable=False),
        _run_fk("run_memory_gaps"),
        sa.PrimaryKeyConstraint("run_id", "memory_id", name=op.f("pk_run_memory_gaps")),
    )
    op.create_table(
        "run_memory_proposals",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("step", sa.Text(), nullable=False),
        sa.Column("proposal", sa.Text(), nullable=False),
        sa.Column("scan_verdict", sa.Text(), nullable=False),
        sa.Column("scan_findings", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=True),
        sa.Column("filing_error", sa.Text(), nullable=True),
        sa.CheckConstraint("seq >= 0", name=op.f("ck_run_memory_proposals_seq_non_negative")),
        _run_fk("run_memory_proposals"),
        sa.PrimaryKeyConstraint("run_id", "seq", name=op.f("pk_run_memory_proposals")),
    )
    op.create_table(
        "run_memory_tokens",
        sa.Column("token_hash", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=False),
        sa.Column("revoked_at", sa.Text(), nullable=True),
        sa.CheckConstraint("token_hash <> ''", name=op.f("ck_run_memory_tokens_token_hash_not_empty")),
        _run_fk("run_memory_tokens"),
        sa.PrimaryKeyConstraint("token_hash", name=op.f("pk_run_memory_tokens")),
    )
    op.create_index("ix_run_memory_tokens_run", "run_memory_tokens", ["run_id"])


def downgrade() -> None:
    op.drop_index("ix_run_memory_tokens_run", table_name="run_memory_tokens")
    op.drop_table("run_memory_tokens")
    op.drop_table("run_memory_proposals")
    op.drop_table("run_memory_gaps")
