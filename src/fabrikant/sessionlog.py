"""Durable session log (final schema, ADR 0002; ADR 0034 no. 7).

Append-only event store: events, artifacts, checkpoints per run (session = run).

- JSON run store (default until #278): own SQLite file ``sessionlog.db`` with
  table ``sessions`` as a projection of the run record.
- SQL run store (``FABRIKANT_RUN_STORE=sql``): the log lives in the same store
  (:class:`fabrikant.runstore_sql.SqlSessionLog`); status and times of the session
  are those of the run, ``set_status``/``finish_orphaned_run`` are dropped.

Best effort: log errors never fail a run (ADR 0002, invariant 5). A record the SQL
store rejects goes to the local SQLite log under its own key
(:func:`fallback_key`), so it cannot mix with history the JSON store wrote there.
The readers merge those records into the store's; the first failure of a run is
logged as a warning that names the error but never its text, which quotes the
SQL parameters (event content).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from . import config
from .i18n import t
from .runstore import STORE, RunStore
from .secrets import _redact

if TYPE_CHECKING:
    from .runstore_sql import SqlSessionLog

SCHEMA_VERSION = 1

FALLBACK_PREFIX = "sql-fallback/"
FALLBACK_STATUS = "fallback"  # never 'running': nothing ever closes these rows
# Added to the local ids of fallback records so they sort after, and never collide with, the store's.
FALLBACK_ID_BASE = 2**40  # still an exact integer for the web UI (< 2**53)

_log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id   TEXT PRIMARY KEY,
    project      TEXT NOT NULL,
    loop         TEXT NOT NULL,
    trigger      TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL,
    spec_hash    TEXT NOT NULL DEFAULT '',
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    tokens_in    INTEGER NOT NULL DEFAULT 0,
    tokens_out   INTEGER NOT NULL DEFAULT 0,
    cost_usd     REAL NOT NULL DEFAULT 0,
    source       TEXT NOT NULL DEFAULT 'native'
);
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL REFERENCES sessions(session_id),
    seq         INTEGER NOT NULL,
    ts          TEXT NOT NULL,
    kind        TEXT NOT NULL,
    step_name   TEXT NOT NULL DEFAULT '',
    step_type   TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT '',
    data        TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, seq);
CREATE TABLE IF NOT EXISTS artifacts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL REFERENCES sessions(session_id),
    step_name   TEXT NOT NULL DEFAULT '',
    kind        TEXT NOT NULL,
    path        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checkpoints (
    session_id  TEXT NOT NULL REFERENCES sessions(session_id),
    step_idx    INTEGER NOT NULL,
    step_name   TEXT NOT NULL,
    status      TEXT NOT NULL,
    data        TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (session_id, step_idx)
);
"""

_conn: sqlite3.Connection | None = None
_conn_guard = threading.Lock()


