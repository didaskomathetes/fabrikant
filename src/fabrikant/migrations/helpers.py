"""Shared helpers for Alembic revisions.

SQLite rebuilds tables in batch mode to change a CHECK constraint; dropping the old table cascades
into every table referencing ``runs``/``steps``. These helpers keep those child rows in TEMP tables
and restore them afterwards, so a revision does not need its own copy of the logic.
"""

from __future__ import annotations

from collections.abc import Callable

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection


def ordered_child_tables(bind: Connection) -> list[str]:
    """Tables referencing ``runs`` directly or transitively, parent before child."""
    inspector = sa.inspect(bind)
    names = set(inspector.get_table_names())
    refs = {
        table: {fk["referred_table"] for fk in inspector.get_foreign_keys(table) if fk["referred_table"] in names}
        for table in names
    }
    children: set[str] = set()
    pending = names - {"runs"}
    while pending:
        found = {table for table in pending if refs[table] & (children | {"runs"})}
        if not found:
            break
        children |= found
        pending -= found
    ordered: list[str] = []
    remaining = set(children)
    while remaining:
        ready = sorted(table for table in remaining if not (refs[table] & remaining))
        if not ready:  # a cycle cannot exist with row-level data; guard against a stuck loop
            ready = sorted(remaining)
        ordered.extend(ready)
        remaining.difference_update(ready)
    return ordered


def preserving_children(alter: Callable[[], None], *, backup_prefix: str) -> None:
    """Run ``alter`` on SQLite without losing rows cascaded by the table rebuilds.

    Copies child rows to TEMP tables in the database (no Python buffering) and restores them afterwards."""
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        alter()
        return
    quote = bind.dialect.identifier_preparer.quote
    tables = ordered_child_tables(bind)
    backups = {table: quote(f"{backup_prefix}{table}") for table in tables}
    for table in tables:
        backup = backups[table]
        bind.execute(sa.text(f"DROP TABLE IF EXISTS temp.{backup}"))  # nosec B608 # reflected identifier, quoted
        bind.execute(
            sa.text(f"CREATE TEMP TABLE {backup} AS SELECT * FROM {quote(table)}")  # nosec B608 # reflected identifiers, quoted
        )
    alter()
    for table in reversed(tables):
        bind.execute(sa.text(f"DELETE FROM {quote(table)}"))  # nosec B608 # reflected table, quoted
    for table in tables:
        backup = backups[table]
        bind.execute(
            sa.text(f"INSERT INTO {quote(table)} SELECT * FROM temp.{backup}")  # nosec B608 # reflected identifiers, quoted
        )
        bind.execute(sa.text(f"DROP TABLE temp.{backup}"))  # nosec B608 # reflected identifier, quoted
