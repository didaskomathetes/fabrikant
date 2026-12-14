"""Decision requests (ADR proposal 0078): table ``decision_requests`` and ``approvals.decision_request``.

A run that waits on a request references it from its approval (one nullable column, native ADD/DROP COLUMN on
SQLite and PostgreSQL — no batch rebuild, which would cascade into ``approval_permissions``).

``blocks``: whether the run that made the request waits on it (the kind gives the default). ``effect_started_at``:
set durably before an approved request's effect runs, so that a restart can tell an interrupted effect from one
that never started (startup reconciliation).

Replaces an unreleased revision 0009 of the stage-1 push gate (columns on ``approvals``); a database that ran it
must be downgraded to 0008 with that code first.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

_STATUSES = "'pending', 'approved', 'rejected', 'applied', 'failed', 'stale', 'withdrawn'"


def upgrade() -> None:
    op.create_table(
        "decision_requests",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("project", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=True),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("context", sa.Text(), server_default="{}", nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("response", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("result", sa.Text(), nullable=True),
        sa.Column("requested_by", sa.Text(), nullable=False),
        sa.Column("decided_by", sa.Text(), nullable=True),
        sa.Column("requested_at", sa.Text(), nullable=False),
        sa.Column("decided_at", sa.Text(), nullable=True),
        sa.Column("applied_at", sa.Text(), nullable=True),
        sa.Column("blocks", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("effect_started_at", sa.Text(), nullable=True),
        sa.CheckConstraint("id <> ''", name=op.f("ck_decision_requests_id_not_empty")),
        sa.CheckConstraint("kind <> ''", name=op.f("ck_decision_requests_kind_not_empty")),
        sa.CheckConstraint(f"status IN ({_STATUSES})", name=op.f("ck_decision_requests_status")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_decision_requests")),
    )
    op.create_index("ix_decision_requests_status_order", "decision_requests", ["status", "requested_at"])
    op.create_index("ix_decision_requests_order", "decision_requests", ["requested_at", "id"])
    op.create_index("ix_decision_requests_run", "decision_requests", ["run_id"])
    op.add_column("approvals", sa.Column("decision_request", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("approvals", "decision_request")
    op.drop_index("ix_decision_requests_run", table_name="decision_requests")
    op.drop_index("ix_decision_requests_order", table_name="decision_requests")
    op.drop_index("ix_decision_requests_status_order", table_name="decision_requests")
    op.drop_table("decision_requests")