def db_path() -> Path:
    return Path(os.environ.get("FABRIKANT_SESSIONLOG", str(config.FABRIKANT_HOME / "sessionlog.db"))).resolve()


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Global connection (homelab scale) + WAL. Tests swap it via
    monkeypatch.setattr(sessionlog, "_conn", …)."""
    global _conn
    with _conn_guard:
        if _conn is None:
            p = path or db_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(str(p), check_same_thread=False)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA foreign_keys=ON")
            c.executescript(_SCHEMA)
            c.commit()
            _conn = c
        return _conn


def _ts() -> str:
    return datetime.now(UTC).isoformat()


def _sql_log() -> SqlSessionLog | None:
    """Session log of the SQL run store if it is active; otherwise None (file ``sessionlog.db``)."""
    if config.run_store_backend() != config.RUN_STORE_SQL:
        return None
    return STORE.backend().session_log


def fallback_key(session_id: str) -> str:
    """Key of the local records of a run whose writes the SQL store rejected."""
    return FALLBACK_PREFIX + session_id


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


def _local_rows(sql: str, params: tuple) -> list[tuple]:
    """Rows of the local log; a missing file yields none and is NOT created."""
    if _conn is None and not db_path().is_file():
        return []
    c = connect()
    with _conn_guard:
        return c.execute(sql, params).fetchall()


class SessionLog:
    """Map a fabrikant run (session) into the log.

    Used per run from the engine: start() → events/checkpoints/artifacts →
    finish(). All writes go through _redact; exceptions are swallowed
    (best effort, ADR 0002 invariant 5).
    """

    def __init__(self, session_id: str, project: str, loop: str, trigger: str = "", spec_hash: str = ""):
        self.session_id = session_id
        self.project = project
        self.loop = loop
        self.trigger = trigger
        self.spec_hash = spec_hash
        self._seq = 0
        self._warned = False

    # -- interne helper
    def _insert_session(self, key: str, status: str) -> None:
        self._exec(
            "INSERT OR IGNORE INTO sessions (session_id, project, loop, trigger, status, spec_hash, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (key, self.project, self.loop, self.trigger, status, self.spec_hash, _ts()),
        )

    def _exec(self, sql: str, params: tuple = ()) -> None:
        try:
            c = connect()
            with _conn_guard:
                c.execute(sql, params)
                c.commit()
        except Exception:
            pass  # best effort: no log error fells a run

    def _last_local_seq(self, key: str) -> int:
        try:
            rows = _local_rows("SELECT COALESCE(MAX(seq), 0) FROM events WHERE session_id=?", (key,))
        except Exception:
            return 0
        return int(rows[0][0]) if rows else 0

    def _store(self, op: Callable[[SqlSessionLog], object]) -> str | None:
        """Run ``op`` on the SQL session log if that store is active (best effort).

        None: the store took it. Otherwise the key to record it under locally:
        the run id with the JSON store, :func:`fallback_key` after a failure."""
        try:
            log = _sql_log()
            if log is None:
                return self.session_id
            op(log)
        except Exception as e:
            return self._fall_back(e)
        return None

    def _fall_back(self, error: Exception) -> str:
        """Prepare the local fallback; warn on the run's first failure only (a broken store fails every write)."""
        message = t(
            "sessionlog.fabrikant_sessionlog_sql_write_failed",
            session_id=self.session_id,
            error=_error_kind(error),
            path=db_path(),
        )
        _log.log(logging.DEBUG if self._warned else logging.WARNING, message)
        self._warned = True
        key = fallback_key(self.session_id)
        self._insert_session(key, FALLBACK_STATUS)
        return key

    # -- public API
    def start(self) -> None:
        def _resume_seq(log: SqlSessionLog) -> None:
            fallback = self._last_local_seq(fallback_key(self.session_id))
            self._seq = max(log.last_seq(self.session_id), fallback)

        key = self._store(_resume_seq)  # None: Session = Run, status/times are in the run record
        if key is not None:
            # Resume: attach the counter to the last event (no duplicate seqs),
            # status back to running (INSERT OR IGNORE would otherwise leave needs_approval
            # from the old run standing).
            self._seq = self._last_local_seq(key)
            if key == self.session_id:
                self._insert_session(key, "running")
                self.set_status("running")
        self.event("run_start", data={"loop": self.loop, "trigger": self.trigger})

    def event(self, kind: str, step_name: str = "", step_type: str = "", status: str = "", **data) -> None:
        self._seq += 1
        blob = json.dumps(data, ensure_ascii=False, default=str)
        seq, ts, name, stype, payload = self._seq, _ts(), _redact(step_name), _redact(step_type), _redact(blob)
        key = self._store(lambda log: log.event(self.session_id, seq, ts, kind, name, stype, status, payload))
        if key is None:
            return
        self._exec(
            "INSERT INTO events (session_id, seq, ts, kind, step_name, step_type, status, data) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (key, seq, ts, kind, name, stype, status, payload),
        )

    def artifact(self, step_name: str, kind: str, path: str) -> None:
        name, akind, apath, ts = _redact(step_name), _redact(kind), _redact(str(path)), _ts()
        key = self._store(lambda log: log.artifact(self.session_id, name, akind, apath, ts))
        if key is None:
            return
        self._exec(
            "INSERT INTO artifacts (session_id, step_name, kind, path, created_at) VALUES (?, ?, ?, ?, ?)",
            (key, name, akind, apath, ts),
        )

    def checkpoint(self, step_idx: int, step_name: str, status: str, **data) -> None:
        # Plain INSERT (append-only, ADR invariant 1): on a step rerun
        # the old checkpoint is kept, the duplicate insert is swallowed.
        blob = json.dumps(data, ensure_ascii=False, default=str)
        name, payload = _redact(step_name), _redact(blob)
        key = self._store(lambda log: log.checkpoint(self.session_id, step_idx, name, status, payload))
        if key is None:
            return
        self._exec(
            "INSERT INTO checkpoints (session_id, step_idx, step_name, status, data) VALUES (?, ?, ?, ?, ?)",
            (key, step_idx, name, status, payload),
        )

    def set_status(self, status: str) -> None:
        """Status update without run_end (e.g. needs_approval — the session continues).

        In the SQL store the session status is the run status (nothing to do)."""
        if self._store(lambda log: None) is None:
            return
        self._exec("UPDATE sessions SET status=? WHERE session_id=?", (status, self.session_id))

    def finish(self, status: str, tokens_in: int = 0, tokens_out: int = 0, cost_usd: float = 0.0) -> None:
        self.event("run_end", status=status)
        if self._store(lambda log: None) is None:  # Status/end are in the run, sums from step_done events
            return
        self._exec(
            "UPDATE sessions SET status=?, finished_at=?, tokens_in=?, tokens_out=?, cost_usd=? WHERE session_id=?",
            (status, _ts(), int(tokens_in), int(tokens_out), float(cost_usd), self.session_id),
        )


