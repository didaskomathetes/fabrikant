"""CPU/memory usage of sandbox sessions: ``step_usage`` resource columns (issue #681).

All nullable; old rows and sessions without samples stay NULL = unknown, never zero.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-29
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("cpu_seconds", sa.Float()),
    ("cpu_peak_cores", sa.Float()),
    ("memory_avg_bytes", sa.Float()),
    ("memory_peak_bytes", sa.BigInteger()),
    ("memory_samples", sa.Integer()),
)


def upgrade() -> None:
    for name, type_ in _COLUMNS:
        op.add_column("step_usage", sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    for name, _type in reversed(_COLUMNS):
        op.drop_column("step_usage", name)
