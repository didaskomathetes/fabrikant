"""Per-user API tokens (ADR 0064, hosted profile; ADR 0030 deferred per-user tokens).

Table ``api_tokens`` (one row per token: owner, label, SHA-256 of the secret, creation, optional expiry, last use,
revocation). The bearer credential of a hosted MCP client; :mod:`fabrikant.api_tokens` owns it.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-16
"""

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "api_tokens",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("username", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), server_default="", nullable=False),
        sa.Column("token_hash", sa.Text(), nullable=False),
        sa.Column("user_stamp", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=True),
        sa.Column("last_used_at", sa.Text(), nullable=True),
        sa.Column("revoked_at", sa.Text(), nullable=True),
        sa.Column("revoked_by", sa.Text(), nullable=True),
        sa.CheckConstraint("id <> ''", name=op.f("ck_api_tokens_id_not_empty")),
        sa.CheckConstraint("username <> ''", name=op.f("ck_api_tokens_username_not_empty")),
        sa.CheckConstraint("token_hash <> ''", name=op.f("ck_api_tokens_token_hash_not_empty")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_tokens")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_api_tokens_token_hash")),
    )
    op.create_index("ix_api_tokens_username", "api_tokens", ["username"])


def downgrade() -> None:
    op.drop_index("ix_api_tokens_username", table_name="api_tokens")
    op.drop_table("api_tokens")