def finish_orphaned_run(session_id: str, finished_at: str) -> None:
    """Mark a run abandoned by a server restart as finished in the projection.

    In the SQL store the projection is dropped: the reap ended the run itself."""
    with contextlib.suppress(Exception):
        if _sql_log() is not None:
            return
    try:
        c = connect()
        with _conn_guard:
            c.execute(
                "UPDATE sessions SET status='error', finished_at=? WHERE session_id=? AND status='running'",
                (finished_at, session_id),
            )
            c.commit()
    except sqlite3.Error as e:
        # best effort: no log error fells a run — but not silently
        print(t("sessionlog.fabrikant_sessionlog_orphan_run_not", session_id=session_id, e=e))


def session_totals(session_id: str) -> dict:
    """Aggregates from step_done events (usage per step) — the only
    total source, so agent runs are not counted twice
    (cost events are telemetry, not a summand)."""
    row = _fetch_totals(session_id)
    return row or {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}


def _fallback_events(log: SqlSessionLog, session_id: str) -> list[dict]:
    """The run's events that only the local fallback has, in the store's row shape.

    An event whose ``seq`` the store holds is left out: its commit succeeded
    although the write reported a failure."""
    events = _local_events(fallback_key(session_id))
    if not events:
        return []
    stored = log.seqs(session_id)
    return [{**e, "id": FALLBACK_ID_BASE + e["id"], "session_id": session_id} for e in events if e["seq"] not in stored]


def _step_done_blobs(session_id: str) -> list[str]:
    log = _sql_log()
    if log is None:
        events = _local_events(session_id)
        return [e["data"] for e in events if e["kind"] == "step_done"]
    fallback = [e["data"] for e in _fallback_events(log, session_id) if e["kind"] == "step_done"]
    return log.event_data(session_id, "step_done") + fallback


def _fetch_totals(session_id: str) -> dict | None:
    try:
        tin = tout = 0
        cost = 0.0
        for blob in _step_done_blobs(session_id):
            d = json.loads(blob)
            u = d.get("usage") or {}
            tin += int(u.get("prompt_tokens", 0))
            tout += int(u.get("completion_tokens", 0))
            cost += float(u.get("cost_usd", 0.0))
        return {"tokens_in": tin, "tokens_out": tout, "cost_usd": cost}
    except Exception:
        return None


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
        """SQLite-Event-Zeile → Eintrag; defektes JSON → leerer Inhalt."""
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


def _transcript_rows(log: SqlSessionLog | None, session_id: str, after: int, limit: int) -> list[tuple]:
    """(id, ts, kind, step_name, data) after the cursor: the store's turns, then the fallback's."""
    kinds = tuple(TRANSCRIPT_ROLES)
    if log is None:
        sql = (
            "SELECT id, ts, kind, step_name, data FROM events "  # nosec B608 # only ? placeholders
            f"WHERE session_id=? AND id>? AND kind IN ({','.join('?' * len(kinds))}) ORDER BY id LIMIT ?"
        )
        return _local_rows(sql, (session_id, after, *kinds, limit))
    rows = log.events(session_id, after, kinds, limit) if after < FALLBACK_ID_BASE else []
    if len(rows) < limit:
        rows += [
            (e["id"], e["ts"], e["kind"], e["step_name"], e["data"])
            for e in _fallback_events(log, session_id)
            if e["id"] > after and e["kind"] in kinds
        ]
    return rows[:limit]


def transcript(session_id: str, after: int = 0, limit: int = TRANSCRIPT_PAGE) -> list[TranscriptEntry]:
    """Agent turns of a session (prompt, tool calls, answers) in order.

    Paginated via the event ``id`` (``after`` = last known id). Turns the SQL store
    rejected follow the stored ones. Contents are redacted at write time
    (``_redact``); read errors → empty list."""
    try:
        rows = _transcript_rows(_sql_log(), session_id, after, max(1, limit))
    except Exception:  # Lesefehler (Datei-DB, Store, Konfiguration) → leere Liste
        return []
    return [TranscriptEntry.from_row(*row) for row in rows]


_DUMP_EVENT_COLS = ("id", "session_id", "seq", "ts", "kind", "step_name", "step_type", "status", "data")
_DUMP_ARTIFACT_COLS = ("id", "session_id", "step_name", "kind", "path", "created_at")
_DUMP_CHECKPOINT_COLS = ("session_id", "step_idx", "step_name", "status", "data")


