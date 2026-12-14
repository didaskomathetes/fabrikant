"""Project memory (ADR 0079, stage 1): tables ``memories``, ``memory_scopes``, ``memory_tags`` and ``run_memory_refs``.

Every version of a memory is its own immutable row; ``memory_id`` names the memory across versions, ``supersedes_id``
the previous version's row; a partial unique index allows one ``active`` version per memory. Scope bindings and tags
are child rows of a version (removed with it). ``run_memory_refs``
has no foreign key to ``memories``: a run's references are a record of what it was given, kept as written.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-08
"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

_STATUSES = "'active', 'superseded', 'expired'"


def upgrade() -> None:
    op.create_table(
        "memories",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("memory_id", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("project", sa.Text(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("valid_until", sa.Text(), nullable=True),
        sa.Column("supersedes_id", sa.Text(), nullable=True),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("approved_by", sa.Text(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=True),
        sa.Column("source_run_id", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("expired_at", sa.Text(), nullable=True),
        sa.Column("expired_by", sa.Text(), nullable=True),
        sa.Column("expire_request_id", sa.Text(), nullable=True),
        sa.CheckConstraint("id <> ''", name=op.f("ck_memories_id_not_empty")),
        sa.CheckConstraint("memory_id <> ''", name=op.f("ck_memories_memory_id_not_empty")),
        sa.CheckConstraint("kind <> ''", name=op.f("ck_memories_kind_not_empty")),
        sa.CheckConstraint("title <> ''", name=op.f("ck_memories_title_not_empty")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_memories_version_positive")),
        sa.CheckConstraint(f"status IN ({_STATUSES})", name=op.f("ck_memories_status")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memories")),
    )
    op.create_index("ix_memories_memory_version", "memories", ["memory_id", "version"], unique=True)
    op.create_index("ix_memories_project_status", "memories", ["project", "status"])
    op.create_index("ix_memories_order", "memories", ["created_at", "id"])
    active = sa.text("status = 'active'")
    op.create_index(
        "ix_memories_one_active",
        "memories",
        ["memory_id"],
        unique=True,
        sqlite_where=active,
        postgresql_where=active,
    )
    op.create_table(
        "memory_scopes",
        sa.Column("memory_version_id", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), server_default="", nullable=False),
        sa.CheckConstraint("scope <> ''", name=op.f("ck_memory_scopes_scope_not_empty")),
        sa.ForeignKeyConstraint(
            ["memory_version_id"],
            ["memories.id"],
            name=op.f("fk_memory_scopes_memory_version_id_memories"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("memory_version_id", "position", name=op.f("pk_memory_scopes")),
    )
    op.create_index("ix_memory_scopes_scope_value", "memory_scopes", ["scope", "value"])
    op.create_table(
        "memory_tags",
        sa.Column("memory_version_id", sa.Text(), nullable=False),
        sa.Column("tag", sa.Text(), nullable=False),
        sa.CheckConstraint("tag <> ''", name=op.f("ck_memory_tags_tag_not_empty")),
        sa.ForeignKeyConstraint(
            ["memory_version_id"],
            ["memories.id"],
            name=op.f("fk_memory_tags_memory_version_id_memories"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("memory_version_id", "tag", name=op.f("pk_memory_tags")),
    )
    op.create_index("ix_memory_tags_tag", "memory_tags", ["tag"])
    op.create_table(
        "run_memory_refs",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("memory_id", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.CheckConstraint("version >= 1", name=op.f("ck_run_memory_refs_version_positive")),
        sa.ForeignKeyConstraint(
            ["run_id"], ["runs.id"], name=op.f("fk_run_memory_refs_run_id_runs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("run_id", "memory_id", name=op.f("pk_run_memory_refs")),
    )
    op.create_index("ix_run_memory_refs_memory", "run_memory_refs", ["memory_id"])


def downgrade() -> None:
    op.drop_index("ix_run_memory_refs_memory", table_name="run_memory_refs")
    op.drop_table("run_memory_refs")
    op.drop_index("ix_memory_tags_tag", table_name="memory_tags")
    op.drop_table("memory_tags")
    op.drop_index("ix_memory_scopes_scope_value", table_name="memory_scopes")
    op.drop_table("memory_scopes")
    op.drop_index("ix_memories_one_active", table_name="memories")
    op.drop_index("ix_memories_order", table_name="memories")
    op.drop_index("ix_memories_project_status", table_name="memories")
    op.drop_index("ix_memories_memory_version", table_name="memories")
    op.drop_table("memories")
