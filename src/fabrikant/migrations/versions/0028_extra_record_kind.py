"""Stable machine-readable kind for extra step records (ADR 0097, #682).

Adds ``step_records.kind`` (e.g. ``fix``, ``retry``, ``review_round``, ``check``) so derived
metrics classify stored records without matching localized names. Existing rows with English names
are backfilled once here; unmatched and German-named legacy rows stay NULL and are not counted.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-23
"""

from __future__ import annotations

import re

import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None

# English stored names written by earlier versions. These pattern literals live only in this migration.
_RECORD_KINDS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("fix", "agent", re.compile(r".+ · fix [0-9]+")),
    ("retry", "shell", re.compile(r".+ · retry [0-9]+")),
    ("review_round", "agent", re.compile(r".+ · round [0-9]+")),
    ("check", "shell", re.compile(r".+ · check [0-9]+")),
)


def _kind_for(record_type: str, name: str) -> str | None:
    """Backfilled kind of an extra record from its type and stored English name, or None."""
    for kind, expected_type, pattern in _RECORD_KINDS:
        if record_type == expected_type and pattern.fullmatch(name):
            return kind
    return None


def upgrade() -> None:
    op.add_column("step_records", sa.Column("kind", sa.Text(), nullable=True))
    bind = op.get_bind()
    rows = (
        bind.execute(sa.text("SELECT run_id, step_idx, seq, name, type FROM step_records WHERE kind IS NULL"))
        .mappings()
        .all()
    )
    for row in rows:
        kind = _kind_for(str(row["type"] or ""), str(row["name"] or ""))
        if kind is None:
            continue
        bind.execute(
            sa.text(
                "UPDATE step_records SET kind = :kind"
                " WHERE run_id = :run_id AND step_idx = :step_idx AND seq = :seq AND kind IS NULL"
            ),
            {
                "kind": kind,
                "run_id": row["run_id"],
                "step_idx": row["step_idx"],
                "seq": row["seq"],
            },
        )


def downgrade() -> None:
    op.drop_column("step_records", "kind")