def _local_table(table: str, columns: tuple[str, ...], key: str, order: str) -> list[dict]:
    """Rows of one local table as dicts (``table``, ``columns`` and ``order`` are constants of this module)."""
    sql = f"SELECT {', '.join(columns)} FROM {table} WHERE session_id=? ORDER BY {order}"  # nosec B608
    return [dict(zip(columns, row, strict=True)) for row in _local_rows(sql, (key,))]


def _local_events(key: str) -> list[dict]:
    return _local_table("events", _DUMP_EVENT_COLS, key, "id")


def _local_dump(key: str) -> dict:
    return {
        "events": _local_events(key),
        "checkpoints": _local_table("checkpoints", _DUMP_CHECKPOINT_COLS, key, "step_idx"),
        "artifacts": _local_table("artifacts", _DUMP_ARTIFACT_COLS, key, "id"),
    }


def _merged_dump(log: SqlSessionLog, session_id: str) -> dict:
    """The store's log of a run plus what only the local fallback has."""
    dump = log.dump(session_id)
    local = _local_dump(fallback_key(session_id))
    stored_steps = {c["step_idx"] for c in dump["checkpoints"]}
    dump["events"] += _fallback_events(log, session_id)
    dump["checkpoints"] += [
        {**c, "session_id": session_id} for c in local["checkpoints"] if c["step_idx"] not in stored_steps
    ]
    dump["artifacts"] += [{**a, "id": FALLBACK_ID_BASE + a["id"], "session_id": session_id} for a in local["artifacts"]]
    return dump


def session_log_dump(session_id: str) -> dict:
    """Session log of a session as a dict (``events``/``checkpoints``/``artifacts``), both backends.

    SQL backend: reads the run store and the local fallback. JSON backend: reads
    ``sessionlog.db`` — a missing file yields an empty log and is NOT created.
    Read errors → empty log (best effort like the other read accesses)."""
    try:
        log = _sql_log()
        return _local_dump(session_id) if log is None else _merged_dump(log, session_id)
    except Exception:
        return {"events": [], "checkpoints": [], "artifacts": []}


# ---------------------------------------------------------------- Importer
def import_runs(runs_dir: Path) -> int:
    """P0 run JSONs → SQLite (ADR 0002, invariant 4). Idempotent:
    existing sessions (native) are skipped. Best effort:
    connect error → 0, broken records are skipped, commit per
    record (an error loses only the record in progress). → imported count.
    Superseded by the import into the SQL store (#278)."""
    try:
        c = connect()
    except Exception:
        return 0
    imported = 0
    try:  # Read run JSON only via the (JSON) store; it skips broken records
        records = RunStore(runs_dir).load_records()
    except OSError:
        return 0
    for rec in sorted(records, key=lambda r: (r["project"], str(r.get("id", "")))):
        sid = rec.get("id")
        if not sid:
            continue
        try:
            with _conn_guard:
                if c.execute("SELECT 1 FROM sessions WHERE session_id=?", (sid,)).fetchone():
                    continue
                tin = tout = 0
                cost = 0.0
                for s in rec.get("steps", []):
                    u = s.get("usage") or {}
                    tin += int(u.get("prompt_tokens", 0))
                    tout += int(u.get("completion_tokens", 0))
                    cost += float(u.get("cost_usd", 0.0))
                c.execute(
                    "INSERT INTO sessions (session_id, project, loop, trigger, status, spec_hash, started_at, "
                    "finished_at, tokens_in, tokens_out, cost_usd, source) VALUES (?,?,?,?,?,?,?,?,?,?,?,'import')",
                    (
                        sid,
                        rec.get("project", ""),
                        rec.get("loop", ""),
                        rec.get("trigger", ""),
                        rec.get("status", ""),
                        rec.get("spec_hash", ""),
                        rec.get("started", ""),
                        rec.get("finished", ""),
                        tin,
                        tout,
                        cost,
                    ),
                )
                for i, s in enumerate(rec.get("steps", [])):
                    st = s.get("status", "")
                    c.execute(
                        "INSERT INTO events (session_id, seq, ts, kind, step_name, step_type, status, data) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (
                            sid,
                            i + 1,
                            rec.get("started", ""),
                            "step_done",
                            _redact(s.get("name", "")),
                            s.get("type", ""),
                            st,
                            _redact(
                                json.dumps({"duration_s": s.get("duration_s"), "usage": s.get("usage")}, default=str)
                            ),
                        ),
                    )
                    if st == "pass":
                        c.execute(
                            "INSERT INTO checkpoints (session_id, step_idx, step_name, status, data) VALUES (?,?,?,?,?)",
                            (
                                sid,
                                i,
                                _redact(s.get("name", "")),
                                "pass",
                                _redact(
                                    json.dumps(
                                        {"duration_s": s.get("duration_s"), "usage": s.get("usage")}, default=str
                                    )
                                ),
                            ),
                        )
                c.commit()
            imported += 1
        except Exception:
            continue
    return imported
