"""Durable session log (final schema, ADR 0002; ADR 0034 no. 7).

Append-only event store: events, artifacts and checkpoints per run (session = run), living
in the SQL run store (:class:`fabrikant.runstore_sql.SqlSessionLog`); status and times of the
session are those of the run. The JSON backend and its local ``sessionlog.db`` projection
were removed (#62); history from before arrives via ``fabrikant migrate-runs``, which still
reads the legacy ``sessionlog.db`` (:func:`db_path` gives its location).

Best effort: log errors never fail a run (ADR 0002, invariant 5). A failed write warns once
per run — naming the error kind but never its text, which quotes the SQL parameters (event
content) — and drops the entry.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from . import config
from .i18n import t
from .runstore import STORE
from .secrets import _redact

if TYPE_CHECKING:
    from .runstore_sql import SqlSessionLog

_log = logging.getLogger(__name__)


def db_path() -> Path:
    """Location of the legacy ``sessionlog.db`` — read-only migration source (#62)."""
    return (config.FABRIKANT_HOME / "sessionlog.db").resolve()


def _ts() -> str:
    return datetime.now(UTC).isoformat()


def _sql_log() -> SqlSessionLog:
    """Session log of the SQL run store (resolved at call time; tests swap the DB URL)."""
    return STORE.backend().session_log


def _error_kind(error: BaseException) -> str:
    """Name a store error without its message: SQLAlchemy and driver texts quote the SQL parameters."""
    root = error
    while root.__cause__ is not None:
        root = root.__cause__
    driver = getattr(root, "orig", None) or root
    parts = [type(error).__name__]
    if driver is not error:
        parts.append(type(driver).__name__)
    constraint = getattr(getattr(driver, "diag", None), "constraint_name", None)
    if constraint:
        parts.append(f"constraint {constraint}")
    return ", ".join(parts)


class SessionLog:
    """Map a fabrikant run (session) into the SQL session log.

    Used per run from the engine: start() → events/checkpoints/artifacts →
    finish(). All writes go through _redact; exceptions are swallowed
    (best effort, ADR 0002 invariant 5): a failed write warns once per run and
    drops the entry."""

    def __init__(self, session_id: str, project: str, loop: str, trigger: str = "", spec_hash: str = ""):
        self.session_id = session_id
        self.project = project
        self.loop = loop
        self.trigger = trigger
        self.spec_hash = spec_hash
        self._seq = 0
        self._warned = False

    def _exec(self, op: Callable[[SqlSessionLog], object]) -> None:
        """Apply ``op`` to the session log; a failure warns once and drops the entry."""
        try:
            op(_sql_log())
        except Exception as e:
            message = t(
                "sessionlog.session_log_write_failed",
                session_id=self.session_id,
                error=_error_kind(e),
            )
            _log.log(logging.DEBUG if self._warned else logging.WARNING, message)
            self._warned = True

    # -- public API
    def start(self) -> None:
        self._exec(lambda log: setattr(self, "_seq", log.last_seq(self.session_id)))
        self.event("run_start", data={"loop": self.loop, "trigger": self.trigger})

    def event(self, kind: str, step_name: str = "", step_type: str = "", status: str = "", **data) -> None:
        self._seq += 1
        blob = json.dumps(data, ensure_ascii=False, default=str)
        seq, ts, name, stype, payload = self._seq, _ts(), _redact(step_name), _redact(step_type), _redact(blob)
        self._exec(lambda log: log.event(self.session_id, seq, ts, kind, name, stype, status, payload))

    def artifact(self, step_name: str, kind: str, path: str) -> None:
        name, akind, apath, ts = _redact(step_name), _redact(kind), _redact(str(path)), _ts()
        self._exec(lambda log: log.artifact(self.session_id, name, akind, apath, ts))

    def checkpoint(self, step_idx: int, step_name: str, status: str, **data) -> None:
        # Append-only (ADR invariant 1): on a step rerun the store keeps the old
        # checkpoint, the duplicate write is dropped.
        blob = json.dumps(data, ensure_ascii=False, default=str)
        name, payload = _redact(step_name), _redact(blob)
        self._exec(lambda log: log.checkpoint(self.session_id, step_idx, name, status, payload))

    def set_status(self, status: str) -> None:
        """No-op: in the SQL store the session status is the run status."""

    def finish(self, status: str) -> None:
        """The ``run_end`` event; the totals come from the step_done events (:func:`session_totals`)."""
        self.event("run_end", status=status)


def session_totals(session_id: str) -> dict:
    """Aggregates from step_done events (usage per step) — the only
    total source, so agent runs are not counted twice
    (cost events are telemetry, not a summand). Read errors → zeros."""
    try:
        tin = tout = 0
        cost = 0.0
        for blob in _sql_log().event_data(session_id, "step_done"):
            d = json.loads(blob)
            u = d.get("usage") or {}
            tin += int(u.get("prompt_tokens", 0))
            tout += int(u.get("completion_tokens", 0))
            cost += float(u.get("cost_usd", 0.0))
        return {"tokens_in": tin, "tokens_out": tout, "cost_usd": cost}
    except Exception:
        return {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}


# Agent-turn events of the transcript → role (user = prompt, tool = tool call).
TRANSCRIPT_ROLES = {"prompt": "user", "tool_call": "tool", "message": "assistant"}
TRANSCRIPT_PAGE = 500  # Default page size (lazy loading)


@dataclass(frozen=True)
class TranscriptEntry:
    """An agent turn in the transcript.

    role: ``user`` (prompt), ``assistant`` (answer) or ``tool`` (tool call).
    text: prompt/answer text (``user``/``assistant`` only).
    tool: tool payload (``tool`` only; name or full part)."""

    id: int
    ts: str
    role: str
    step: str | None
    text: str | None = None
    tool: object = None

    @classmethod
    def from_row(cls, eid: int, ts: str, kind: str, step: str | None, blob: str) -> TranscriptEntry:
        """Store event row → entry; broken JSON → empty content."""
        try:
            data = json.loads(blob)
        except ValueError:
            data = {}
        base = cls(eid, ts, TRANSCRIPT_ROLES[kind], step)
        if kind == "tool_call":
            return replace(base, tool=data.get("tool", {}))
        return replace(base, text=data.get("text", ""))

    def to_dict(self) -> dict:
        """JSON form for the API (``text`` or ``tool`` depending on the role)."""
        out: dict = {"id": self.id, "ts": self.ts, "role": self.role, "step": self.step}
        if self.role == TRANSCRIPT_ROLES["tool_call"]:
            out["tool"] = self.tool
        else:
            out["text"] = self.text
        return out


def transcript(session_id: str, after: int = 0, limit: int = TRANSCRIPT_PAGE) -> list[TranscriptEntry]:
    """Agent turns of a session (prompt, tool calls, answers) in order.

    Paginated via the event ``id`` (``after`` = last known id). Contents are redacted at write time
    (``_redact``); read errors → empty list."""
    try:
        kinds = tuple(TRANSCRIPT_ROLES)
        rows = _sql_log().events(session_id, after, kinds, max(1, limit))
    except Exception:  # read errors (store, configuration) → empty list
        return []
    return [TranscriptEntry.from_row(*row) for row in rows]


def session_log_dump(session_id: str) -> dict:
    """Session log of a session as a dict (``events``/``checkpoints``/``artifacts``) from the store.

    Read errors → empty log (best effort like the other read accesses)."""
    try:
        return _sql_log().dump(session_id)
    except Exception:
        return {"events": [], "checkpoints": [], "artifacts": []}
