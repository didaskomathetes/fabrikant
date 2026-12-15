"""Active LLM choice in the store (ADR 0052, ADR 0034 follow-up: remaining state).

Table ``active_llm`` (at most one row, ``id = 1``: the provider and model picked in the UI). It
replaces ``state/active_llm``; :mod:`fabrikant.llm` imports the legacy file once (then renames it
aside) — no dual write.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-15
"""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "active_llm",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), server_default="", nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_active_llm_singleton")),
        sa.CheckConstraint("provider <> ''", name=op.f("ck_active_llm_provider_not_empty")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_active_llm")),
    )


def downgrade() -> None:
    op.drop_table("active_llm")
