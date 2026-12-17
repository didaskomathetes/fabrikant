"""Extra visible step records: table ``step_records`` (ADR 0097).

A step may produce extra visible executions besides its own record — a shell gate's fix rounds
record "test · fix 1" (the agent session) and "test · retry 1" (the gate re-run) next to the
original "test" failure, each with its own status, output, summary, duration and usage.

Revision ID: 0023
Revises: 0021
Create Date: 2026-12-17
"""

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0021"
branch_labels = None
depends_on = None

_STEP_STATUSES = "'running', 'waiting', 'pass', 'fail', 'timeout', 'error', 'skipped'"
_FAILURE_KINDS = "'interrupted', 'transient', 'environment', 'outcome', 'unknown'"


def upgrade() -> None:
    op.create_table(
        "step_records",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("step_idx", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("duration_s", sa.Float(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("output", sa.Text(), nullable=True),
        sa.Column("failure_kind", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("provider", sa.Text(), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Float(), nullable=True),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=True),
        sa.Column("cache_write_tokens", sa.Integer(), nullable=True),
        sa.Column("billing", sa.Text(), nullable=True),
        sa.CheckConstraint(f"status IN ({_STEP_STATUSES})", name=op.f("ck_step_records_status")),
        sa.CheckConstraint(
            f"failure_kind IS NULL OR failure_kind IN ({_FAILURE_KINDS})", name=op.f("ck_step_records_failure_kind")
        ),
        sa.CheckConstraint(
            "failure_kind IS NULL OR status IN ('fail', 'timeout', 'error')",
            name=op.f("ck_step_records_failure_kind_only_failed"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id", "step_idx"],
            ["steps.run_id", "steps.idx"],
            name=op.f("fk_step_records_run_id_steps"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("run_id", "step_idx", "seq", name=op.f("pk_step_records")),
    )


def downgrade() -> None:
    op.drop_table("step_records")
