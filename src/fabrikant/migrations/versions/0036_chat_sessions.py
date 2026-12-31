"""Stored chat sessions (#740).

Tables ``chat_sessions`` (one owner and project scope each), ``chat_turns`` (a user message and its answer, with the
running state) and ``chat_tool_calls`` (the copilot's tool calls of a turn); :mod:`fabrikant.chat_sessions` owns them.

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None

_ACTIVE_TURN = sa.text("status IN ('queued', 'running')")


def upgrade() -> None:
    op.create_table(
        "chat_sessions",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("project", sa.Text(), server_default="", nullable=False),
        sa.Column("title", sa.Text(), server_default="", nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("id <> ''", name=op.f("ck_chat_sessions_id_not_empty")),
        sa.CheckConstraint("owner <> ''", name=op.f("ck_chat_sessions_owner_not_empty")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chat_sessions")),
    )
    op.create_index("ix_chat_sessions_owner_order", "chat_sessions", ["owner", "updated_at", "id"])
    op.create_table(
        "chat_turns",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("req_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("command", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=True),
        sa.Column("heartbeat", sa.Float(), nullable=False),
        sa.Column("started_at", sa.Text(), nullable=False),
        sa.Column("finished_at", sa.Text(), nullable=True),
        sa.CheckConstraint("id <> ''", name=op.f("ck_chat_turns_id_not_empty")),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'done', 'failed', 'cancelled')", name=op.f("ck_chat_turns_status")
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["chat_sessions.id"],
            name=op.f("fk_chat_turns_session_id_chat_sessions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chat_turns")),
        sa.UniqueConstraint("session_id", "seq", name=op.f("uq_chat_turns_session_id_seq")),
    )
    op.create_index("ix_chat_turns_req", "chat_turns", ["req_id"])
    op.create_index(
        "uq_chat_turns_active",
        "chat_turns",
        ["session_id"],
        unique=True,
        sqlite_where=_ACTIVE_TURN,
        postgresql_where=_ACTIVE_TURN,
    )
    op.create_table(
        "chat_tool_calls",
        sa.Column("turn_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("tool", sa.Text(), nullable=False),
        sa.Column("arguments", sa.Text(), nullable=False),
        sa.Column("result", sa.Text(), nullable=False),
        sa.Column("error", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("called_at", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["turn_id"],
            ["chat_turns.id"],
            name=op.f("fk_chat_tool_calls_turn_id_chat_turns"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("turn_id", "seq", name=op.f("pk_chat_tool_calls")),
    )


def downgrade() -> None:
    op.drop_table("chat_tool_calls")
    op.drop_index("uq_chat_turns_active", table_name="chat_turns")
    op.drop_index("ix_chat_turns_req", table_name="chat_turns")
    op.drop_table("chat_turns")
    op.drop_index("ix_chat_sessions_owner_order", table_name="chat_sessions")
    op.drop_table("chat_sessions")
