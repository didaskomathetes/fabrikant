"""Sandbox failure evidence on steps: ``pod_diagnostics``, ``idle_s``, ``output_bytes`` (ADR 0081).

A failed/timed-out sandboxed agent step records the pod diagnostics captured before the
pod was deleted (opaque JSON text — phase, container statuses incl. OOMKilled/restarts,
bounded log tail; shape owned by the k8s runtime) and the byte-level liveness of the
session (seconds since the last byte, total output bytes), so the evidence survives in
the step record after the pod is gone.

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
    # Native ADD COLUMNs (nullable, without constraint) like migration 0003: a batch
    # rebuild of `steps` would cascade-delete its child tables.
    op.add_column("steps", sa.Column("pod_diagnostics", sa.Text(), nullable=True))
    op.add_column("steps", sa.Column("idle_s", sa.Float(), nullable=True))
    op.add_column("steps", sa.Column("output_bytes", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("steps", "output_bytes")
    op.drop_column("steps", "idle_s")
    op.drop_column("steps", "pod_diagnostics")
