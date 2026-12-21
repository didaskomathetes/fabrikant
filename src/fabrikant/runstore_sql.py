"""SQL run store (ADR 0034, step 3): SQLAlchemy Core on the schema from :mod:`fabrikant.runschema`.

Same operations and preconditions as :class:`~fabrikant.runstore.BaseRunStore` defines;
every write operation is a DB transaction: read run row exclusively (SQLite: ``BEGIN IMMEDIATE``,
otherwise ``SELECT … FOR UPDATE``) → check precondition → update run row and replace its child
rows. The session log (``run_events``, ``run_checkpoints``, ``run_artifacts``) lives in the same table
space (:class:`SqlSessionLog`).

Record ↔ rows (:func:`encode_record`, :func:`decode_record`): the store accepts the engine's run records
(``dict``) strictly — an unknown field or a wrong type raises
:class:`InvalidRecordError` instead of being silently lost; status, mandatory fields and foreign keys
are additionally checked by the DB (``CHECK``/``NOT NULL``/``FOREIGN KEY``). Deviations from the JSON format:

- ``None`` and missing fields are equivalent (``NULL``); when read, the field is missing. Exceptions:
  ``started`` (``""``), ``steps`` (``[]``) and ``started_by``/``approved_by``/``rejected_by`` (``None``)
  are always present.
- ``review.findings`` is always present on read, an empty ``review.acceptance`` is dropped.
- ``steps_output`` (legacy) is discarded. Review findings and verify checks keep only the
  model fields (``severity``/``text``/``suggestion`` or ``name``/``ok``/``output``) — they are
  foreign payloads (LLM).
- ``review.pr`` as a numeric string becomes a number; empty lists (``verify``, ``acceptance``, ``permissions``) and
  empty variable dicts are dropped.

SQLite: WAL, ``busy_timeout`` and foreign keys are set per connection; ``lower()`` is
replaced by Python's ``str.lower`` (Unicode, like the reference search in :mod:`fabrikant.runquery`).
"""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import (
    ColumnElement,
    Connection,
    Engine,
    Table,
    and_,
    create_engine,
    delete,
    event,
    exists,
    func,
    insert,
    inspect,
    literal,
    not_,
    or_,
    select,
    text,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.pool import StaticPool

from . import config
from .i18n import t as _t
from .observability import redact_run_record
from .runmodel import APPROVAL_QUEUED_VIEW, FAILED_RUN_STATUSES, FailureKind, Run, RunStatus
from .runquery import UTC_SORT_FORMAT, RunQuery, utc_sort_text
from .runschema import (
    ACTIVE_LLM_ROW_ID,
    RECORD_CHILD_TABLES,
    VarScope,
    VarType,
    active_llm,
    approval_permissions,
    approvals,
    branch_overrides,
    loop_state_changes,
    loop_states,
    review_acceptance,
    review_findings,
    review_results,
    run_artifact_chunks,
    run_artifacts,
    run_checkpoints,
    run_events,
    run_leases,
    run_log_chunks,
    run_log_heads,
    run_vars,
    runs,
    spec_snapshots,
    step_records,
    step_usage,
    steps,
    verify_checks,
)
from .runstore import (
    ActiveLlm,
    BaseRunStore,
    LoadFailure,
    LoadReport,
    LoopState,
    LoopStateChange,
    Mutation,
    PreconditionError,
    RecordError,
    ResumedState,
    RunStoreError,
    _approval_status,
    _check_ids,
    parse_run,
    valid_project,
    valid_run_id,
)
from .steprecords import EXTRA_RECORDS_KEY

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_WRITE_OPTION = "fabrikant_write"  # execution option: begin the transaction as a write transaction


class InvalidRecordError(RunStoreError):
    """The record cannot be mapped into the relational schema (unknown field, wrong type,
    DB constraint violated). Nothing is written."""


class RunLogTooLargeError(RunStoreError):
    """An append would grow the run log beyond the cap checked under the head lock (ADR 0083).

    Carries the would-be ``size`` and the ``limit`` so the run-log port can report them (and translate
    to its own :class:`~fabrikant.runlog.RunLogTooLarge`). Nothing of the append lands."""

    def __init__(self, size: int, limit: int):
        super().__init__(f"run log would grow to {size} bytes, above the limit of {limit} bytes")
        self.size = size
        self.limit = limit


# ---------------------------------------------------------------- Record → rows
_TEXT, _OPT_TEXT, _BOOL, _INT, _NUM = "text", "opt_text", "bool", "int", "num"

# Scalar run fields → column type (column name = field name). id/project/status come from the operation.
_RUN_FIELDS: Mapping[str, str] = {
    "loop": _TEXT,
    "status": _TEXT,
    "started": _TEXT,
    "finished": _TEXT,
    "trigger": _TEXT,
    "note": _TEXT,
    "spec_hash": _TEXT,
    "waiting_step": _TEXT,
    "resumed": _BOOL,
    "approval_queued": _TEXT,
    "started_by": _OPT_TEXT,
    "approved_by": _OPT_TEXT,
    "rejected_by": _OPT_TEXT,
    "error": _TEXT,
    "failure_kind": _TEXT,
    "retry_after": _TEXT,
    "retry_of": _TEXT,
    "replay_of": _TEXT,
    "push_branch": _TEXT,
    "checkpoint_store": _TEXT,
    "checkpoint_sha": _TEXT,
    "pause_store": _TEXT,
    "pause_digest": _TEXT,
    "agent_state_digest": _TEXT,
    "golden": _TEXT,
    "attempt": _INT,
    "trigger_key": _TEXT,
    "worktree_cleanup_error": _TEXT,
    "scratch_cleanup_error": _TEXT,
    "state_merge_error": _TEXT,
    "cancel_requested_at": _TEXT,
    "cancel_requested_by": _OPT_TEXT,
    "cancel_requested_note": _OPT_TEXT,
}
_RUN_NESTED = ("steps", "approval", *VarScope)
_RUN_JSON = ("sandbox",)  # opaque JSON text columns decoded at the boundary
_RUN_IGNORED = frozenset({"id", "project", "steps_output"})
_ALWAYS_PRESENT = ("started_by", "approved_by", "rejected_by")  # read also as None

_STEP_FIELDS: Mapping[str, str] = {
    "name": _TEXT,
    "type": _TEXT,
    "status": _TEXT,
    "duration_s": _NUM,
    "summary": _TEXT,
    "output": _TEXT,
    "failure_kind": _TEXT,
    "retry_after": _TEXT,
    "verdict": _TEXT,
}
_STEP_NESTED = ("usage", "review", "verify", EXTRA_RECORDS_KEY)
# Columns of an extra step record (ADR 0097): its own scalar fields; usage is stored inline in the same row.
_EXTRA_RECORD_FIELDS: Mapping[str, str] = {
    k: _STEP_FIELDS[k] for k in ("name", "type", "status", "duration_s", "summary", "output", "failure_kind")
}

_USAGE_FIELDS: Mapping[str, str] = {
    "model": _TEXT,
    "provider": _TEXT,
    "prompt_tokens": _INT,
    "completion_tokens": _INT,
    "total_tokens": _INT,
    "cost_usd": _NUM,
    "cache_read_tokens": _INT,
    "cache_write_tokens": _INT,
    "billing": _TEXT,
}
_REVIEW_FIELDS: Mapping[str, str] = {"verdict": _TEXT, "model": _TEXT, "summary": _TEXT, "round": _INT}
_FINDING_FIELDS = ("severity", "text", "suggestion")  # model fields of a finding (rest: foreign LLM fields)
_ACCEPTANCE_FIELDS: Mapping[str, str] = {"criterion": _TEXT, "status": _TEXT, "evidence": _TEXT}
_REVIEW_NESTED = ("pr", "findings", "acceptance")
_APPROVAL_FIELDS: Mapping[str, str] = {
    "reason": _TEXT,
    "kind": _TEXT,
    "step": _TEXT,
    "condition": _TEXT,
    "why": _TEXT,
    "what": _TEXT,
    "issue": _TEXT,
    "pr": _TEXT,
    "pr_title": _TEXT,
    "tier": _INT,
    "decision_request": _TEXT,
}

_TYPE_CHECKS: Mapping[str, Callable[[Any], bool]] = {
    _TEXT: lambda v: isinstance(v, str),
    _OPT_TEXT: lambda v: isinstance(v, str),
    _BOOL: lambda v: isinstance(v, bool),
    _INT: lambda v: isinstance(v, int) and not isinstance(v, bool),
    _NUM: lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
}

_VAR_TYPES: Mapping[type, VarType] = {bool: VarType.BOOL, int: VarType.INT, float: VarType.FLOAT, str: VarType.STR}


def _scalar_columns(data: Mapping[str, Any], spec: Mapping[str, str], where: str) -> dict[str, Any]:
    """Take over scalar fields per ``spec`` type-checked (``None`` = NULL)."""
    out: dict[str, Any] = {}
    for name, kind in spec.items():
        value = data.get(name)
        if value is not None and not _TYPE_CHECKS[kind](value):
            raise InvalidRecordError(
                _t("runstore_sql.expected_is", where=where, name=name, kind=kind, v4=type(value).__name__)
            )
        out[name] = float(value) if kind == _NUM and value is not None else value
    return out


def _reject_unknown(data: Mapping[str, Any], known: Sequence[str] | frozenset[str], where: str) -> None:
    unknown = sorted(set(data) - set(known))
    if unknown:
        raise InvalidRecordError(f"{where}: unknown fields {', '.join(unknown)}")


def _as_mapping(value: Any, where: str) -> Mapping[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise InvalidRecordError(_t("runstore_sql.object_expected_is", where=where, v2=type(value).__name__))
    return value


def _as_list(value: Any, where: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise InvalidRecordError(_t("runstore_sql.list_expected_is", where=where, v2=type(value).__name__))
    return value


def _pr_number(value: Any, where: str) -> int | None:
    if value is None or (isinstance(value, int) and not isinstance(value, bool)):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    raise InvalidRecordError(_t("runstore_sql.pr_pr_number_expected_is", where=where, value=value))


def _encode_var(value: Any, where: str) -> tuple[VarType, str]:
    var_type = _VAR_TYPES.get(type(value))
    if var_type is None:
        raise InvalidRecordError(_t("runstore_sql.scalar_value_expected_is", where=where, v2=type(value).__name__))
    if var_type is VarType.BOOL:
        return var_type, "true" if value else "false"
    return var_type, value if var_type is VarType.STR else repr(value)


def _decode_var(var_type: str, value: str) -> str | int | float | bool:
    if var_type == VarType.BOOL:
        return value == "true"
    if var_type == VarType.INT:
        return int(value)
    if var_type == VarType.FLOAT:
        return float(value)
    return value


@dataclass
class RecordRows:
    """A run record as rows per table (run row + child rows in insertion order)."""

    run: dict[str, Any]
    children: dict[Table, list[dict[str, Any]]] = field(default_factory=lambda: {t: [] for t in RECORD_CHILD_TABLES})


def _encode_review(rows: RecordRows, key: Mapping[str, Any], review: Mapping[str, Any], where: str) -> None:
    """``review`` of a step → result row plus finding and acceptance rows."""
    _reject_unknown(review, (*_REVIEW_FIELDS, *_REVIEW_NESTED), where)
    cols = _scalar_columns(review, _REVIEW_FIELDS, where)
    rows.children[review_results].append({**key, **cols, "pr": _pr_number(review.get("pr"), where)})
    for seq, finding in enumerate(_as_list(review.get("findings"), f"{where}.findings")):
        f = finding if isinstance(finding, Mapping) else {"text": finding}
        rows.children[review_findings].append(
            {**key, "seq": seq} | {k: None if f.get(k) is None else str(f[k]) for k in _FINDING_FIELDS}
        )
    for seq, entry in enumerate(_as_list(review.get("acceptance"), f"{where}.acceptance")):
        at = f"{where}.acceptance[{seq}]"
        check = _as_mapping(entry, at) or {}
        _reject_unknown(check, tuple(_ACCEPTANCE_FIELDS), at)
        rows.children[review_acceptance].append({**key, "seq": seq, **_scalar_columns(check, _ACCEPTANCE_FIELDS, at)})


def _encode_step(rows: RecordRows, run_id: str, idx: int, step: Any) -> None:
    where = f"steps[{idx}]"
    data = _as_mapping(step, where)
    if data is None:
        raise InvalidRecordError(_t("runstore_sql.object_expected_is_none", where=where))
    _reject_unknown(data, (*_STEP_FIELDS, *_STEP_NESTED), where)
    key = {"run_id": run_id, "step_idx": idx}
    rows.children[steps].append({"run_id": run_id, "idx": idx, **_scalar_columns(data, _STEP_FIELDS, where)})
    usage = _as_mapping(data.get("usage"), f"{where}.usage")
    if usage is not None:
        _reject_unknown(usage, tuple(_USAGE_FIELDS), f"{where}.usage")
        rows.children[step_usage].append({**key, **_scalar_columns(usage, _USAGE_FIELDS, f"{where}.usage")})
    review = _as_mapping(data.get("review"), f"{where}.review")
    if review is not None:
        _encode_review(rows, key, review, f"{where}.review")
    for seq, check in enumerate(_as_list(data.get("verify"), f"{where}.verify")):
        c = _as_mapping(check, f"{where}.verify[{seq}]") or {}
        output = c.get("output")
        rows.children[verify_checks].append(
            {**key, "seq": seq, "name": c.get("name"), "ok": bool(c.get("ok")), "output": output and str(output)}
        )
    for seq, extra in enumerate(_as_list(data.get(EXTRA_RECORDS_KEY), f"{where}.{EXTRA_RECORDS_KEY}")):
        _encode_extra_record(rows, {**key, "seq": seq}, extra, f"{where}.{EXTRA_RECORDS_KEY}[{seq}]")


def _encode_extra_record(rows: RecordRows, key: Mapping[str, Any], extra: Any, where: str) -> None:
    """An extra visible step record (ADR 0097) → one ``step_records`` row, its usage inline."""
    data = _as_mapping(extra, where)
    if data is None:
        raise InvalidRecordError(_t("runstore_sql.object_expected_is_none", where=where))
    _reject_unknown(data, (*_EXTRA_RECORD_FIELDS, "usage"), where)
    usage = _as_mapping(data.get("usage"), f"{where}.usage") or {}
    _reject_unknown(usage, tuple(_USAGE_FIELDS), f"{where}.usage")
    rows.children[step_records].append(
        {
            **key,
            **_scalar_columns(data, _EXTRA_RECORD_FIELDS, where),
            **_scalar_columns(usage, _USAGE_FIELDS, f"{where}.usage"),
        }
    )


def _encode_sandbox(sandbox: Any) -> str | None:
    """Serialized ``run.sandbox`` JSON column, or ``None`` when not recorded."""
    if sandbox is None:
        return None
    if not isinstance(sandbox, Mapping):
        raise InvalidRecordError(f"run.sandbox: object expected, got {type(sandbox).__name__}")
    return json.dumps(dict(sandbox), sort_keys=True, separators=(",", ":"))


def _encode_approval(rows: RecordRows, run_id: str, record: Mapping[str, Any]) -> None:
    """The run's optional approval block, its status and permissions → child rows."""
    approval = _as_mapping(record.get("approval"), "approval")
    if approval is None:
        return
    _reject_unknown(approval, (*_APPROVAL_FIELDS, "permissions"), "approval")
    status = _approval_status(_run_status(record), record)
    rows.children[approvals].append(
        {"run_id": run_id, "status": status.value, **_scalar_columns(approval, _APPROVAL_FIELDS, "approval")}
    )
    for seq, perm in enumerate(_as_list(approval.get("permissions"), "approval.permissions")):
        if not isinstance(perm, str):
            raise InvalidRecordError(
                _t("runstore_sql.approval_permissions_text_expected_is", seq=seq, v2=type(perm).__name__)
            )
        rows.children[approval_permissions].append({"run_id": run_id, "seq": seq, "permission": perm})


def _encode_vars(rows: RecordRows, run_id: str, record: Mapping[str, Any]) -> None:
    """Run variables of every scope → ``run_vars`` child rows."""
    for scope in VarScope:
        variables = _as_mapping(record.get(scope.value), scope.value) or {}
        for name, value in variables.items():
            var_type, text = _encode_var(value, f"{scope.value}.{name}")
            rows.children[run_vars].append(
                {"run_id": run_id, "scope": scope.value, "name": name, "type": var_type.value, "value": text}
            )


def encode_record(record: Mapping[str, Any], project: str, run_id: str) -> RecordRows:
    """Run record → :class:`RecordRows`; :class:`InvalidRecordError` on unknown fields/wrong types.

    ``project``/``run_id`` come from the operation (storage location); a deviating ``id`` in the record is rejected."""
    if record.get("id") not in (None, run_id):
        raise InvalidRecordError(f"record id {record.get('id')!r} ≠ run id {run_id!r}")
    _reject_unknown(record, (*_RUN_FIELDS, *_RUN_NESTED, *_RUN_JSON, *_RUN_IGNORED), "run")
    cols = _scalar_columns(record, _RUN_FIELDS, "run")
    cols["sandbox"] = _encode_sandbox(record.get("sandbox"))
    cols["started"] = cols["started"] or ""
    cols["started_utc"] = utc_sort_text(cols["started"])
    rows = RecordRows({"id": run_id, "project": project, **cols})
    for idx, step in enumerate(_as_list(record.get("steps"), "steps")):
        _encode_step(rows, run_id, idx, step)
    _encode_approval(rows, run_id, record)
    _encode_vars(rows, run_id, record)
    return rows


def _run_status(record: Mapping[str, Any]) -> RunStatus:
    status = record.get("status")
    try:
        return RunStatus(str(status))
    except ValueError:
        raise InvalidRecordError(f"run.status: unknown status {status!r}") from None


# ---------------------------------------------------------------- Rows → record
def _decode_extra_record(row: Mapping[str, Any]) -> dict[str, Any]:
    """A ``step_records`` row → extra step record dict (ADR 0097); ``usage`` only when a session reported one."""
    out = {"name": row["name"], "type": row["type"], "status": row["status"]}
    out |= _present(row, ("duration_s", "summary", "output", "failure_kind"))
    if usage := _present(row, tuple(_USAGE_FIELDS)):
        out["usage"] = usage
    return out


def _present(row: Mapping[str, Any], names: Sequence[str]) -> dict[str, Any]:
    return {n: row[n] for n in names if row[n] is not None}


@dataclass
class _Children:
    """Kind rows of several runs, grouped by run id (or step)."""

    steps: dict[str, list[Mapping]] = field(default_factory=dict)
    usage: dict[tuple[str, int], Mapping] = field(default_factory=dict)
    reviews: dict[tuple[str, int], Mapping] = field(default_factory=dict)
    findings: dict[tuple[str, int], list[Mapping]] = field(default_factory=dict)
    acceptance: dict[tuple[str, int], list[Mapping]] = field(default_factory=dict)
    checks: dict[tuple[str, int], list[Mapping]] = field(default_factory=dict)
    extras: dict[tuple[str, int], list[Mapping]] = field(default_factory=dict)
    approvals: dict[str, Mapping] = field(default_factory=dict)
    permissions: dict[str, list[str]] = field(default_factory=dict)
    vars: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def fetch(cls, conn: Connection, run_ids: Any) -> _Children:
        """Load all child rows of the runs from ``run_ids`` (list or subquery)."""
        c = cls()

        def rows(table: Table, *order: Any) -> Iterator[Mapping]:
            yield from conn.execute(select(table).where(table.c.run_id.in_(run_ids)).order_by(*order)).mappings()

        for r in rows(steps, steps.c.run_id, steps.c.idx):
            c.steps.setdefault(r["run_id"], []).append(r)
        for r in rows(step_usage):
            c.usage[r["run_id"], r["step_idx"]] = r
        for r in rows(review_results):
            c.reviews[r["run_id"], r["step_idx"]] = r
        for r in rows(review_findings, review_findings.c.seq):
            c.findings.setdefault((r["run_id"], r["step_idx"]), []).append(r)
        for r in rows(review_acceptance, review_acceptance.c.seq):
            c.acceptance.setdefault((r["run_id"], r["step_idx"]), []).append(r)
        for r in rows(verify_checks, verify_checks.c.seq):
            c.checks.setdefault((r["run_id"], r["step_idx"]), []).append(r)
        for r in rows(step_records, step_records.c.seq):
            c.extras.setdefault((r["run_id"], r["step_idx"]), []).append(r)
        for r in rows(approvals):
            c.approvals[r["run_id"]] = r
        for r in rows(approval_permissions, approval_permissions.c.seq):
            c.permissions.setdefault(r["run_id"], []).append(r["permission"])
        for r in rows(run_vars, run_vars.c.name):
            c.vars.setdefault((r["run_id"], r["scope"]), {})[r["name"]] = _decode_var(r["type"], r["value"])
        return c

    def step(self, row: Mapping) -> dict[str, Any]:
        key = (row["run_id"], row["idx"])
        out = {"name": row["name"], "type": row["type"], "status": row["status"]}
        out |= _present(row, ("duration_s", "summary", "output", "failure_kind", "retry_after", "verdict"))
        if (usage := self.usage.get(key)) is not None:
            out["usage"] = _present(usage, tuple(_USAGE_FIELDS))
        if (review := self.reviews.get(key)) is not None:
            out["review"] = _present(review, (*_REVIEW_FIELDS, "pr")) | {
                "findings": [_present(f, _FINDING_FIELDS) for f in self.findings.get(key, [])]
            }
            if key in self.acceptance:
                out["review"]["acceptance"] = [_present(a, tuple(_ACCEPTANCE_FIELDS)) for a in self.acceptance[key]]
        if key in self.checks:
            out["verify"] = [
                {"name": c["name"], "ok": bool(c["ok"])} | _present(c, ("output",)) for c in self.checks[key]
            ]
        if key in self.extras:
            out[EXTRA_RECORDS_KEY] = [_decode_extra_record(r) for r in self.extras[key]]
        return out

    def record(self, row: Mapping) -> dict[str, Any]:
        run_id = row["id"]
        rec: dict[str, Any] = {"id": run_id, "project": row["project"]}
        rec |= _present(row, tuple(_RUN_FIELDS))
        if row["sandbox"] is not None:
            rec["sandbox"] = json.loads(row["sandbox"])
        rec |= {name: row[name] for name in _ALWAYS_PRESENT}
        rec["started"] = row["started"]
        if row["resumed"] is not None:
            rec["resumed"] = bool(row["resumed"])
        rec["steps"] = [self.step(s) for s in self.steps.get(run_id, [])]
        if (appr := self.approvals.get(run_id)) is not None:
            rec["approval"] = _present(appr, tuple(_APPROVAL_FIELDS))
            if run_id in self.permissions:
                rec["approval"]["permissions"] = self.permissions[run_id]
        for scope in VarScope:
            if (run_id, scope.value) in self.vars:
                rec[scope.value] = self.vars[run_id, scope.value]
        return rec


_MAX_IN_LIST = 500  # up to this many run ids as IN list, above that as subquery


def decode_records(conn: Connection, where: ColumnElement[bool], order: Sequence[Any] = ()) -> list[dict]:
    """Records of all runs that satisfy ``where`` (child rows via subquery, one query per table)."""
    run_rows = conn.execute(select(runs).where(where).order_by(*order)).mappings().all()
    if not run_rows:
        return []
    ids = [r["id"] for r in run_rows] if len(run_rows) <= _MAX_IN_LIST else select(runs.c.id).where(where)
    children = _Children.fetch(conn, ids)
    return [children.record(r) for r in run_rows]


# ---------------------------------------------------------------- Engine + Migration
def _sqlite_lower(value: Any) -> Any:
    return value.lower() if isinstance(value, str) else value


def _configure_sqlite(engine: Engine) -> None:
    """Per connection: WAL, busy_timeout, foreign keys, Unicode ``lower``; control transactions ourselves
    (``BEGIN IMMEDIATE`` for writes — the lock applies from transaction start, no upgrade deadlock)."""

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn: Any, _record: Any) -> None:
        dbapi_conn.isolation_level = None  # pysqlite: no implicit BEGIN
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute(f"PRAGMA busy_timeout={int(config.SQLITE_BUSY_TIMEOUT_MS)}")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()
        dbapi_conn.create_function("lower", 1, _sqlite_lower, deterministic=True)

    @event.listens_for(engine, "begin")
    def _on_begin(conn: Connection) -> None:
        write = conn.get_execution_options().get(_WRITE_OPTION)
        conn.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")


def make_engine(url: str) -> Engine:
    """Engine for ``url``; SQLite files get their directory and the connection pragmas.

    In-memory SQLite (``sqlite://``) shares a single connection (otherwise each would see its own empty DB)."""
    parsed = make_url(url)
    is_sqlite = parsed.get_backend_name() == "sqlite"
    in_memory = is_sqlite and parsed.database in (None, "", ":memory:")
    if is_sqlite and not in_memory:
        Path(str(parsed.database)).parent.mkdir(parents=True, exist_ok=True)
    if in_memory:
        engine = create_engine(url, poolclass=StaticPool, connect_args={"check_same_thread": False})
    else:
        engine = create_engine(url)
    if is_sqlite:
        _configure_sqlite(engine)
    return engine


def alembic_config() -> Config:
    """Alembic configuration without ``alembic.ini``: scripts from ``fabrikant/migrations``."""
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    return cfg


def migrate(engine: Engine, revision: str = "head") -> None:
    """Bring the schema to ``revision`` via Alembic (exclusive transaction; concurrent starts wait)."""
    cfg = alembic_config()
    with engine.connect() as conn:
        conn.execution_options(**{_WRITE_OPTION: True})
        with conn.begin():
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, revision)


# ---------------------------------------------------------------- Store
@contextlib.contextmanager
def _db_errors() -> Iterator[None]:
    """Report SQLAlchemy errors as store errors (callers catch only :class:`RunStoreError`)."""
    try:
        yield
    except IntegrityError as e:
        raise InvalidRecordError(f"DB constraint violated: {e.orig}") from e
    except SQLAlchemyError as e:
        raise RunStoreError(_t("runstore_sql.db_error", e=e)) from e


class SqlRunStore(BaseRunStore):
    """Run store on an SQL DB (SQLite in the homelab; Postgres follows, #279)."""

    def __init__(self, engine: Engine):
        self.engine = engine
        self.session_log = SqlSessionLog(self)

    @contextlib.contextmanager
    def write_tx(self) -> Iterator[Connection]:
        """Write transaction (SQLite: ``BEGIN IMMEDIATE``). Integrity errors → :class:`InvalidRecordError`,
        other DB errors → :class:`RunStoreError`; errors roll the transaction back."""
        with _db_errors(), self.engine.connect() as conn:
            conn.execution_options(**{_WRITE_OPTION: True})
            with conn.begin():
                yield conn

    @contextlib.contextmanager
    def read_tx(self) -> Iterator[Connection]:
        """Read transaction (consistent snapshot over several queries); DB errors → :class:`RunStoreError`."""
        with _db_errors(), self.engine.connect() as conn, conn.begin():
            yield conn

    # ------------------------------------------------------------ Writing
    def _modify(self, project: str, run_id: str, mutate: Mutation) -> dict:
        return self._modify_in_tx(project, run_id, mutate, spec_snapshot=None)

    def _modify_with_snapshot(
        self, project: str, run_id: str, mutate: Mutation, spec_snapshot: dict | None = None
    ) -> dict:
        """The record and its spec snapshot in one transaction (see :class:`BaseRunStore._modify_with_snapshot`):
        a failure writing either rolls both back, so no ``running`` record is left without a snapshot."""
        return self._modify_in_tx(project, run_id, mutate, spec_snapshot=spec_snapshot)

    def _modify_in_tx(self, project: str, run_id: str, mutate: Mutation, *, spec_snapshot: dict | None) -> dict:
        _check_ids(project, run_id)
        with self.write_tx() as conn:
            current = self._locked_record(conn, run_id)
            if current is not None and current["project"] != project:
                raise PreconditionError(
                    _t("runstore_sql.run_belongs_to_project_not", run_id=run_id, v2=current["project"], project=project)
                )
            record = mutate(current)
            encode_record(record, project, run_id)  # check first: the redaction assumes correctly typed records
            redact_run_record(record)
            self._save(conn, encode_record(record, project, run_id), exists=current is not None)
            if spec_snapshot is not None:
                self._save_snapshot(conn, run_id, spec_snapshot)
        return record

    @staticmethod
    def _save_snapshot(conn: Connection, run_id: str, snapshot: dict) -> None:
        """Replace the run's snapshot row (canonical JSON) within the caller's transaction."""
        data = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
        conn.execute(delete(spec_snapshots).where(spec_snapshots.c.run_id == run_id))
        conn.execute(insert(spec_snapshots).values(run_id=run_id, data=data))

    def _locked_record(self, conn: Connection, run_id: str) -> dict | None:
        conn.execute(select(runs.c.id).where(runs.c.id == run_id).with_for_update()).all()
        found = decode_records(conn, runs.c.id == run_id)
        return found[0] if found else None

    @staticmethod
    def _save(conn: Connection, rows: RecordRows, *, exists: bool) -> None:
        run_id = rows.run["id"]
        if exists:
            conn.execute(update(runs).where(runs.c.id == run_id).values(**rows.run))
            # Replace child rows; usage/reviews/checks/permissions hang off it via ON DELETE CASCADE.
            for table in (steps, approvals, run_vars):
                conn.execute(delete(table).where(table.c.run_id == run_id))
        else:
            conn.execute(insert(runs).values(**rows.run))
        for table, table_rows in rows.children.items():
            if table_rows:
                conn.execute(insert(table), table_rows)

    # ------------------------------------------------------------ Read
    def get_record(self, run_id: str, project: str | None = None) -> dict | None:
        if not valid_run_id(run_id) or (project and not valid_project(project)):
            return None
        where = runs.c.id == run_id
        if project:
            where = and_(where, runs.c.project == project)
        with self.read_tx() as conn:
            found = decode_records(conn, where)
        return found[0] if found else None

    @staticmethod
    def _filter(project: str | None, status: RunStatus | None = None) -> ColumnElement[bool]:
        conds: list[ColumnElement[bool]] = [true()]
        if project:
            conds.append(runs.c.project == project if valid_project(project) else literal(False))
        if status is not None:
            conds.append(runs.c.status == status.value)
        return and_(*conds)

    def load_records(self, project: str | None = None, status: RunStatus | None = None) -> list[dict]:
        with self.read_tx() as conn:
            return decode_records(conn, self._filter(project, status))

    def put_spec_snapshot(self, run_id: str, snapshot: dict) -> bool:
        """Store the run's spec snapshot as canonical JSON (see :class:`BaseRunStore.put_spec_snapshot`)."""
        if not valid_run_id(run_id):
            return False
        with self.write_tx() as conn:
            self._save_snapshot(conn, run_id, snapshot)
        return True

    def get_spec_snapshot(self, run_id: str) -> dict | None:
        """The run's stored spec snapshot (see :class:`BaseRunStore.get_spec_snapshot`)."""
        if not valid_run_id(run_id):
            return None
        with self.read_tx() as conn:
            row = conn.execute(select(spec_snapshots.c.data).where(spec_snapshots.c.run_id == run_id)).first()
        if row is None:
            return None
        try:
            data = json.loads(row[0])
        except ValueError as e:
            raise RunStoreError(f"spec snapshot of run {run_id}: invalid JSON: {e}") from e
        return data if isinstance(data, dict) else None

    def load_report(self, project: str | None = None) -> tuple[list[Run], LoadReport]:
        out: list[Run] = []
        report = LoadReport()
        for rec in self.load_records(project):
            try:
                out.append(parse_run(rec, rec["project"]))
            except RecordError as e:  # DB constraints rule this out; never lose silently
                report.failures.append(LoadFailure(Path(rec["project"], rec["id"]), str(e)))
        report.loaded = len(out)
        return out, report

    def loop_triggers(self, project: str, loop: str, statuses: tuple[str, ...] | None = None) -> set[str]:
        where = and_(self._filter(project), runs.c.loop == loop)
        if statuses is not None:
            where = and_(where, runs.c.status.in_(statuses))
        with self.read_tx() as conn:
            return {t for (t,) in conn.execute(select(func.coalesce(runs.c.trigger, "")).where(where).distinct())}

    def search(self, query: RunQuery) -> list[Run]:
        """Indexed ``SELECT`` with the same semantics as :meth:`RunQuery.matches`."""
        order = (runs.c.started.desc(), runs.c.project.desc(), runs.c.id.desc())
        with self.read_tx() as conn:
            ids = [
                rid
                for (rid,) in conn.execute(
                    select(runs.c.id).where(_search_filter(query)).order_by(*order).limit(query.limit + 1)
                )
            ]
            records = decode_records(conn, runs.c.id.in_(ids), order) if ids else []
        return [parse_run(r, r["project"]) for r in records]

    # ------------------------------------------------------------ Run leases (ADR 0075 stage 2)
    @staticmethod
    def _lease_fresh(heartbeat: float, now: float) -> bool:
        """Fresh like the file lease (`LeaseInfo.is_fresh`): at most the timeout away from
        ``now``, symmetric so a clock slightly ahead/behind on another host still counts."""
        return (
            math.isfinite(heartbeat) and math.isfinite(now) and abs(now - heartbeat) <= config.WORKTREE_LEASE_TIMEOUT_S
        )

    def run_lease_claim(self, project: str, run_id: str, owner: str, heartbeat: float) -> bool | None:
        _check_ids(project, run_id)
        try:
            with self.write_tx() as conn:
                row = (
                    conn.execute(select(run_leases).where(run_leases.c.run_id == run_id).with_for_update())
                    .mappings()
                    .first()
                )
                if row is not None and row["owner"] != owner and self._lease_fresh(row["heartbeat"], heartbeat):
                    return False  # a live foreign orchestrator holds it (maybe on another host)
                if row is None:
                    conn.execute(
                        insert(run_leases).values(run_id=run_id, project=project, owner=owner, heartbeat=heartbeat)
                    )
                else:
                    conn.execute(
                        update(run_leases)
                        .where(run_leases.c.run_id == run_id)
                        .values(project=project, owner=owner, heartbeat=heartbeat)
                    )
                return True
        except InvalidRecordError:
            return False  # lost an insert race against a concurrent claim (PK conflict)

    def run_lease_renew(self, project: str, run_id: str, owner: str, heartbeat: float) -> bool:
        _check_ids(project, run_id)
        with self.write_tx() as conn:
            result = conn.execute(
                update(run_leases)
                .where(run_leases.c.run_id == run_id, run_leases.c.project == project, run_leases.c.owner == owner)
                .values(heartbeat=heartbeat)
            )
            return result.rowcount == 1

    def run_lease_release(self, project: str, run_id: str, owner: str | None = None) -> None:
        _check_ids(project, run_id)
        where = and_(run_leases.c.run_id == run_id, run_leases.c.project == project)
        if owner is not None:
            where = and_(where, run_leases.c.owner == owner)
        with self.write_tx() as conn:
            conn.execute(delete(run_leases).where(where))

    def run_lease(self, project: str, run_id: str) -> tuple[str, float] | None:
        if not valid_run_id(run_id) or not valid_project(project):
            return None
        with self.read_tx() as conn:
            row = (
                conn.execute(
                    select(run_leases.c.owner, run_leases.c.heartbeat).where(
                        run_leases.c.run_id == run_id, run_leases.c.project == project
                    )
                )
                .mappings()
                .first()
            )
        return (row["owner"], float(row["heartbeat"])) if row is not None else None

    # ------------------------------------------------------------ Loop states (pause, ADR 0019)
    @staticmethod
    def _until_expired(until: str | None, now: datetime) -> bool:
        """Expired ``until`` (ISO text) at ``now`` — mirrors ``pause._expired``: no ``until`` or a
        broken one (wrong type/format) never expires (safer than auto-resume); naive counts as UTC."""
        if not until:
            return False
        try:
            dt = datetime.fromisoformat(until)
        except (TypeError, ValueError):
            return False
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt <= now

    @staticmethod
    def _loop_key(project: str, loop: str) -> str:
        return f"{project}/{loop}" if loop else project

    @staticmethod
    def _audit_row(
        conn: Connection, *, ts: str, actor: str, project: str, loop: str | None, old: str, new: str, until: str | None
    ) -> None:
        conn.execute(
            insert(loop_state_changes).values(
                ts=ts, actor=actor, project=project, loop=loop, from_state=old, to_state=new, until=until
            )
        )

    def loop_states(self) -> dict[str, LoopState]:
        with self.read_tx() as conn:
            rows = conn.execute(select(loop_states)).mappings().all()
        return {self._loop_key(r["project"], r["loop"]): LoopState(r["state"], r["until"]) for r in rows}

    def loop_state_change(
        self, project: str, loop: str | None, state: str, *, until: str | None, now: datetime, actor: str
    ) -> str:
        loop_col = loop or ""
        with self.write_tx() as conn:
            row = (
                conn.execute(
                    select(loop_states)
                    .where(loop_states.c.project == project, loop_states.c.loop == loop_col)
                    .with_for_update()
                )
                .mappings()
                .first()
            )
            old = row["state"] if row is not None and not self._until_expired(row["until"], now) else "active"
            if state == "active":
                conn.execute(
                    delete(loop_states).where(loop_states.c.project == project, loop_states.c.loop == loop_col)
                )
            elif row is None:
                conn.execute(insert(loop_states).values(project=project, loop=loop_col, state=state, until=until))
            else:
                conn.execute(
                    update(loop_states)
                    .where(loop_states.c.project == project, loop_states.c.loop == loop_col)
                    .values(state=state, until=until)
                )
            self._audit_row(
                conn, ts=now.isoformat(), actor=actor, project=project, loop=loop, old=old, new=state, until=until
            )
        return old

    def loop_state_resume_expired(self, *, now: datetime, actor: str = "auto-resume") -> list[ResumedState]:
        with self.write_tx() as conn:
            # Locked like :meth:`loop_state_change`: two instances must not both resume (and audit) a row.
            rows = conn.execute(select(loop_states).with_for_update()).mappings().all()
            due = [r for r in rows if self._until_expired(r["until"], now)]
            for r in due:
                conn.execute(
                    delete(loop_states).where(loop_states.c.project == r["project"], loop_states.c.loop == r["loop"])
                )
                self._audit_row(
                    conn,
                    ts=now.isoformat(),
                    actor=actor,
                    project=r["project"],
                    loop=r["loop"] or None,
                    old=r["state"],
                    new="active",
                    until=None,
                )
        return [ResumedState(self._loop_key(r["project"], r["loop"]), r["state"]) for r in due]

    def loop_state_put(
        self, project: str, loop: str | None, state: str, until: str | None, *, if_absent: bool = False
    ) -> bool:
        loop_col = loop or ""
        with self.write_tx() as conn:
            # Atomic upsert: two concurrent importers cannot both insert (check-then-insert could
            # raise on the PK); ``if_absent`` keeps the existing row (the legacy import's rule).
            dialect_insert = postgresql_insert if conn.dialect.name == "postgresql" else sqlite_insert
            stmt = dialect_insert(loop_states).values(project=project, loop=loop_col, state=state, until=until)
            index = [loop_states.c.project, loop_states.c.loop]
            if if_absent:
                stmt = stmt.on_conflict_do_nothing(index_elements=index)
            else:
                stmt = stmt.on_conflict_do_update(index_elements=index, set_={"state": state, "until": until})
            # RETURNING instead of ``rowcount``: psycopg reports -1 for an INSERT ... ON CONFLICT.
            return conn.execute(stmt.returning(loop_states.c.project)).first() is not None

    def loop_state_changes(self) -> list[LoopStateChange]:
        with self.read_tx() as conn:
            rows = conn.execute(select(loop_state_changes).order_by(loop_state_changes.c.id)).mappings().all()
        return [
            LoopStateChange(
                ts=r["ts"],
                actor=r["actor"],
                project=r["project"],
                loop=r["loop"],
                from_state=r["from_state"],
                to_state=r["to_state"],
                until=r["until"],
            )
            for r in rows
        ]

    def loop_state_changes_import(self, records: list[LoopStateChange]) -> None:
        """Append legacy audit records idempotently: a record whose full key
        (ts, actor, project, loop, from, to, until) is already stored is not
        inserted again — a second instance (or a restart after a failed rename
        of the legacy file) re-importing the same file adds no duplicates,
        while legitimately identical records inside one import keep their
        multiplicity (counted against the stored rows). Concurrent imports are
        serialised (PostgreSQL advisory xact lock; SQLite BEGIN IMMEDIATE), so
        two instances starting together cannot both pass the check. The records
        are stored verbatim: validating them (no invented states) is the caller's job."""
        rows = [
            {
                "ts": rec.ts,
                "actor": rec.actor,
                "project": rec.project,
                "loop": rec.loop or None,
                "from_state": rec.from_state,
                "to_state": rec.to_state,
                "until": rec.until,
            }
            for rec in records
        ]
        if not rows:
            return

        def _key(row: Mapping[Any, Any]) -> tuple[Any, ...]:
            return (
                row["ts"],
                row["actor"],
                row["project"],
                row["loop"],
                row["from_state"],
                row["to_state"],
                row["until"],
            )

        with self.write_tx() as conn:
            if conn.dialect.name == "postgresql":
                # Serialise concurrent importers across instances: on READ COMMITTED two instances
                # could both read "nothing stored" and both insert. The xact advisory lock is held
                # until commit, so the second importer reads the first one's rows. (SQLite writers
                # are already serialised by BEGIN IMMEDIATE; ``hashtext`` is stable per database.)
                conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('fabrikant.loop_state_changes_import'))"))
            stored: Counter[tuple[Any, ...]] = Counter(
                _key(r)
                for r in conn.execute(
                    select(
                        loop_state_changes.c.ts,
                        loop_state_changes.c.actor,
                        loop_state_changes.c.project,
                        loop_state_changes.c.loop,
                        loop_state_changes.c.from_state,
                        loop_state_changes.c.to_state,
                        loop_state_changes.c.until,
                    )
                ).mappings()
            )
            fresh = []
            for row in rows:
                key = _key(row)
                if stored[key] > 0:  # already imported (e.g. by a second instance)
                    stored[key] -= 1
                    continue
                fresh.append(row)
            if fresh:
                conn.execute(insert(loop_state_changes), fresh)

    # ------------------------------------------------------------ Branch overrides (ADR 0004)
    def branch_overrides(self) -> dict[str, str]:
        with self.read_tx() as conn:
            rows = conn.execute(select(branch_overrides)).mappings().all()
        return {r["project"]: r["branch"] for r in rows}

    def branch_override_put(self, project: str, branch: str, *, if_absent: bool = False) -> bool:
        with self.write_tx() as conn:
            # Atomic upsert (as in :meth:`loop_state_put`): concurrent importers cannot race the PK.
            dialect_insert = postgresql_insert if conn.dialect.name == "postgresql" else sqlite_insert
            stmt = dialect_insert(branch_overrides).values(project=project, branch=branch)
            if if_absent:
                stmt = stmt.on_conflict_do_nothing(index_elements=[branch_overrides.c.project])
            else:
                stmt = stmt.on_conflict_do_update(index_elements=[branch_overrides.c.project], set_={"branch": branch})
            # RETURNING instead of ``rowcount``: psycopg reports -1 for an INSERT ... ON CONFLICT.
            return conn.execute(stmt.returning(branch_overrides.c.project)).first() is not None

    def branch_override_delete(self, project: str) -> bool:
        with self.write_tx() as conn:
            result = conn.execute(delete(branch_overrides).where(branch_overrides.c.project == project))
            return result.rowcount > 0

    # ------------------------------------------------------------ Active LLM (ADR 0052)
    def active_llm(self) -> ActiveLlm | None:
        with self.read_tx() as conn:
            row = conn.execute(select(active_llm.c.provider, active_llm.c.model)).first()
        return ActiveLlm(row.provider, row.model) if row else None

    def active_llm_put(self, choice: ActiveLlm, *, if_absent: bool = False) -> bool:
        with self.write_tx() as conn:
            # Atomic upsert (as in :meth:`branch_override_put`): concurrent instances cannot race the PK.
            dialect_insert = postgresql_insert if conn.dialect.name == "postgresql" else sqlite_insert
            stmt = dialect_insert(active_llm).values(id=ACTIVE_LLM_ROW_ID, provider=choice.provider, model=choice.model)
            if if_absent:
                stmt = stmt.on_conflict_do_nothing(index_elements=[active_llm.c.id])
            else:
                stmt = stmt.on_conflict_do_update(
                    index_elements=[active_llm.c.id], set_={"provider": choice.provider, "model": choice.model}
                )
            return conn.execute(stmt.returning(active_llm.c.id)).first() is not None

    # ------------------------------------------------------------ Run artifacts (ADR 0082)
    # The ``database`` adapter of :mod:`fabrikant.runartifacts`: one artifact = ordered chunks of one run and kind.
    @staticmethod
    def _lock_artifact_writer(conn: Connection, run_id: str, kind: str) -> None:
        """Serialise writers of one ``(run_id, kind)`` artifact on PostgreSQL (no-op on SQLite).

        On READ COMMITTED, two transactions can both delete the old chunks and then both insert the
        new ones, violating the primary key. The transaction-scoped advisory lock is held until
        commit, so the second writer sees the first one's rows; SQLite's ``BEGIN IMMEDIATE`` already
        serialises writers. A hash collision only causes harmless extra serialisation."""
        if conn.dialect.name == "postgresql":
            conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:run_id), hashtext(:kind))"),
                {"run_id": run_id, "kind": kind},
            )

    def artifact_put(self, run_id: str, kind: str, chunks: Sequence[bytes]) -> None:
        """Replace the run's artifact ``kind`` with ``chunks`` (one transaction: readers see the old or the new one)."""
        where = and_(run_artifact_chunks.c.run_id == run_id, run_artifact_chunks.c.kind == kind)
        with self.write_tx() as conn:
            self._lock_artifact_writer(conn, run_id, kind)
            conn.execute(delete(run_artifact_chunks).where(where))
            rows = [{"run_id": run_id, "kind": kind, "seq": seq, "data": chunk} for seq, chunk in enumerate(chunks)]
            conn.execute(insert(run_artifact_chunks), rows)

    def artifact_get(self, run_id: str, kind: str) -> bytes | None:
        """The run's artifact ``kind`` (its chunks joined in order); None if there is none."""
        where = and_(run_artifact_chunks.c.run_id == run_id, run_artifact_chunks.c.kind == kind)
        with self.read_tx() as conn:
            chunks = conn.execute(
                select(run_artifact_chunks.c.data).where(where).order_by(run_artifact_chunks.c.seq)
            ).scalars()
            data = [bytes(c) for c in chunks]
        return b"".join(data) if data else None

    def artifact_delete(self, run_id: str, kind: str) -> None:
        """Delete the run's artifact ``kind`` (a missing one is no error)."""
        where = and_(run_artifact_chunks.c.run_id == run_id, run_artifact_chunks.c.kind == kind)
        with self.write_tx() as conn:
            self._lock_artifact_writer(conn, run_id, kind)
            conn.execute(delete(run_artifact_chunks).where(where))

    def artifact_delete_prefix(self, run_id: str, prefix: str) -> int:
        """Delete all artifacts of ``run_id`` whose kind starts with ``prefix``; returns the number of kinds."""
        kinds_col = run_artifact_chunks.c.kind
        with self.write_tx() as conn:
            kinds = list(
                conn.execute(select(kinds_col).where(run_artifact_chunks.c.run_id == run_id).distinct()).scalars()
            )
            matched = [kind for kind in kinds if str(kind).startswith(prefix)]
            for kind in matched:
                self._lock_artifact_writer(conn, run_id, str(kind))
            if matched:
                conn.execute(
                    delete(run_artifact_chunks).where(
                        and_(run_artifact_chunks.c.run_id == run_id, kinds_col.in_(matched))
                    )
                )
        return len(matched)

    # ------------------------------------------------------------ Run log (ADR 0083, database adapter)
    def runlog_append(self, project: str, run_id: str, data: bytes, *, chunk_bytes: int, max_bytes: int) -> int:
        """Append ``data`` to the run's log, serialised on its head row; returns the new total byte size.

        One transaction: ``INSERT … ON CONFLICT DO NOTHING`` creates the head (two concurrent first
        appends cannot both insert — the loser waits, then locks the winner's row below), then
        ``SELECT … FOR UPDATE`` serialises every append. The size cap is checked under that lock, so
        concurrent appends cannot both pass it. Appends coalesce into the tail chunk while it is below
        ``chunk_bytes`` — a log line does not become a row — and each new chunk stores its byte
        ``start_offset``. A head stored under another project is the caller's error
        (:class:`RunStoreError`); beyond the cap nothing lands (:class:`RunLogTooLargeError`)."""
        if chunk_bytes <= 0:
            raise RunStoreError(f"chunk_bytes must be positive, not {chunk_bytes}")
        with self.write_tx() as conn:
            dialect_insert = postgresql_insert if conn.dialect.name == "postgresql" else sqlite_insert
            conn.execute(
                dialect_insert(run_log_heads)
                .values(run_id=run_id, project=project, next_seq=0, size=0)
                .on_conflict_do_nothing()
            )
            head = (
                conn.execute(select(run_log_heads).where(run_log_heads.c.run_id == run_id).with_for_update())
                .mappings()
                .first()
            )
            if head is None:  # the upsert plus the lock guarantee the row; defensive
                raise RunStoreError(f"run log head for {run_id} vanished")
            if head["project"] != project:
                raise RunStoreError(f"run {run_id} logged under project {head['project']!r}, not {project!r}")
            seq, size = int(head["next_seq"]), int(head["size"])
            if size + len(data) > max_bytes:
                raise RunLogTooLargeError(size + len(data), max_bytes)
            if not data:
                return size
            pos = 0
            if seq > 0:  # coalesce into the tail chunk under the head lock
                tail = (
                    conn.execute(
                        select(run_log_chunks.c.data)
                        .where(run_log_chunks.c.run_id == run_id, run_log_chunks.c.seq == seq - 1)
                        .with_for_update()
                    )
                    .scalars()
                    .first()
                )
                if tail is not None:
                    tail_data = bytes(tail)
                    room = chunk_bytes - len(tail_data)
                    if room > 0:
                        take = min(room, len(data))
                        conn.execute(
                            update(run_log_chunks)
                            .where(run_log_chunks.c.run_id == run_id, run_log_chunks.c.seq == seq - 1)
                            .values(data=tail_data + data[:take])
                        )
                        pos = take
            rows = []
            while pos < len(data):
                piece = data[pos : pos + chunk_bytes]
                rows.append({"run_id": run_id, "seq": seq + len(rows), "start_offset": size + pos, "data": piece})
                pos += len(piece)
            if rows:
                conn.execute(insert(run_log_chunks), rows)
            size += len(data)
            conn.execute(
                update(run_log_heads)
                .where(run_log_heads.c.run_id == run_id)
                .values(next_seq=seq + len(rows), size=size)
            )
            return size

    def runlog_read(self, project: str | None, run_id: str, offset: int, limit: int | None) -> bytes:
        """Log bytes from byte ``offset`` (at most ``limit``); empty when the run has no log (or ``offset`` is past it).

        Starts at the chunk containing ``offset`` (via its ``start_offset``) and, with ``limit``, stops
        before chunks starting at or after ``offset + limit`` — a tailing read never pulls the whole log."""
        if offset < 0 or (limit is not None and limit <= 0):
            return b""
        head_conds = [run_log_heads.c.run_id == run_id]
        if project is not None:
            head_conds.append(run_log_heads.c.project == project)
        remaining = limit
        out: list[bytes] = []
        with self.read_tx() as conn:
            size = conn.execute(select(run_log_heads.c.size).where(and_(*head_conds))).scalar()
            if size is None or offset >= int(size):
                return b""
            first = (
                conn.execute(
                    select(run_log_chunks.c.seq, run_log_chunks.c.start_offset)
                    .where(run_log_chunks.c.run_id == run_id, run_log_chunks.c.start_offset <= offset)
                    .order_by(run_log_chunks.c.start_offset.desc(), run_log_chunks.c.seq.desc())
                    .limit(1)
                )
                .mappings()
                .first()
            )
            if first is None:
                return b""
            conds = [run_log_chunks.c.run_id == run_id, run_log_chunks.c.seq >= int(first["seq"])]
            if limit is not None:
                conds.append(run_log_chunks.c.start_offset < offset + limit)
            chunks = (
                conn.execute(select(run_log_chunks.c.data).where(and_(*conds)).order_by(run_log_chunks.c.seq))
                .scalars()
                .all()
            )
            skip = offset - int(first["start_offset"])
            for chunk in chunks:
                data = bytes(chunk)
                if skip >= len(data):
                    skip -= len(data)
                    continue
                if remaining is not None:
                    data = data[skip:][:remaining]
                    remaining -= len(data)
                else:
                    data = data[skip:]
                skip = 0
                out.append(data)
                if remaining is not None and remaining <= 0:
                    break
        return b"".join(out)

    def runlog_size(self, project: str | None, run_id: str) -> int:
        """Total byte size of the run's log (0 if there is none)."""
        conds = [run_log_heads.c.run_id == run_id]
        if project is not None:
            conds.append(run_log_heads.c.project == project)
        with self.read_tx() as conn:
            size = conn.execute(select(run_log_heads.c.size).where(and_(*conds))).scalar()
        return int(size or 0)

    def runlog_exists(self, project: str | None, run_id: str) -> bool:
        """Whether the run has a log head (optionally in ``project``)."""
        conds = [run_log_heads.c.run_id == run_id]
        if project is not None:
            conds.append(run_log_heads.c.project == project)
        with self.read_tx() as conn:
            return conn.execute(select(literal(1)).where(and_(*conds))).first() is not None


