"""Cancel a run: columns ``runs.cancel_requested_at`` / ``runs.cancel_requested_by`` /
``runs.cancel_requested_note`` and the ``canceled`` status in the run state machine (ADR 0098).

A cancel request is a run-store transition: a human records it (``cancel_requested_at``/``by``/``note``) and
the orchestrator acts on it between steps / while it waits for an execution, then books the run as ``canceled``.

The status CHECK constraints change, so SQLite rebuilds ``runs`` and ``steps`` (batch mode). Dropping the
old tables triggers the CASCADE delete of every table referencing ``runs``/``steps`` (foreign keys are
active; the PRAGMA has no effect inside the migration transaction) — so on SQLite those rows are copied to
temporary tables in the database beforehand and restored afterwards. In-database copies keep large child
rows (e.g. ``run_artifact_chunks`` BLOBs) out of Python memory.

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-17
"""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

_OLD_STATUSES = "queued', 'running', 'needs_approval', 'pass', 'fail', 'error', 'rejected"
_OLD_STEP_STATUSES = "running', 'waiting', 'pass', 'fail', 'timeout', 'error', 'skipped"


def _status_check(with_canceled: bool, *, old: str = _OLD_STATUSES) -> str:
    statuses = old + ("', 'canceled" if with_canceled else "")
    return f"status IN ('{statuses}')"


def _ordered_child_tables(bind) -> list[str]:
    """Every table that references ``runs`` directly or transitively, parent before child."""
    insp = sa.inspect(bind)
    names = set(insp.get_table_names())
    refs = {
        name: {fk["referred_table"] for fk in insp.get_foreign_keys(name) if fk["referred_table"] in names}
        for name in names
    }
    children: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name in sorted(names - children - {"runs"}):
            if refs[name] & (children | {"runs"}):
                children.add(name)
                changed = True
    ordered: list[str] = []
    remaining = set(children)
    while remaining:
        ready = sorted(name for name in remaining if not (refs[name] & remaining))
        if not ready:  # a cycle cannot exist with row-level data; guard against a stuck loop
            ready = sorted(remaining)
        ordered.extend(ready)
        remaining.difference_update(ready)
    return ordered


_BACKUP_PREFIX = "_alembic_0022_"


def _preserving_children(alter) -> None:
    """Run ``alter`` on SQLite without losing rows cascaded by the table rebuilds.

    Copies child rows to TEMP tables in the database (no Python buffering) and restores them afterwards."""
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        alter()
        return
    quote = bind.dialect.identifier_preparer.quote
    tables = _ordered_child_tables(bind)
    backups = {name: f"{_BACKUP_PREFIX}{name}" for name in tables}
    for name in tables:
        backup = quote(backups[name])
        bind.execute(sa.text(f"DROP TABLE IF EXISTS temp.{backup}"))  # nosec B608 # reflected identifier, quoted
        bind.execute(
            sa.text(f"CREATE TEMP TABLE {backup} AS SELECT * FROM {quote(name)}")  # nosec B608 # reflected identifiers, quoted
        )
    alter()
    for name in reversed(tables):
        bind.execute(sa.text(f"DELETE FROM {quote(name)}"))  # nosec B608 # reflected table, quoted
    for name in tables:
        backup = quote(backups[name])
        bind.execute(
            sa.text(f"INSERT INTO {quote(name)} SELECT * FROM temp.{backup}")  # nosec B608 # reflected identifiers, quoted
        )
        bind.execute(sa.text(f"DROP TABLE temp.{backup}"))  # nosec B608 # reflected identifier, quoted


def _alter_checks(with_canceled: bool, *, upgrade: bool) -> None:
    def alter() -> None:
        with op.batch_alter_table("runs") as batch_op:
            if upgrade:
                batch_op.add_column(sa.Column("cancel_requested_at", sa.Text(), nullable=True))
                batch_op.add_column(sa.Column("cancel_requested_by", sa.Text(), nullable=True))
                batch_op.add_column(sa.Column("cancel_requested_note", sa.Text(), nullable=True))
            batch_op.drop_constraint("status", type_="check")
            batch_op.create_check_constraint("status", _status_check(with_canceled))
            if not upgrade:
                batch_op.drop_column("cancel_requested_note")
                batch_op.drop_column("cancel_requested_by")
                batch_op.drop_column("cancel_requested_at")
        with op.batch_alter_table("steps") as batch_op:
            batch_op.drop_constraint("status", type_="check")
            batch_op.create_check_constraint("status", _status_check(with_canceled, old=_OLD_STEP_STATUSES))

    _preserving_children(alter)


def upgrade() -> None:
    _alter_checks(True, upgrade=True)


def downgrade() -> None:
    # The old CHECK constraints predate 'canceled': map it back to the old terminal failure state
    # (like migration 0004 maps reason='escalation' back to 'gate') before rebuilding the tables.
    op.execute("UPDATE runs SET status = 'error' WHERE status = 'canceled'")
    op.execute("UPDATE steps SET status = 'error' WHERE status = 'canceled'")
    _alter_checks(False, upgrade=False)
