"""Failure class ``auth`` for rejected agent credentials (issue #543).

The failure-kind CHECK constraints of ``runs``, ``steps`` and ``step_records`` gain ``auth``.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-21
"""

import sqlalchemy as sa
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

_OLD = "interrupted', 'transient', 'environment', 'outcome', 'unknown"
_NEW = "interrupted', 'transient', 'environment', 'auth', 'outcome', 'unknown"
_BACKUP_PREFIX = "_alembic_0027_"


def _check(kinds: str) -> str:
    return f"failure_kind IS NULL OR failure_kind IN ('{kinds}')"


def _ordered_child_tables(bind) -> list[str]:
    """Tables referencing ``runs`` directly or transitively, parent before child."""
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
        if not ready:
            ready = sorted(remaining)
        ordered.extend(ready)
        remaining.difference_update(ready)
    return ordered


def _preserving_children(alter) -> None:
    """Run ``alter`` on SQLite without losing rows cascaded by table rebuilds."""
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        alter()
        return
    quote = bind.dialect.identifier_preparer.quote
    tables = _ordered_child_tables(bind)
    backups = {name: f"{_BACKUP_PREFIX}{name}" for name in tables}
    for name in tables:
        backup = quote(backups[name])
        bind.execute(sa.text(f"DROP TABLE IF EXISTS temp.{backup}"))  # nosec B608
        bind.execute(sa.text(f"CREATE TEMP TABLE {backup} AS SELECT * FROM {quote(name)}"))  # nosec B608
    alter()
    for name in reversed(tables):
        bind.execute(sa.text(f"DELETE FROM {quote(name)}"))  # nosec B608
    for name in tables:
        backup = quote(backups[name])
        bind.execute(sa.text(f"INSERT INTO {quote(name)} SELECT * FROM temp.{backup}"))  # nosec B608
        bind.execute(sa.text(f"DROP TABLE temp.{backup}"))  # nosec B608


def _alter_checks(kinds: str) -> None:
    def alter() -> None:
        for table in ("runs", "steps", "step_records"):
            with op.batch_alter_table(table) as batch_op:
                batch_op.drop_constraint("failure_kind", type_="check")
                batch_op.create_check_constraint("failure_kind", _check(kinds))

    _preserving_children(alter)


def upgrade() -> None:
    _alter_checks(_NEW)


def downgrade() -> None:
    op.execute("UPDATE runs SET failure_kind = 'environment' WHERE failure_kind = 'auth'")
    op.execute("UPDATE steps SET failure_kind = 'environment' WHERE failure_kind = 'auth'")
    op.execute("UPDATE step_records SET failure_kind = 'environment' WHERE failure_kind = 'auth'")
    _alter_checks(_OLD)