def _word_filter(word: str) -> ColumnElement[bool]:
    """Word as substring (case-insensitive) in id, loop, trigger, status, note, started_by or a step summary."""
    cols = (runs.c.id, runs.c.loop, runs.c.trigger, runs.c.status, runs.c.note, runs.c.started_by)
    in_run = [func.lower(c).contains(word, autoescape=True) for c in cols]
    in_steps = exists().where(steps.c.run_id == runs.c.id, func.lower(steps.c.summary).contains(word, autoescape=True))
    return or_(*in_run, in_steps)


def _status_filter(statuses: frozenset[str]) -> ColumnElement[bool]:
    """SQL form of :func:`fabrikant.runquery.status_view`: ``needs_approval`` = awaiting a human, ``approval_queued``
    = approved and waiting for a slot (issue #397)."""
    queued = and_(runs.c.status == RunStatus.NEEDS_APPROVAL.value, func.coalesce(runs.c.approval_queued, "") != "")
    conds: list[ColumnElement[bool]] = [and_(runs.c.status.in_(sorted(statuses)), not_(queued))]
    if APPROVAL_QUEUED_VIEW in statuses:
        conds.append(queued)
    return or_(*conds)


def _search_filter(q: RunQuery) -> ColumnElement[bool]:
    conds: list[ColumnElement[bool]] = [SqlRunStore._filter(q.project)]
    if q.loop:
        conds.append(runs.c.loop == q.loop)
    if q.statuses:
        conds.append(_status_filter(q.statuses))
    if q.failure_kinds:
        failed = sorted(s.value for s in FAILED_RUN_STATUSES)
        effective = func.coalesce(runs.c.failure_kind, FailureKind.UNKNOWN.value)
        conds.append(and_(runs.c.status.in_(failed), effective.in_(sorted(q.failure_kinds))))
    if q.after is not None:
        conds.append(tuple_(runs.c.started, runs.c.project, runs.c.id) < tuple_(*map(literal, q.after)))
    if q.lower is not None:
        conds.append(runs.c.started_utc >= q.lower.strftime(UTC_SORT_FORMAT))
    if q.upper is not None:
        upper = q.upper.strftime(UTC_SORT_FORMAT)
        conds.append(runs.c.started_utc < upper if q.upper_exclusive else runs.c.started_utc <= upper)
    conds += [_word_filter(w) for w in q.words]
    return and_(*conds)


