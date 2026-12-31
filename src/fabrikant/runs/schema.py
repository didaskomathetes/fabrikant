"""Relational schema of the SQL run store (ADR 0034 no. 4) — SQLAlchemy Core, no ORM.

Strictly relational, no JSON columns in the core: runs, steps, usage, review results (+ findings and
acceptance criteria), verify checks, approvals (+ permissions), run variables (key/value with type) and the session log
(events, artifacts, checkpoints; ADR 0002). Status columns are restricted via ``CHECK`` to the enum values
from :mod:`fabrikant.runs.model`, child tables hang off the run via foreign key (``ON DELETE
CASCADE``).

Project memory (ADR 0079): ``memories`` holds every version of every memory as its own immutable row (scopes and
tags in child tables), ``run_memory_refs`` what each run was given (no foreign key to ``memories``: an admin's hard
delete removes the versions, the references stay).

Opaque columns: ``run_events.data`` — the foreign payload of a session-log event (e.g. tool calls of the agent
backends) as redacted JSON text, never interpreted by the store — and ``decision_requests.subject``/``context``:
their shape is owned by the request's kind module (ADR proposal 0078, decision 2), which validates them.

This module is the target definition for ``alembic`` (``target_metadata``). Every change needs
a new revision under ``fabrikant/migrations/versions``; a test compares ``upgrade head`` with
these tables.

Run liveness (ADR 0075 stage 2): ``run_leases`` holds one heartbeat row per live run — the
orchestrator's lease in the shared store, so a reaper on another host/process sees it (the
host-local file lease of :mod:`fabrikant.runs.lease` cannot). No foreign key to ``runs``: the
lease is claimed before the run record exists.

Spec snapshots (ADR 0075 stage 2): ``spec_snapshots`` holds one run's expanded spec + referenced files as
canonical JSON text (shape owned by :mod:`fabrikant.spec_snapshot`), apart from the run row so run listings
never load it.

Run artifacts (ADR 0082, the ``database`` adapter of :mod:`fabrikant.runs.artifacts`): ``run_artifact_chunks`` holds a run's
durable bytes (its checkpoint bundle) as ordered ``BLOB``/``bytea`` chunks; the run record names the store and the
commit (``runs.checkpoint_store``/``checkpoint_sha``).

Loop pause/disable state (ADR 0019, in the store since #86 step: pause states): ``loop_states`` holds at most one
row per (project, loop) — ``loop = ''`` is the project-level row — and ``loop_state_changes`` is the append-only
audit trail of every change (who, when, from, to, until). Replaces ``state/run-states.json`` and
``state/run-state-changes.jsonl``; legacy files are imported once by :mod:`fabrikant.pause`.

Branch overrides (ADR 0004, in the store since the remaining-state migration): ``branch_overrides`` holds at most
one row per project (the runtime target branch laid over the spec). Replaces ``state/branch-overrides.json``;
the legacy file is imported once by :mod:`fabrikant.branches`.

Active LLM (ADR 0052, in the store since the remaining-state migration): ``active_llm`` holds at most one row
(``id = 1``: provider + model picked in the UI). Replaces ``state/active_llm``; the legacy file is imported once
by :mod:`fabrikant.llm`.

Per-user API tokens (ADR 0064, hosted profile): ``api_tokens`` holds one row per token, owned by
:mod:`fabrikant.api_tokens` — only the SHA-256 of the secret, never the secret itself; revoked and expired tokens
stay as rows (the list shows them). No foreign key to a user table: users live in the user store (ADR 0030).

Chat sessions (#740), owned by :mod:`fabrikant.chat_sessions`: ``chat_sessions`` (one owner, one project scope),
``chat_turns`` (a user message and its answer, with the running state and its heartbeat) and ``chat_tool_calls`` (the
copilot's tool calls of a turn, size-limited). Every text column is masked before it is written.
"""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    text,
)

from .model import (
    ACTIVE_CHAT_TURNS,
    AcceptanceStatus,
    ApprovalReason,
    ApprovalStatus,
    ChatTurnStatus,
    DecisionStatus,
    FailureKind,
    MemoryStatus,
    RunStatus,
    StepStatus,
)

# Naming convention: stable constraint names (Alembic migrations, error messages in tests).
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata = MetaData(naming_convention=NAMING_CONVENTION)


class VarScope(StrEnum):
    """Origin of a run variable: ``vars`` (resume context) or ``queued_vars`` (trigger variables
    of a queued run)."""

    VARS = "vars"
    QUEUED_VARS = "queued_vars"


