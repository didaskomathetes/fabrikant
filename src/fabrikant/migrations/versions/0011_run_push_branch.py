"""Bound push branch: column ``runs.push_branch`` (ADR proposal 0078, decision 8).

The one branch a run may push to, bound by the engine at run start from the loop's branch template and trusted
trigger data (or the pull request's head); ``''``/NULL = none bound. Immutable once set (the run store refuses a
change); every push service checks it.

A run that waits across the upgrade on a ``git_push`` request (``pending``, or ``approved`` with its effect
interrupted) is bound to that request's branch, so that the request still applies: its effect checks the run's
bound branch. A run whose open requests name different branches stays unbound (their effects are refused).

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-06
"""

import json

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

_OPEN = ("pending", "approved")


def _open_push_branches(conn: sa.engine.Connection) -> dict[str, str]:
    """``run id → branch`` of the open ``git_push`` requests, for runs whose open requests all name one branch."""
    requests = sa.table(
        "decision_requests", sa.column("run_id"), sa.column("kind"), sa.column("status"), sa.column("subject")
    )
    rows = conn.execute(
        sa.select(requests.c.run_id, requests.c.subject).where(
            requests.c.kind == "git_push", requests.c.status.in_(_OPEN), requests.c.run_id.is_not(None)
        )
    )
    branches: dict[str, set[str]] = {}
    for run_id, subject in rows:
        try:
            branch = json.loads(subject or "{}").get("branch")
        except (ValueError, AttributeError):
            continue
        if isinstance(branch, str) and branch.strip():
            branches.setdefault(run_id, set()).add(branch.strip())
    return {run_id: next(iter(names)) for run_id, names in branches.items() if len(names) == 1}


def upgrade() -> None:
    op.add_column("runs", sa.Column("push_branch", sa.Text(), nullable=True))
    conn = op.get_bind()
    runs = sa.table("runs", sa.column("id"), sa.column("push_branch"))
    for run_id, branch in _open_push_branches(conn).items():
        conn.execute(
            sa.update(runs)
            .where(runs.c.id == run_id, sa.or_(runs.c.push_branch.is_(None), runs.c.push_branch == ""))
            .values(push_branch=branch)
        )


def downgrade() -> None:
    op.drop_column("runs", "push_branch")