class SqlSessionLog:
    """Session log (ADR 0002) in the SQL store: events, artifacts, checkpoints hang off the run.

    The session status and the token sums are not duplicated here: status is that of the run,
    sums come from the ``step_done`` events. Errors propagate (:class:`RunStoreError`) — the
    best-effort handling is done by :mod:`fabrikant.sessionlog`."""

    def __init__(self, store: SqlRunStore):
        self._store = store

    def last_seq(self, run_id: str) -> int:
        """Highest event sequence of a run (0 = no events)."""
        with self._store.read_tx() as conn:
            seq = conn.execute(
                select(func.coalesce(func.max(run_events.c.seq), 0)).where(run_events.c.run_id == run_id)
            ).scalar_one()
        return int(seq)

    def seqs(self, run_id: str) -> set[int]:
        """Sequence numbers of the stored events of a run."""
        stmt = select(run_events.c.seq).where(run_events.c.run_id == run_id)
        with self._store.read_tx() as conn:
            return set(conn.execute(stmt).scalars())

    def _insert(self, table: Table, *, ignore_conflicts: bool = False, **values: Any) -> None:
        with self._store.write_tx() as conn:
            stmt = insert(table).values(**values)
            if ignore_conflicts:
                dialect_insert = postgresql_insert if conn.dialect.name == "postgresql" else sqlite_insert
                stmt = dialect_insert(table).values(**values).on_conflict_do_nothing()
            conn.execute(stmt)

    def event(self, run_id: str, seq: int, ts: str, kind: str, step_name: str, step_type: str, status: str, data: str):
        """Append an event (``data``: opaque, redacted JSON text)."""
        self._insert(
            run_events,
            run_id=run_id,
            seq=seq,
            ts=ts,
            kind=kind,
            step_name=step_name,
            step_type=step_type,
            status=status,
            data=data,
        )

    def artifact(self, run_id: str, step_name: str, kind: str, path: str, created_at: str) -> None:
        """Register an artifact of a step."""
        self._insert(run_artifacts, run_id=run_id, step_name=step_name, kind=kind, path=path, created_at=created_at)

    def checkpoint(self, run_id: str, step_idx: int, step_name: str, status: str, data: str) -> None:
        """Append a checkpoint; a second one for the same step is a no-op (append-only)."""
        self._insert(
            run_checkpoints,
            ignore_conflicts=True,
            run_id=run_id,
            step_idx=step_idx,
            step_name=step_name,
            status=status,
            data=data,
        )

    def last_event_ts(self, run_id: str, kind: str) -> str | None:
        """Timestamp of the latest event of ``kind`` of a run, or None when there is none."""
        stmt = (
            select(run_events.c.ts)
            .where(run_events.c.run_id == run_id, run_events.c.kind == kind)
            .order_by(run_events.c.seq.desc())
            .limit(1)
        )
        with self._store.read_tx() as conn:
            return conn.execute(stmt).scalar_one_or_none()

    def event_data(self, run_id: str, kind: str) -> list[str]:
        """``data`` of all events of ``kind`` of a run, in order."""
        stmt = (
            select(run_events.c.data)
            .where(run_events.c.run_id == run_id, run_events.c.kind == kind)
            .order_by(run_events.c.seq)
        )
        with self._store.read_tx() as conn:
            return list(conn.execute(stmt).scalars())

    def events(self, run_id: str, after: int, kinds: Sequence[str], limit: int) -> list[tuple]:
        """(id, ts, kind, step_name, data) of the events ``kinds`` with ``id > after``, at most ``limit``."""
        stmt = (
            select(run_events.c.id, run_events.c.ts, run_events.c.kind, run_events.c.step_name, run_events.c.data)
            .where(run_events.c.run_id == run_id, run_events.c.id > after, run_events.c.kind.in_(kinds))
            .order_by(run_events.c.id)
            .limit(limit)
        )
        with self._store.read_tx() as conn:
            return [tuple(r) for r in conn.execute(stmt)]

    def tail_events(self, run_id: str, kinds: Sequence[str], limit: int) -> list[tuple[str, str]]:
        """Newest ``limit`` events of ``kinds`` of a run, newest first: ``(kind, step_name)``."""
        stmt = (
            select(run_events.c.kind, run_events.c.step_name)
            .where(run_events.c.run_id == run_id, run_events.c.kind.in_(kinds))
            .order_by(run_events.c.seq.desc())
            .limit(limit)
        )
        with self._store.read_tx() as conn:
            return [(str(r[0]), str(r[1] or "")) for r in conn.execute(stmt)]

    def dump(self, run_id: str) -> dict:
        """Complete session log of a run as a JSON-capable dict
        (``events``/``checkpoints``/``artifacts``, one dict per row)."""
        with self._store.read_tx() as conn:
            events = [
                dict(r)
                for r in conn.execute(
                    select(run_events).where(run_events.c.run_id == run_id).order_by(run_events.c.id)
                ).mappings()
            ]
            checkpoints = [
                dict(r)
                for r in conn.execute(
                    select(run_checkpoints)
                    .where(run_checkpoints.c.run_id == run_id)
                    .order_by(run_checkpoints.c.step_idx)
                ).mappings()
            ]
            artifacts = [
                dict(r)
                for r in conn.execute(
                    select(run_artifacts).where(run_artifacts.c.run_id == run_id).order_by(run_artifacts.c.id)
                ).mappings()
            ]
        return {"events": events, "checkpoints": checkpoints, "artifacts": artifacts}