class VarType(StrEnum):
    """Python type of a variable value (the value itself is stored as text in ``run_vars.value``)."""

    STR = "str"
    INT = "int"
    FLOAT = "float"
    BOOL = "bool"


def in_enum(column: str, enum_cls: type[StrEnum]) -> str:
    """SQL expression ``column IN ('a', 'b', …)`` over all values of ``enum_cls`` (for ``CHECK``)."""
    values = ", ".join(f"'{e.value}'" for e in enum_cls)
    return f"{column} IN ({values})"


def _nullable_in_enum(column: str, enum_cls: type[StrEnum]) -> str:
    return f"{column} IS NULL OR {in_enum(column, enum_cls)}"


_ID_NOT_EMPTY = "id <> ''"
_FAILED_RUN = "status IN ('fail', 'error')"
_FAILED_STEP = "status IN ('fail', 'timeout', 'error')"


def _run_fk() -> ForeignKey:
    return ForeignKey("runs.id", ondelete="CASCADE")


runs = Table(
    "runs",
    metadata,
    Column("id", Text, primary_key=True),
    Column("project", Text, nullable=False),
    Column("loop", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("started", Text, nullable=False, server_default=""),
    # Normalized UTC time of ``started`` (fixed width) for date filters; NULL = unparseable.
    Column("started_utc", Text),
    Column("finished", Text),
    Column("trigger", Text),
    Column("note", Text),
    Column("note_origin", Text),
    Column("spec_hash", Text),
    Column("waiting_step", Text),
    Column("resumed", Boolean),
    Column("approval_queued", Text),
    Column("started_by", Text),
    Column("approved_by", Text),
    Column("rejected_by", Text),
    Column("error", Text),
    Column("failure_kind", Text),
    Column("retry_after", Text),
    Column("retry_blocked", Boolean),
    Column("retry_of", Text),
    Column("replay_of", Text),
    Column("push_branch", Text),
    # Durable run checkpoint (ADR 0082): the store that holds it and the commit it must carry; ''/NULL = none.
    Column("checkpoint_store", Text),
    Column("checkpoint_sha", Text),
    # Pause artifacts (ADR 0075, #141): the store that holds the workspace/agent-state artifacts and their digests.
    Column("pause_store", Text),
    Column("pause_digest", Text),
    Column("agent_state_digest", Text),
    Column("golden", Text),
    # Sandbox/runtime configuration the run executed with (JSON text: enabled, runtime, image).
    Column("sandbox", Text),
    # Resolved base sandbox image reference the run executed with (""/NULL: sandbox off or legacy record);
    # per-step image overrides are in the `sandbox` JSON's `step_images`.
    Column("sandbox_image", Text),
    Column("attempt", Integer),
    Column("trigger_key", Text),
    Column("worktree_cleanup_error", Text),
    Column("scratch_cleanup_error", Text),
    Column("state_merge_error", Text),
    # Cancel request (ADR 0098): recorded when a human asks to cancel, acted on by the orchestrator.
    Column("cancel_requested_at", Text),
    Column("cancel_requested_by", Text),
    Column("cancel_requested_note", Text),
    CheckConstraint(_ID_NOT_EMPTY, name="id_not_empty"),
    CheckConstraint("project <> ''", name="project_not_empty"),
    CheckConstraint(in_enum("status", RunStatus), name="status"),
    CheckConstraint(_nullable_in_enum("failure_kind", FailureKind), name="failure_kind"),
    # ADR 0035: only failed runs carry a failure class.
    CheckConstraint(f"failure_kind IS NULL OR {_FAILED_RUN}", name="failure_kind_only_failed"),
    CheckConstraint("attempt IS NULL OR attempt >= 0", name="attempt_non_negative"),
)
Index("ix_runs_order", runs.c.started, runs.c.project, runs.c.id)
Index("ix_runs_project_order", runs.c.project, runs.c.started, runs.c.id)
Index("ix_runs_project_loop_status", runs.c.project, runs.c.loop, runs.c.status)
Index("ix_runs_status", runs.c.status)
Index("ix_runs_started_utc", runs.c.started_utc)

steps = Table(
    "steps",
    metadata,
    Column("run_id", Text, _run_fk(), primary_key=True),
    Column("idx", Integer, primary_key=True),
    Column("name", Text, nullable=False),
    Column("type", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("duration_s", Float),
    Column("summary", Text),
    Column("output", Text),
    Column("failure_kind", Text),
    Column("timeout_reason", Text),  # deadline | idle on timeout (#675)
    Column("progress", Text),  # last progress sample of an idle timeout, JSON (#675)
    Column("retry_after", Text),
    Column("retry_blocked", Boolean),
    Column("verdict", Text),  # business outcome (migration 0003)
    CheckConstraint("idx >= 0", name="idx_non_negative"),
    CheckConstraint(in_enum("status", StepStatus), name="status"),
    CheckConstraint(_nullable_in_enum("failure_kind", FailureKind), name="failure_kind"),
    CheckConstraint(f"failure_kind IS NULL OR {_FAILED_STEP}", name="failure_kind_only_failed"),
    CheckConstraint("timeout_reason IS NULL OR timeout_reason IN ('deadline', 'idle')", name="timeout_reason"),
)


def _step_fk() -> ForeignKeyConstraint:
    return ForeignKeyConstraint(["run_id", "step_idx"], ["steps.run_id", "steps.idx"], ondelete="CASCADE")


def _usage_columns() -> list[Column]:
    """Token/cost columns of one agent session (step usage and extra step records)."""
    return [
        Column("model", Text),
        Column("provider", Text),
        Column("prompt_tokens", Integer),
        Column("completion_tokens", Integer),
        Column("total_tokens", Integer),
        Column("cost_usd", Float),
        Column("cache_read_tokens", Integer),
        Column("cache_write_tokens", Integer),
        Column("billing", Text),
    ]


_RESOURCE_COLUMNS = (
    Column("cpu_seconds", Float),
    Column("cpu_peak_cores", Float),
    Column("memory_avg_bytes", Float),
    Column("memory_peak_bytes", BigInteger),
    Column("memory_samples", Integer),
)


step_usage = Table(
    "step_usage",
    metadata,
    Column("run_id", Text, primary_key=True),
    Column("step_idx", Integer, primary_key=True),
    *_usage_columns(),
    *_RESOURCE_COLUMNS,
    _step_fk(),
)

# Extra visible executions a step produced besides its own record (ADR 0097, migration 0023), e.g. a gate's
# "test · fix 1" agent session and "test · retry 1" re-run; ordered by ``seq``, usage inline (one session each).
step_records = Table(
    "step_records",
    metadata,
    Column("run_id", Text, primary_key=True),
    Column("step_idx", Integer, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("name", Text, nullable=False),
    Column("type", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("duration_s", Float),
    Column("summary", Text),
    Column("output", Text),
    Column("failure_kind", Text),
    Column("timeout_reason", Text),  # deadline | idle on timeout (#675)
    Column("progress", Text),  # last progress sample of an idle timeout, JSON (#675)
    Column("kind", Text),  # stable extra-record kind (migration 0028)
    *_usage_columns(),
    CheckConstraint(in_enum("status", StepStatus), name="status"),
    CheckConstraint(_nullable_in_enum("failure_kind", FailureKind), name="failure_kind"),
    CheckConstraint(f"failure_kind IS NULL OR {_FAILED_STEP}", name="failure_kind_only_failed"),
    _step_fk(),
)

review_results = Table(
    "review_results",
    metadata,
    Column("run_id", Text, primary_key=True),
    Column("step_idx", Integer, primary_key=True),
    Column("verdict", Text, nullable=False),
    Column("model", Text),
    Column("summary", Text),
    Column("pr", Integer),
    Column("round", Integer),
    CheckConstraint("round IS NULL OR round >= 1", name="round_positive"),
    _step_fk(),
)

review_findings = Table(
    "review_findings",
    metadata,
    Column("run_id", Text, primary_key=True),
    Column("step_idx", Integer, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("severity", Text),
    Column("text", Text),
    Column("suggestion", Text),
    ForeignKeyConstraint(
        ["run_id", "step_idx"], ["review_results.run_id", "review_results.step_idx"], ondelete="CASCADE"
    ),
)

review_acceptance = Table(
    "review_acceptance",
    metadata,
    Column("run_id", Text, primary_key=True),
    Column("step_idx", Integer, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("criterion", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("evidence", Text),
    CheckConstraint(in_enum("status", AcceptanceStatus), name="status"),
    ForeignKeyConstraint(
        ["run_id", "step_idx"], ["review_results.run_id", "review_results.step_idx"], ondelete="CASCADE"
    ),
)

verify_checks = Table(
    "verify_checks",
    metadata,
    Column("run_id", Text, primary_key=True),
    Column("step_idx", Integer, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("name", Text, nullable=False),
    Column("ok", Boolean, nullable=False),
    Column("output", Text),
    _step_fk(),
)

approvals = Table(
    "approvals",
    metadata,
    Column("run_id", Text, _run_fk(), primary_key=True),
    # Derived state (ADR 0034 no. 2): pending | queued | approved | rejected.
    Column("status", Text, nullable=False),
    Column("reason", Text),
    Column("kind", Text),  # escalation kind when reason = escalation (ADR 0059)
    Column("step", Text),
    Column("condition", Text),
    Column("why", Text),
    Column("what", Text),
    Column("issue", Text),
    Column("pr", Text),
    Column("pr_title", Text),
    Column("tier", Integer),
    # The decision request the run waits on (ADR proposal 0078, decision 6); the request holds subject and decision.
    Column("decision_request", Text),
    CheckConstraint(in_enum("status", ApprovalStatus), name="status"),
    CheckConstraint(_nullable_in_enum("reason", ApprovalReason), name="reason"),
)

approval_permissions = Table(
    "approval_permissions",
    metadata,
    Column("run_id", Text, ForeignKey("approvals.run_id", ondelete="CASCADE"), primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("permission", Text, nullable=False),
)

run_vars = Table(
    "run_vars",
    metadata,
    Column("run_id", Text, _run_fk(), primary_key=True),
    Column("scope", Text, primary_key=True),
    Column("name", Text, primary_key=True),
    Column("type", Text, nullable=False),
    Column("value", Text, nullable=False),
    CheckConstraint(in_enum("scope", VarScope), name="scope"),
    CheckConstraint(in_enum("type", VarType), name="type"),
)

# ---------------------------------------------------------------- Session-Log (ADR 0002 → ADR 0034 no. 7)
run_events = Table(
    "run_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", Text, _run_fk(), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("ts", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("step_name", Text, nullable=False, server_default=""),
    Column("step_type", Text, nullable=False, server_default=""),
    Column("status", Text, nullable=False, server_default=""),
    # Opaque external payload (redacted JSON text), see the module doc.
    Column("data", Text, nullable=False, server_default="{}"),
    CheckConstraint("kind <> ''", name="kind_not_empty"),
)
Index("ix_run_events_run_seq", run_events.c.run_id, run_events.c.seq)

run_artifacts = Table(
    "run_artifacts",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", Text, _run_fk(), nullable=False),
    Column("step_name", Text, nullable=False, server_default=""),
    Column("kind", Text, nullable=False),
    Column("path", Text, nullable=False),
    Column("created_at", Text, nullable=False),
)
Index("ix_run_artifacts_run", run_artifacts.c.run_id)

run_checkpoints = Table(
    "run_checkpoints",
    metadata,
    Column("run_id", Text, _run_fk(), primary_key=True),
    Column("step_idx", Integer, primary_key=True),
    Column("step_name", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("data", Text, nullable=False, server_default="{}"),
)

# Child tables of a run record (without session log), in insertion order (foreign keys).
RECORD_CHILD_TABLES = (
    steps,
    step_usage,
    step_records,
    review_results,
    review_findings,
    review_acceptance,
    verify_checks,
    approvals,
    approval_permissions,
    run_vars,
)

# Named connections (ADR 0052): LLM providers and agent backends, managed in the UI.
# ``secret`` is Fernet-encrypted (API key or server password), never plaintext.
# ``auth_mode`` (ADR 0052 amendment 2026-12-24): the explicit authentication mode of a CLI connection's
# secret (``api_key`` or ``subscription``); empty = unset (existing rows stay empty in migration 0029).
# ``models`` (ADR 0052 amendment 2026-12-09): a JSON list of model entries (``id`` plus optional
# per-model pricing) served by one endpoint/credential set; ``model`` above stays the default model.
# Stored as JSON text (like ``run_events.data``) — the default store is SQLite, which has no JSONB.
connections = Table(
    "connections",
    metadata,
    Column("name", Text, primary_key=True),
    Column("kind", Text, nullable=False),
    Column("driver", Text, nullable=False, server_default=""),
    Column("endpoint", Text, nullable=False, server_default=""),
    Column("model", Text, nullable=False, server_default=""),
    Column("models", Text, nullable=False, server_default="[]"),
    Column("username", Text, nullable=False, server_default=""),
    Column("secret", Text, nullable=False, server_default=""),
    Column("auth_mode", Text, nullable=False, server_default=""),
    Column("is_default", Boolean, nullable=False, server_default="0"),
    Column("updated_at", Text, nullable=False, server_default=""),
    CheckConstraint("kind IN ('llm', 'agent')", name="kind_known"),
)

# Decision requests (ADR proposal 0078): every question to a human. ``subject`` (immutable after creation) and
# ``context`` are JSON text whose shape the kind module owns; times are ISO-8601 UTC with a fixed width, so that
# text order is time order (list order and keyset paging).
decision_requests = Table(
    "decision_requests",
    metadata,
    Column("id", Text, primary_key=True),
    Column("kind", Text, nullable=False),
    Column("project", Text),
    Column("source", Text, nullable=False),
    Column("run_id", Text),
    Column("subject", Text, nullable=False),
    Column("context", Text, nullable=False, server_default="{}"),
    Column("status", Text, nullable=False),
    Column("response", Text),
    Column("note", Text),
    Column("result", Text),
    Column("requested_by", Text, nullable=False),
    Column("decided_by", Text),
    Column("requested_at", Text, nullable=False),
    Column("decided_at", Text),
    Column("applied_at", Text),
    Column("blocks", Boolean, nullable=False, server_default="0"),
    Column("effect_started_at", Text),
    Column("effect_owner", Text),
    CheckConstraint(_ID_NOT_EMPTY, name="id_not_empty"),
    CheckConstraint("kind <> ''", name="kind_not_empty"),
    CheckConstraint(in_enum("status", DecisionStatus), name="status"),
)
Index("ix_decision_requests_status_order", decision_requests.c.status, decision_requests.c.requested_at)
Index("ix_decision_requests_order", decision_requests.c.requested_at, decision_requests.c.id)
Index("ix_decision_requests_run", decision_requests.c.run_id)


# Project memory (ADR 0079, decision 1). Every version of a memory is its own row (``id``, ``mv_…``) and never changes
# its content: a change inserts ``version + 1`` with ``supersedes_id`` naming the previous row, which becomes
# ``superseded``; an expiry sets the newest row ``expired``. ``memory_id`` (``mem_…``) names the memory across its
# versions. ``project`` NULL = a global memory. Scope bindings and tags are child rows (data, never code); the
# request that created a version is ``request_id`` (a ``memory_change`` decision request, ADR 0078).
memories = Table(
    "memories",
    metadata,
    Column("id", Text, primary_key=True),
    Column("memory_id", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("project", Text),
    Column("kind", Text, nullable=False),
    Column("title", Text, nullable=False),
    Column("body", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("valid_until", Text),
    Column("supersedes_id", Text),
    Column("content_hash", Text, nullable=False),
    Column("created_by", Text, nullable=False),
    Column("approved_by", Text, nullable=False),
    Column("request_id", Text),
    Column("source_run_id", Text),
    Column("created_at", Text, nullable=False),
    Column("expired_at", Text),
    Column("expired_by", Text),
    Column("expire_request_id", Text),
    CheckConstraint(_ID_NOT_EMPTY, name="id_not_empty"),
    CheckConstraint("memory_id <> ''", name="memory_id_not_empty"),
    CheckConstraint("kind <> ''", name="kind_not_empty"),
    CheckConstraint("title <> ''", name="title_not_empty"),
    CheckConstraint("version >= 1", name="version_positive"),
    CheckConstraint(in_enum("status", MemoryStatus), name="status"),
)
Index("ix_memories_memory_version", memories.c.memory_id, memories.c.version, unique=True)
Index("ix_memories_project_status", memories.c.project, memories.c.status)
Index("ix_memories_order", memories.c.created_at, memories.c.id)
# At most one active version per memory, enforced by the database too (a partial unique index).
Index(
    "ix_memories_one_active",
    memories.c.memory_id,
    unique=True,
    sqlite_where=memories.c.status == "active",
    postgresql_where=memories.c.status == "active",
)


def _memory_fk() -> ForeignKey:
    return ForeignKey("memories.id", ondelete="CASCADE")


memory_scopes = Table(
    "memory_scopes",
    metadata,
    Column("memory_version_id", Text, _memory_fk(), primary_key=True),
    Column("position", Integer, primary_key=True),
    Column("scope", Text, nullable=False),
    Column("value", Text, nullable=False, server_default=""),
    CheckConstraint("scope <> ''", name="scope_not_empty"),
)
Index("ix_memory_scopes_scope_value", memory_scopes.c.scope, memory_scopes.c.value)

memory_tags = Table(
    "memory_tags",
    metadata,
    Column("memory_version_id", Text, _memory_fk(), primary_key=True),
    Column("tag", Text, primary_key=True),
    CheckConstraint("tag <> ''", name="tag_not_empty"),
)
Index("ix_memory_tags_tag", memory_tags.c.tag)

# What a run was given (ADR 0079, decision 6): the memory, its version and the content hash, so a replay gets the
# same entries — or learns that an entry was deleted. Written from stage 3 (injection at run start) on.
run_memory_refs = Table(
    "run_memory_refs",
    metadata,
    Column("run_id", Text, _run_fk(), primary_key=True),
    Column("memory_id", Text, primary_key=True),
    Column("version", Integer, nullable=False),
    Column("content_hash", Text, nullable=False),
    CheckConstraint("version >= 1", name="version_positive"),
)
Index("ix_run_memory_refs_memory", run_memory_refs.c.memory_id)

# Memory gaps of a run (ADR 0095): a version a replay or golden eval should get from its frozen set but cannot (deleted,
# or sealed — sealing wins over replay). A run with a gap is not a faithful replay.
run_memory_gaps = Table(
    "run_memory_gaps",
    metadata,
    Column("run_id", Text, _run_fk(), primary_key=True),
    Column("memory_id", Text, primary_key=True),
    Column("version", Integer, nullable=False),
    Column("reason", Text, nullable=False),
    Column("noted_at", Text, nullable=False),
)

# Memory proposals of a run's agent sessions (ADR 0095): taken and scanned when the session ends, shared with later
# sessions of the run and its retry chain as unapproved data, filed as ``memory_change`` requests after the run.
run_memory_proposals = Table(
    "run_memory_proposals",
    metadata,
    Column("run_id", Text, _run_fk(), primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("step", Text, nullable=False),
    Column("proposal", Text, nullable=False),  # JSON: the agent's proposal as taken (shape-checked)
    Column("scan_verdict", Text, nullable=False),  # clean | suspicious (quarantined ones are never stored)
    Column("scan_findings", Text, nullable=False),  # JSON list of {rule, severity, snippet}
    Column("created_at", Text, nullable=False),
    Column("request_id", Text),  # the memory_change request it was filed as
    Column("filing_error", Text),  # why filing it was refused
    CheckConstraint("seq >= 0", name="seq_non_negative"),
)

# Run tokens of the memory gateway (ADR 0095): one per agent session, only the SHA-256 of the secret is stored. Valid
# until it expires or is revoked, and only while its run is running.
run_memory_tokens = Table(
    "run_memory_tokens",
    metadata,
    Column("token_hash", Text, primary_key=True),
    Column("run_id", Text, _run_fk(), nullable=False),
    Column("created_at", Text, nullable=False),
    Column("expires_at", Text, nullable=False),
    Column("revoked_at", Text),
    CheckConstraint("token_hash <> ''", name="token_hash_not_empty"),
)
Index("ix_run_memory_tokens_run", run_memory_tokens.c.run_id)

# Run liveness lease in the store (ADR 0075 stage 2, #51): one row per live run, claimed before
# the run record exists (hence no FK to ``runs``), renewed by the orchestrator's heartbeat
# (``heartbeat`` = epoch seconds of the last renewal, owner = opaque per-process token).
# A starting server/MCP process reaps a ``running`` record only when no fresh foreign row
# (and no fresh host-local file lease) exists — several processes on one database, on
# different hosts, must not fail each other's runs.
run_leases = Table(
    "run_leases",
    metadata,
    Column("run_id", Text, primary_key=True),
    Column("project", Text, nullable=False),
    Column("owner", Text, nullable=False),
    Column("heartbeat", Float, nullable=False),
    CheckConstraint("run_id <> ''", name="id_not_empty"),
    CheckConstraint("project <> ''", name="project_not_empty"),
    CheckConstraint("owner <> ''", name="owner_not_empty"),
    CheckConstraint("heartbeat > 0", name="heartbeat_positive"),
)

# Loop pause/disable state (ADR 0019; moved from state/run-states.json into the store, ADR 0034
# "remaining state follows"): one row per (project, loop); ``loop = ''`` = project-level row.
# Only non-active states are stored (``active`` = no row); ``until`` is the auto-resume time (ISO text).
loop_states = Table(
    "loop_states",
    metadata,
    Column("project", Text, primary_key=True),
    Column("loop", Text, primary_key=True),
    Column("state", Text, nullable=False),
    Column("until", Text, nullable=True),
    CheckConstraint("project <> ''", name="project_not_empty"),
    CheckConstraint("state IN ('paused', 'disabled')", name="state_valid"),
)

# Append-only audit trail of loop-state changes (was state/run-state-changes.jsonl): actor, timestamp,
# from/to state and the ``until`` that was set. ``loop`` NULL = project-level change.
loop_state_changes = Table(
    "loop_state_changes",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("ts", Text, nullable=False),
    Column("actor", Text, nullable=False),
    Column("project", Text, nullable=False),
    Column("loop", Text, nullable=True),
    Column("from_state", Text, nullable=False),
    Column("to_state", Text, nullable=False),
    Column("until", Text, nullable=True),
    CheckConstraint("project <> ''", name="project_not_empty"),
    CheckConstraint("from_state IN ('active', 'paused', 'disabled')", name="from_state_valid"),
    CheckConstraint("to_state IN ('active', 'paused', 'disabled')", name="to_state_valid"),
)

# Branch overrides (ADR 0004; moved from state/branch-overrides.json into the store): one row per project,
# the runtime target branch laid over the spec default at load time. No row = spec default applies.
branch_overrides = Table(
    "branch_overrides",
    metadata,
    Column("project", Text, primary_key=True),
    Column("branch", Text, nullable=False),
    CheckConstraint("project <> ''", name="project_not_empty"),
    CheckConstraint("branch <> ''", name="branch_not_empty"),
)

#: Primary key of the single ``active_llm`` row.
ACTIVE_LLM_ROW_ID = 1

# Active LLM choice (ADR 0052; moved from state/active_llm into the store): at most one row, the provider and
# model picked at runtime (``model = ''`` = the provider's default). No row = the configured default applies.
active_llm = Table(
    "active_llm",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("provider", Text, nullable=False),
    Column("model", Text, nullable=False, server_default=""),
    CheckConstraint(f"id = {ACTIVE_LLM_ROW_ID}", name="singleton"),
    CheckConstraint("provider <> ''", name="provider_not_empty"),
)

# Spec snapshot per run (ADR 0075 stage 2): the run's expanded spec + referenced files as canonical JSON
# text (shape owned by fabrikant.spec_snapshot), stored apart from the run row so that listing runs (the
# scheduler reads them constantly) never loads it; the orchestrator job and a resume read it by run id.
spec_snapshots = Table(
    "spec_snapshots",
    metadata,
    Column("run_id", Text, ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True),
    Column("data", Text, nullable=False),
)

run_artifact_chunks = Table(
    "run_artifact_chunks",
    metadata,
    Column("run_id", Text, _run_fk(), primary_key=True),
    Column("kind", Text, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("data", LargeBinary, nullable=False),
    CheckConstraint("kind <> ''", name="kind_not_empty"),
    CheckConstraint("seq >= 0", name="seq_non_negative"),
)

# Branch-scoped artifacts (issue #1128): the latest artifact per (project, branch, kind), not tied to one run
# record. ``created_at`` is the producing run's start time (ISO UTC): a later producer wins over an earlier one, and
# an entry older than the retention limit is dropped on read.
branch_artifacts = Table(
    "run_artifact_branch_chunks",
    metadata,
    Column("project", Text, primary_key=True),
    Column("branch", Text, primary_key=True),
    Column("kind", Text, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("created_at", Text, nullable=False),
    Column("data", LargeBinary, nullable=False),
    CheckConstraint("project <> ''", name="project_not_empty"),
    CheckConstraint("branch <> ''", name="branch_not_empty"),
    CheckConstraint("kind <> ''", name="kind_not_empty"),
    CheckConstraint("seq >= 0", name="seq_non_negative"),
)

# Run log in the store (ADR 0083, amending ADR 0034 decision 7; the ``database`` adapter of
# :mod:`fabrikant.runs.log`): a run's raw log as ordered, coalesced ``BLOB``/``bytea`` chunks, each with its
# byte ``start_offset`` so a read from an offset starts at the containing chunk. ``run_log_heads`` is the
# append serialisation point (next chunk sequence + total byte size, locked in the append transaction) so
# concurrent appends from the orchestrator and the server cannot interleave or reuse a sequence. No foreign
# key to ``runs``: a log line can be appended before the run record exists (queued placeholder, rejection).
run_log_heads = Table(
    "run_log_heads",
    metadata,
    Column("run_id", Text, primary_key=True),
    Column("project", Text, nullable=False),
    Column("next_seq", Integer, nullable=False),
    Column("size", Integer, nullable=False),
    CheckConstraint("run_id <> ''", name="id_not_empty"),
    CheckConstraint("project <> ''", name="project_not_empty"),
    CheckConstraint("next_seq >= 0", name="next_seq_non_negative"),
    CheckConstraint("size >= 0", name="size_non_negative"),
)

run_log_chunks = Table(
    "run_log_chunks",
    metadata,
    Column("run_id", Text, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("start_offset", Integer, nullable=False),
    Column("data", LargeBinary, nullable=False),
    CheckConstraint("seq >= 0", name="seq_non_negative"),
    CheckConstraint("start_offset >= 0", name="start_offset_non_negative"),
)
Index("ix_run_log_heads_project", run_log_heads.c.project)

# Per-user API tokens (ADR 0064, hosted profile; fabrikant.api_tokens): the bearer credential of a hosted MCP
# client. ``token_hash`` is the SHA-256 of the secret (the secret is shown once and never stored). Timestamps are
# ISO 8601 UTC text, like the other tables; ``expires_at``/``revoked_at`` empty = never expires / not revoked.
api_tokens = Table(
    "api_tokens",
    metadata,
    Column("id", Text, primary_key=True),
    Column("username", Text, nullable=False),
    Column("name", Text, nullable=False, server_default=""),
    Column("token_hash", Text, nullable=False, unique=True),
    Column("user_stamp", Text, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("created_by", Text, nullable=False),
    Column("expires_at", Text, nullable=True),
    Column("last_used_at", Text, nullable=True),
    Column("revoked_at", Text, nullable=True),
    Column("revoked_by", Text, nullable=True),
    CheckConstraint(_ID_NOT_EMPTY, name="id_not_empty"),
    CheckConstraint("username <> ''", name="username_not_empty"),
    CheckConstraint("token_hash <> ''", name="token_hash_not_empty"),
)
Index("ix_api_tokens_username", api_tokens.c.username)

# Chat sessions (#740). ``owner`` is the namespaced caller (``user:ada``, ``oidc:<issuer>|<sub>``), ``project`` '' =
# no project scope; times are fixed-width ISO-8601 UTC, so text order is time order.
chat_sessions = Table(
    "chat_sessions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("owner", Text, nullable=False),
    Column("project", Text, nullable=False, server_default=""),
    Column("title", Text, nullable=False, server_default=""),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    CheckConstraint(_ID_NOT_EMPTY, name="id_not_empty"),
    CheckConstraint("owner <> ''", name="owner_not_empty"),
)
Index("ix_chat_sessions_owner_order", chat_sessions.c.owner, chat_sessions.c.updated_at, chat_sessions.c.id)

chat_turns = Table(
    "chat_turns",
    metadata,
    Column("id", Text, primary_key=True),
    Column("session_id", Text, ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("req_id", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("command", Boolean, nullable=False, server_default="0"),
    Column("message", Text, nullable=False),
    Column("answer", Text),
    Column("heartbeat", Float, nullable=False),
    Column("started_at", Text, nullable=False),
    Column("finished_at", Text),
    CheckConstraint(_ID_NOT_EMPTY, name="id_not_empty"),
    CheckConstraint(in_enum("status", ChatTurnStatus), name="status"),
    UniqueConstraint("session_id", "seq"),
)
Index("ix_chat_turns_req", chat_turns.c.req_id)
# One turn at a time per session, also between server replicas.
_ACTIVE_TURN = text("status IN (" + ", ".join(f"'{s.value}'" for s in ACTIVE_CHAT_TURNS) + ")")
Index(
    "uq_chat_turns_active",
    chat_turns.c.session_id,
    unique=True,
    sqlite_where=_ACTIVE_TURN,
    postgresql_where=_ACTIVE_TURN,
)

chat_tool_calls = Table(
    "chat_tool_calls",
    metadata,
    Column("turn_id", Text, ForeignKey("chat_turns.id", ondelete="CASCADE"), primary_key=True),
    Column("seq", Integer, primary_key=True, autoincrement=False),
    Column("tool", Text, nullable=False),
    Column("arguments", Text, nullable=False),
    Column("result", Text, nullable=False),
    Column("error", Boolean, nullable=False, server_default="0"),
    Column("called_at", Text, nullable=False),
)
