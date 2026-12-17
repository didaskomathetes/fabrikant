"""Cancel a run: columns ``runs.cancel_requested_at`` / ``runs.cancel_requested_by`` and the
``canceled`` status in the run state machine (ADR 0098).

A cancel request is a run-store transition: a human records it (``cancel_requested_at``/``by``) and the
orchestrator acts on it between steps / while it waits for an execution, then books the run as ``canceled``.

The status CHECK constraints change, so SQLite rebuilds ``runs`` and ``steps`` (batch mode). Dropping the
old tables triggers the CASCADE delete of every table referencing ``runs``/``steps`` (foreign keys are
active; the PRAGMA has no effect inside the migration transaction) — so on SQLite those rows are saved
beforehand and re-inserted afterwards (like migration 0004).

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


def _ordered_child_tables(bind) -> list[tuple[str, list[str]]]:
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
    return [(name, [c["name"] for c in insp.get_columns(name)]) for name in ordered]


def _preserving_children(alter) -> None:
    """Run ``alter`` on SQLite without losing rows cascaded by the table rebuilds."""
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        alter()
        return
    quote = bind.dialect.identifier_preparer.quote
    tables = _ordered_child_tables(bind)
    saved = {
        name: [
            dict(r._mapping)
            for r in bind.execute(
                sa.text(f"SELECT {', '.join(map(quote, cols))} FROM {quote(name)}")  # nosec B608 # reflected identifiers, quoted
            )
        ]
        for name, cols in tables
    }
    alter()
    for name, _cols in reversed(tables):
        bind.execute(sa.text(f"DELETE FROM {quote(name)}"))  # nosec B608 # reflected table, quoted
    for name, cols in tables:
        rows = saved[name]
        if not rows:
            continue
        placeholders = ", ".join(f":{c}" for c in cols)
        bind.execute(
            sa.text(
                f"INSERT INTO {quote(name)} ({', '.join(map(quote, cols))}) VALUES ({placeholders})"  # nosec B608 # reflected identifiers, quoted
            ),
            rows,
        )


def _alter_checks(with_canceled: bool, *, upgrade: bool) -> None:
    def alter() -> None:
        with op.batch_alter_table("runs") as batch_op:
            if upgrade:
                batch_op.add_column(sa.Column("cancel_requested_at", sa.Text(), nullable=True))
                batch_op.add_column(sa.Column("cancel_requested_by", sa.Text(), nullable=True))
            batch_op.drop_constraint("status", type_="check")
            batch_op.create_check_constraint("status", _status_check(with_canceled))
            if not upgrade:
                batch_op.drop_column("cancel_requested_by")
                batch_op.drop_column("cancel_requested_at")
        with op.batch_alter_table("steps") as batch_op:
            batch_op.drop_constraint("status", type_="check")
            batch_op.create_check_constraint("status", _status_check(with_canceled, old=_OLD_STEP_STATUSES))

    _preserving_children(alter)


def upgrade() -> None:
    _alter_checks(True, upgrade=True)


def downgrade() -> None:
    _alter_checks(False, upgrade=False)
