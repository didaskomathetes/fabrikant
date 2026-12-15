"""Loop pause/disable state in the store (ADR 0019, ADR 0034 follow-up #86).

Tables ``loop_states`` (current pause/disable per project/loop, ``loop = ''`` = project level,
only non-active states stored) and ``loop_state_changes`` (append-only audit trail). They replace
``state/run-states.json`` / ``state/run-state-changes.jsonl``; :mod:`fabrikant.pause` imports the
legacy files once (then renames them aside) — no dual write.

Revision ID: 0018
Revises: 0017 (spec_snapshots, merged first via #522)
Create Date: 2026-12-14

Renumbered from 0016, then 0017: two migrations carried that revision id (this one and
``0016_run_log_chunks``), which left alembic with multiple heads.
"""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "loop_states",
        sa.Column("project", sa.Text(), nullable=False),
        sa.Column("loop", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("until", sa.Text(), nullable=True),
        sa.CheckConstraint("project <> ''", name=op.f("ck_loop_states_project_not_empty")),
        sa.CheckConstraint("state IN ('paused', 'disabled')", name=op.f("ck_loop_states_state_valid")),
        sa.PrimaryKeyConstraint("project", "loop", name=op.f("pk_loop_states")),
    )
    op.create_table(
        "loop_state_changes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ts", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("project", sa.Text(), nullable=False),
        sa.Column("loop", sa.Text(), nullable=True),
        sa.Column("from_state", sa.Text(), nullable=False),
        sa.Column("to_state", sa.Text(), nullable=False),
        sa.Column("until", sa.Text(), nullable=True),
        sa.CheckConstraint("project <> ''", name=op.f("ck_loop_state_changes_project_not_empty")),
        sa.CheckConstraint(
            "from_state IN ('active', 'paused', 'disabled')", name=op.f("ck_loop_state_changes_from_state_valid")
        ),
        sa.CheckConstraint(
            "to_state IN ('active', 'paused', 'disabled')", name=op.f("ck_loop_state_changes_to_state_valid")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_loop_state_changes")),
    )


def downgrade() -> None:
    op.drop_table("loop_state_changes")
    op.drop_table("loop_states")