def peek_run_ids(url: str, statuses: Collection[str]) -> list[str]:
    """Sorted ids of the runs with one of ``statuses``, read without creating or migrating the database
    (for checks from outside while the service owns the schema, e.g. the auto-update).

    No database or no ``runs`` table yet → empty. Unreadable database → :class:`RunStoreError`."""
    parsed = make_url(url)
    in_memory = parsed.database in (None, "", ":memory:")
    if parsed.get_backend_name() == "sqlite" and not in_memory and not Path(str(parsed.database)).is_file():
        return []
    engine = make_engine(url)
    try:
        with _db_errors(), engine.connect() as conn:
            if not inspect(conn).has_table(runs.name):
                return []
            return sorted(conn.execute(select(runs.c.id).where(runs.c.status.in_(statuses))).scalars())
    except sqlite3.Error as e:  # raised unwrapped by the connection pragmas
        raise RunStoreError(_t("runstore_sql.db_error", e=e)) from e
    finally:
        engine.dispose()


_STORES: dict[str, SqlRunStore] = {}
_STORES_GUARD = threading.Lock()


def store_for_url(url: str) -> SqlRunStore:
    """Store per DB URL (created once and migrated to ``head``, then reused)."""
    with _STORES_GUARD:
        store = _STORES.get(url)
        if store is None:
            engine = make_engine(url)
            try:
                migrate(engine)
            except SQLAlchemyError as e:
                engine.dispose()
                raise RunStoreError(
                    _t("runstore_sql.run_store_db_not_usable", v1=make_url(url).render_as_string(), e=e)
                ) from e
            store = _STORES[url] = SqlRunStore(engine)
        return store


def dispose_stores() -> None:
    """Close all cached stores (tests, process end)."""
    with _STORES_GUARD:
        for store in _STORES.values():
            store.engine.dispose()
        _STORES.clear()


__all__ = [
    "InvalidRecordError",
    "RecordRows",
    "SqlRunStore",
    "SqlSessionLog",
    "decode_records",
    "dispose_stores",
    "encode_record",
    "make_engine",
    "migrate",
    "peek_run_ids",
    "store_for_url",
]
