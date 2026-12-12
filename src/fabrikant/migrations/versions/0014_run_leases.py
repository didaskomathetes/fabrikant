"""Run liveness leases in the store: table ``run_leases`` (ADR 0075 stage 2, #51).

One heartbeat row per live run (owner token + last renewal, epoch seconds), claimed by the
run orchestrator before the run record exists — hence no foreign key to ``runs``. The reaper
at server/MCP start uses it (fresh foreign lease = run lives in another process, possibly on
another host that shares only the database) instead of "running at start means dead"; the
host-local file lease (ADR 0028) stays as the same-host mechanism.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-12
"""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "run_leases",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("project", sa.Text(), nullable=False),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("heartbeat", sa.Float(), nullable=False),
        sa.CheckConstraint("run_id <> ''", name=op.f("ck_run_leases_id_not_empty")),
        sa.CheckConstraint("project <> ''", name=op.f("ck_run_leases_project_not_empty")),
        sa.CheckConstraint("owner <> ''", name=op.f("ck_run_leases_owner_not_empty")),
        sa.CheckConstraint("heartbeat > 0", name=op.f("ck_run_leases_heartbeat_positive")),
        sa.PrimaryKeyConstraint("run_id", name=op.f("pk_run_leases")),
    )


def downgrade() -> None:
    op.drop_table("run_leases")
