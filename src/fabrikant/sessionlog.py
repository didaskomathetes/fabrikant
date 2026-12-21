"""Durable session log (final schema, ADR 0002; ADR 0034 no. 7).

Append-only event store: events, artifacts and checkpoints per run (session = run), living
in the SQL run store (:class:`fabrikant.runstore_sql.SqlSessionLog`); status and times of the
session are those of the run. The JSON backend and its local ``sessionlog.db`` projection
were removed (#62); history from before arrives via ``fabrikant migrate-runs``, which still
reads the legacy ``sessionlog.db`` (:func:`db_path` gives its location).

Entries flow through the observability pipeline (ADR 0091 stage 2) and are redacted once, at
emit; :class:`SessionLogSink` writes them. Best effort: log errors never fail a run (ADR 0002,
invariant 5). A failed write warns once
per run — naming the error kind but never its text, which quotes the SQL parameters (event
content) — and drops the entry.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from . import config
from .i18n import t
from .observability import Correlation, Event, EventPipeline
from .runstore import STORE

if TYPE_CHECKING:
    from .runstore_sql import SqlSessionLog

_log = logging.getLogger(__name__)

#: Event kinds of the session-log sink (ADR 0091 stage 2): an event row, an artifact, a checkpoint.
SESSION_EVENT_KIND = "session.event"
SESSION_ARTIFACT_KIND = "session.artifact"
SESSION_CHECKPOINT_KIND = "session.checkpoint"
#: Event name written on every start and resume of a run (:meth:`SessionLog.start`).
RUN_START_EVENT = "run_start"


def db_path() -> Path:
    """Location of the legacy ``sessionlog.db`` — read-only migration source (#62)."""
    return (config.FABRIKANT_HOME / "sessionlog.db").resolve()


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


def _json_ready(data: dict) -> dict:
    """``data`` as plain JSON values (non-JSON objects stringified) so the emit redaction sees every string."""
    return json.loads(json.dumps(data, ensure_ascii=False, default=str))


def _dump(data: object) -> str:
    return json.dumps(data, ensure_ascii=False)


class SessionLogSink:
    """Session-log adapter of the observability pipeline (ADR 0091 stage 2).

    Writes the ``session.*`` events of one session into the SQL session log; other kinds are
    ignored. The events arrive already redacted (once, at emit) — the sink adds no redaction.
    Best effort (ADR 0002 invariant 5): a failed write warns once per session — naming the
    error kind, never its text — and drops the entry, so the pipeline never sees the error."""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._warned = False

    def write(self, op: Callable[[SqlSessionLog], object]) -> None:
        """Apply ``op`` to the session log; a failure warns once and drops the entry."""
        try:
            op(_sql_log())
        except Exception as e:
            message = t("sessionlog.session_log_write_failed", session_id=self.session_id, error=_error_kind(e))
            _log.log(logging.DEBUG if self._warned else logging.WARNING, message)
            self._warned = True

    def handle(self, event: Event) -> None:
        """Store one ``session.*`` event (event, artifact or checkpoint row)."""
        a, sid, ts = event.attributes, self.session_id, event.timestamp.isoformat()
        if event.kind == SESSION_EVENT_KIND:
            row = (a["seq"], ts, a["name"], a["step_name"], a["step_type"], a["status"], _dump(a["data"]))
            self.write(lambda log: log.event(sid, *row))
        elif event.kind == SESSION_ARTIFACT_KIND:
            self.write(lambda log: log.artifact(sid, a["step_name"], a["artifact_kind"], a["path"], ts))
        elif event.kind == SESSION_CHECKPOINT_KIND:
            row = (a["step_idx"], a["step_name"], a["status"], _dump(a["data"]))
            self.write(lambda log: log.checkpoint(sid, *row))


class SessionLog:
    """Map a fabrikant run (session) into the SQL session log.

    Used per run from the engine: start() → events/checkpoints/artifacts → finish(). Every
    entry is emitted as a ``session.*`` event through the observability pipeline (ADR 0091):
    redacted once at emit, written by :class:`SessionLogSink`. Pass the run's ``pipeline`` to
    share one event stream with the other sinks (run log); without one the log gets its own."""

    def __init__(
        self,
        session_id: str,
        project: str,
        loop: str,
        trigger: str = "",
        spec_hash: str = "",
        pipeline: EventPipeline | None = None,
    ):
        self.session_id = session_id
        self.project = project
        self.loop = loop
        self.trigger = trigger
        self.spec_hash = spec_hash
        self._seq = 0
        self._sink = SessionLogSink(session_id)
        self._pipeline = pipeline if pipeline is not None else EventPipeline()
        self._pipeline.add_sink(self._sink)
        self._correlation = Correlation(project=project, run_id=session_id, session=session_id)

    def _emit(self, kind: str, **attributes: object) -> None:
        self._pipeline.emit(Event(kind=kind, correlation=self._correlation, attributes=attributes))

    # -- public API
    def start(self) -> None:
        self._sink.write(lambda log: setattr(self, "_seq", log.last_seq(self.session_id)))
        self.event(RUN_START_EVENT, data={"loop": self.loop, "trigger": self.trigger})

    def event(self, kind: str, step_name: str = "", step_type: str = "", status: str = "", **data) -> None:
        self._seq += 1
        self._emit(
            SESSION_EVENT_KIND,
            seq=self._seq,
            name=kind,
            step_name=step_name,
            step_type=step_type,
            status=status,
            data=_json_ready(data),
        )

    def artifact(self, step_name: str, kind: str, path: str) -> None:
        self._emit(SESSION_ARTIFACT_KIND, step_name=step_name, artifact_kind=kind, path=str(path))

    def checkpoint(self, step_idx: int, step_name: str, status: str, **data) -> None:
        # Append-only (ADR invariant 1): on a step rerun the store keeps the old
        # checkpoint, the duplicate write is dropped.
        self._emit(
            SESSION_CHECKPOINT_KIND, step_idx=step_idx, step_name=step_name, status=status, data=_json_ready(data)
        )

    def finish(self, status: str) -> None:
        """The ``run_end`` event; the usage totals live in the ``step_done`` events (costs.py sums them)."""
        self.event("run_end", status=status)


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
    (once, at emit — ADR 0091); read errors → empty list."""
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


def last_run_start(session_id: str) -> str | None:
    """Timestamp of the latest ``run_start`` event of a session (its last start or resume).

    None when the session has no such event or the log is unreadable (best effort): callers
    fall back to the run record's ``started``."""
    try:
        return _sql_log().last_event_ts(session_id, RUN_START_EVENT)
    except Exception:
        return None


@dataclass(frozen=True)
class StepProgress:
    """Where an interrupted run stopped: the last completed step and the step in flight (``""`` = unknown/none)."""

    last_completed_step: str = ""
    running_step: str = ""


def step_progress(session_id: str) -> StepProgress:
    """Step progress of a session from its ``step_start``/``step_done`` events (best effort).

    A ``step_done`` as the newest step event means the run was between steps; a ``step_start``
    after the last ``step_done`` means the step was in flight when the process died. The newest
    ``step_done`` is queried separately when the run died mid-step: a resumed run repeats the
    paused step's ``step_start`` (two consecutive starts without a ``step_done`` between), which
    would hide the previous completed step from a fixed-size tail. Read errors and sessions
    without step events yield an empty :class:`StepProgress`."""
    try:
        log = _sql_log()
        tail = log.tail_events(session_id, ("step_start", "step_done"), 1)
        if not tail:
            return StepProgress()
        kind, step = tail[0]
        if kind == "step_done":
            return StepProgress(last_completed_step=step)
        done = log.tail_events(session_id, ("step_done",), 1)
    except Exception:
        return StepProgress()
    last = done[0][1] if done else ""
    return StepProgress(last_completed_step=last, running_step=step)


def interrupted_error(reason: str, session_id: str) -> str:
    """Reaper error text: ``reason`` plus the run's last completed/in-flight step when the session log knows it."""
    progress = step_progress(session_id)
    parts = []
    if progress.last_completed_step:
        parts.append(t("runs.interrupted_last_completed", step=progress.last_completed_step))
    if progress.running_step:
        parts.append(t("runs.interrupted_during", step=progress.running_step))
    return f"{reason} — {'; '.join(parts)}" if parts else reason
