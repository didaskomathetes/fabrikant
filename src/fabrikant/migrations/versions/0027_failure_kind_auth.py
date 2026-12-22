"""Failure class ``auth`` for rejected agent credentials (issue #543).

The failure-kind CHECK constraints of ``runs``, ``steps`` and ``step_records`` gain ``auth``.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-21
"""

from alembic import op

from fabrikant.migrations.helpers import preserving_children

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

_OLD = "interrupted', 'transient', 'environment', 'outcome', 'unknown"
_NEW = "interrupted', 'transient', 'environment', 'auth', 'outcome', 'unknown"
_BACKUP_PREFIX = "_alembic_0027_"


def _check(kinds: str) -> str:
    return f"failure_kind IS NULL OR failure_kind IN ('{kinds}')"


def _alter_checks(kinds: str) -> None:
    def alter() -> None:
        for table in ("runs", "steps", "step_records"):
            with op.batch_alter_table(table) as batch_op:
                batch_op.drop_constraint("failure_kind", type_="check")
                batch_op.create_check_constraint("failure_kind", _check(kinds))

    preserving_children(alter, backup_prefix=_BACKUP_PREFIX)


def upgrade() -> None:
    _alter_checks(_NEW)


def downgrade() -> None:
    op.execute("UPDATE runs SET failure_kind = 'environment' WHERE failure_kind = 'auth'")
    op.execute("UPDATE steps SET failure_kind = 'environment' WHERE failure_kind = 'auth'")
    op.execute("UPDATE step_records SET failure_kind = 'environment' WHERE failure_kind = 'auth'")
    _alter_checks(_OLD)
