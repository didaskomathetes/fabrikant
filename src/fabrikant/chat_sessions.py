"""Stored chat sessions: who owns them, their turns and the turns' running state (#740).

A session belongs to one owner (:func:`owner_of`) and one project scope. A turn is one user message and its answer;
a session runs one turn at a time. Everything lives in the run-store database, so a server restart or a second
replica loses nothing:

- **Running state** is the turn's ``status``. The server process that answers a turn renews its ``heartbeat``
  (:meth:`ChatSessionStore.check_in`); an active turn without one for :data:`TURN_STALE_S` lost its process: it reads
  as ``failed`` and no longer blocks the session.
- **Cancel** sets the status to ``cancelled`` in the database, from any process. The answering process sees it at its
  next check-in, stops, and its late result is dropped (:meth:`ChatSessionStore.finish` only ends an active turn).

Text is masked before it is written (:func:`stored_text`), with the redaction of everything fabrikant hands to an
agent. A session that does not exist and one of another owner give the same error.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from sqlalchemy import RowMapping, and_, delete, func, insert, or_, select, update

from . import config
from .auth import Principal
from .context import _cap
from .decisions.store import utc_now
from .i18n import t
from .runmodel import ACTIVE_CHAT_TURNS, ChatTurnStatus
from .runschema import chat_sessions as sessions_table
from .runschema import chat_tool_calls as calls_table
from .runschema import chat_turns as turns_table
from .runstore import RunStoreError
from .secrets import redact_for_agent

if TYPE_CHECKING:  # pragma: no cover
    from .runs.store_state import RunStateHost

_logger = logging.getLogger(__name__)

SESSION_PREFIX = "cs_"
TURN_PREFIX = "ct_"
ID_HEX_BYTES = 12
_SESSION_ID_RE = re.compile(rf"{SESSION_PREFIX}[0-9a-f]{{{2 * ID_HEX_BYTES}}}")
#: Owner of the sessions of a server without authentication (everyone who reaches it is the local operator).
LOCAL_OWNER = "local"
#: An active turn whose process has not checked in for this long is lost. Measured with the
#: database's clock (:func:`_clock`), and in both directions, in case that clock was set back.
TURN_STALE_S = 30.0
TITLE_MAX_CHARS = 80
#: Characters stored of a tool call's arguments and of its result: the call is a trace, not a copy of the output.
CALL_ARGUMENTS_MAX_CHARS = 2_000
CALL_RESULT_MAX_CHARS = 4_000
DEFAULT_PAGE = 50
MAX_PAGE = 200

_ACTIVE = [str(s) for s in ACTIVE_CHAT_TURNS]


class ChatSessionError(Exception):
    """A refused session operation; ``status`` is the HTTP status the API answers with."""

    status = 400


class SessionNotFound(ChatSessionError):
    """No such session for this owner (another owner's session is not told apart)."""

    status = 404


class SessionConflict(ChatSessionError):
    """The session runs a turn already, or belongs to another project."""

    status = 409


def owner_of(who: Principal | None, *, via_token: bool = False) -> str:
    """The owner key of a caller. Namespaced, so an OIDC user, the API token or the local operator never reaches the
    sessions of a local user of the same name. An OIDC user is known by the permanent identity, not by the name: the
    IdP can change a name and give it to someone else."""
    if who is None:
        return LOCAL_OWNER
    if via_token:
        return f"api:{who.name}"
    if who.external:
        if not who.subject:
            raise ValueError("OIDC session without a subject")  # never fall back to the name
        return f"oidc:{who.subject}"
    return f"user:{who.name}"


def stored_text(text: str) -> str:
    """``text`` as it is stored: masked, and without what a database text column cannot hold (NUL, lone surrogates)."""
    clean = text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    return redact_for_agent(clean)


@dataclass(frozen=True)
class ToolCall:
    """One stored tool call of a turn: JSON arguments and result, masked and cut."""

    tool: str
    arguments: str
    result: str
    error: bool
    called_at: str

    def to_payload(self) -> dict[str, Any]:
        """JSON form for the API."""
        return {
            "tool": self.tool,
            "arguments": self.arguments,
            "result": self.result,
            "error": self.error,
            "called_at": self.called_at,
        }


@dataclass(frozen=True)
class ChatTurn:
    """One stored turn. ``command``: the message was a chat command, not a question to the copilot; ``project``: the
    session's scope, set on the turn :meth:`ChatSessionStore.begin` returns."""

    id: str
    session_id: str
    seq: int
    req_id: str
    status: ChatTurnStatus
    message: str
    started_at: str
    answer: str | None = None
    command: bool = False
    finished_at: str | None = None
    calls: tuple[ToolCall, ...] = ()
    project: str = ""

    def to_payload(self) -> dict[str, Any]:
        """JSON form for the API."""
        return {
            "id": self.id,
            "req_id": self.req_id,
            "status": str(self.status),
            "command": self.command,
            "message": self.message,
            "answer": self.answer,
            "tool_calls": [call.to_payload() for call in self.calls],
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass(frozen=True)
class ChatSession:
    """One stored session. ``running``: a turn is being answered now."""

    id: str
    owner: str
    project: str
    title: str
    created_at: str
    updated_at: str
    running: bool = False

    def to_payload(self) -> dict[str, Any]:
        """JSON form for the API (without the owner: it is always the caller)."""
        return {
            "id": self.id,
            "project": self.project,
            "title": self.title,
            "running": self.running,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class SessionPage:
    """One page of a session list and the cursor of the next one (``None``: the last page)."""

    items: list[ChatSession] = field(default_factory=list)
    next_cursor: str | None = None


def _new_id(prefix: str) -> str:
    return prefix + secrets.token_hex(ID_HEX_BYTES)


def _title(message: str) -> str:
    """The first line of the (masked) first message, cut."""
    line = next((ln.strip() for ln in message.splitlines() if ln.strip()), "")
    return line if len(line) <= TITLE_MAX_CHARS else line[: TITLE_MAX_CHARS - 1] + "…"


def _clock(conn: Any) -> float:
    """Now, in epoch seconds, by the clock all server processes share: PostgreSQL's. A SQLite file has one host."""
    if conn.dialect.name != "postgresql":
        return time.time()
    return float(conn.execute(select(func.extract("epoch", func.clock_timestamp()))).scalar_one())


def _lost(row: RowMapping, now: float) -> bool:
    """Whether an active turn's process is gone (no heartbeat for :data:`TURN_STALE_S`)."""
    return row["status"] in _ACTIVE and abs(now - row["heartbeat"]) > TURN_STALE_S


def _turn(row: RowMapping, now: float, calls: Sequence[ToolCall] = ()) -> ChatTurn:
    return ChatTurn(
        id=row["id"],
        session_id=row["session_id"],
        seq=row["seq"],
        req_id=row["req_id"],
        status=ChatTurnStatus.FAILED if _lost(row, now) else ChatTurnStatus(row["status"]),
        message=row["message"],
        started_at=row["started_at"],
        answer=row["answer"],
        command=bool(row["command"]),
        finished_at=row["finished_at"],
        calls=tuple(calls),
    )


def _session(row: RowMapping, *, running: bool) -> ChatSession:
    return ChatSession(
        id=row["id"],
        owner=row["owner"],
        project=row["project"],
        title=row["title"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        running=running,
    )


def _encode_cursor(session: ChatSession) -> str:
    return base64.urlsafe_b64encode(json.dumps([session.updated_at, session.id]).encode()).decode()


def _decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        at, session_id = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except (binascii.Error, ValueError, TypeError) as e:
        raise ChatSessionError(t("decisions.bad_cursor")) from e
    if not isinstance(at, str) or not isinstance(session_id, str) or stored_text(at + session_id) != at + session_id:
        raise ChatSessionError(t("decisions.bad_cursor"))
    return at, session_id


class ChatSessionStore:
    """Sessions and turns on the SQL run store's engine (shares its transactions and migrations)."""

    def __init__(self, sql_store: RunStateHost):
        self._sql = sql_store

    # ---------------------------------------------------------------- the running turn

    def begin(
        self, owner: str, message: str, *, req_id: str, project: str = "", session_id: str | None = None
    ) -> ChatTurn:
        """Start a turn: in ``session_id``, or in a new session with the scope ``project``.

        :class:`SessionNotFound` for a session ``owner`` does not have; :class:`SessionConflict` while the session's
        previous turn runs, or if ``project`` is given and is not the session's."""
        text, project, now = stored_text(message), stored_text(project), utc_now()
        with self._sql.write_tx() as conn:
            if session_id is None:
                session_id = _new_id(SESSION_PREFIX)
                values = {"id": session_id, "owner": owner, "project": project, "title": _title(text)}
                conn.execute(insert(sessions_table).values(created_at=now, updated_at=now, **values))
            else:
                # The row lock serializes the turns of a session between processes (SQLite: the write transaction).
                session = self._owned(conn, owner, session_id, lock=True)
                if project and project != session["project"]:
                    raise SessionConflict(t("chat.session_other_project", project=session["project"] or "-"))
                project = session["project"]
                self._settle_active(conn, session_id)
                conn.execute(update(sessions_table).where(sessions_table.c.id == session_id).values(updated_at=now))
            last = conn.execute(
                select(func.max(turns_table.c.seq)).where(turns_table.c.session_id == session_id)
            ).scalar()
            turn = ChatTurn(
                id=_new_id(TURN_PREFIX),
                session_id=session_id,
                seq=(last or 0) + 1,
                req_id=stored_text(req_id),
                status=ChatTurnStatus.RUNNING,
                message=text,
                started_at=now,
                project=project,
            )
            conn.execute(
                insert(turns_table).values(
                    id=turn.id,
                    session_id=turn.session_id,
                    seq=turn.seq,
                    req_id=turn.req_id,
                    status=str(turn.status),
                    message=turn.message,
                    heartbeat=_clock(conn),
                    started_at=turn.started_at,
                )
            )
        return turn

    @staticmethod
    def _settle_active(conn: Any, session_id: str) -> None:
        """Refuse while a turn runs; one whose process is gone is recorded ``failed``."""
        active = and_(turns_table.c.session_id == session_id, turns_table.c.status.in_(_ACTIVE))
        row = conn.execute(select(turns_table).where(active)).mappings().first()
        if row is None:
            return
        if not _lost(row, _clock(conn)):
            raise SessionConflict(t("chat.session_busy"))
        conn.execute(update(turns_table).where(active).values(status=str(ChatTurnStatus.FAILED), finished_at=utc_now()))

    def check_in(self, turn_id: str, *, beat: bool = False) -> bool:
        """Whether the turn is still active (not cancelled, not deleted with its session); ``beat`` renews its
        heartbeat."""
        active = and_(turns_table.c.id == turn_id, turns_table.c.status.in_(_ACTIVE))
        if beat:
            with self._sql.write_tx() as conn:
                return conn.execute(update(turns_table).where(active).values(heartbeat=_clock(conn))).rowcount > 0
        with self._sql.read_tx() as conn:
            return conn.execute(select(turns_table.c.id).where(active)).first() is not None

    def finish(self, turn_id: str, status: ChatTurnStatus, answer: str, *, command: bool = False) -> bool:
        """End an active turn with its answer. ``False`` if it is no longer active (cancelled or deleted meanwhile):
        the answer is dropped."""
        now = utc_now()
        with self._sql.write_tx() as conn:
            # Session before turn, the lock order of `begin` and `delete`: the other way round, storing an answer and
            # deleting its session could deadlock (PostgreSQL).
            session_id = conn.execute(select(turns_table.c.session_id).where(turns_table.c.id == turn_id)).scalar()
            mine = sessions_table.c.id == session_id
            if conn.execute(select(sessions_table.c.id).where(mine).with_for_update()).first() is None:
                return False
            ended = conn.execute(
                update(turns_table)
                .where(turns_table.c.id == turn_id, turns_table.c.status.in_(_ACTIVE))
                .values(status=str(status), answer=stored_text(answer), command=command, finished_at=now)
            )
            if not ended.rowcount:
                return False
            conn.execute(update(sessions_table).where(mine).values(updated_at=now))
        return True

    def cancel(self, owner: str, req_id: str) -> list[ChatTurn]:
        """Cancel the owner's active turns with the client's ``req_id``; the turns that were cancelled."""
        mine = select(sessions_table.c.id).where(sessions_table.c.owner == owner)
        with self._sql.write_tx() as conn:
            rows = conn.execute(
                select(turns_table)
                .where(
                    turns_table.c.req_id == stored_text(req_id),
                    turns_table.c.status.in_(_ACTIVE),
                    turns_table.c.session_id.in_(mine),
                )
                .with_for_update()
            ).mappings()
            now = _clock(conn)
            found = [_turn(row, now) for row in rows]
            conn.execute(
                update(turns_table)
                .where(turns_table.c.id.in_([turn.id for turn in found]))
                .values(status=str(ChatTurnStatus.CANCELLED), finished_at=utc_now())
            )
        return [replace(turn, status=ChatTurnStatus.CANCELLED) for turn in found]

    def add_tool_call(self, turn_id: str, tool: str, arguments: object, result: object, *, error: bool = False) -> None:
        """Store a tool call of a turn, masked first and then cut (so that no half of a secret is left). Nothing is
        stored for a turn that was deleted meanwhile."""
        with self._sql.write_tx() as conn:
            # The lock keeps the numbering right when a CLI calls tools in parallel.
            turn = conn.execute(select(turns_table.c.id).where(turns_table.c.id == turn_id).with_for_update()).first()
            if turn is None:
                return
            last = conn.execute(select(func.max(calls_table.c.seq)).where(calls_table.c.turn_id == turn_id)).scalar()
            conn.execute(
                insert(calls_table).values(
                    turn_id=turn_id,
                    seq=(last or 0) + 1,
                    tool=tool,
                    arguments=_cap(_masked_json(arguments), CALL_ARGUMENTS_MAX_CHARS),
                    result=_cap(_masked_json(result), CALL_RESULT_MAX_CHARS),
                    error=error,
                    called_at=utc_now(),
                )
            )

    # ---------------------------------------------------------------- reading and deleting

    @staticmethod
    def _owned(conn: Any, owner: str, session_id: str, *, lock: bool = False) -> RowMapping:
        if not _SESSION_ID_RE.fullmatch(session_id):  # may hold what the driver cannot encode (lone surrogates, NUL)
            raise SessionNotFound(t("chat.session_not_found", id=stored_text(session_id)))
        query = select(sessions_table).where(sessions_table.c.id == session_id, sessions_table.c.owner == owner)
        row = conn.execute(query.with_for_update() if lock else query).mappings().first()
        if row is None:
            raise SessionNotFound(t("chat.session_not_found", id=session_id))
        return row

    def list(
        self, owner: str, *, project: str | None = None, limit: int = DEFAULT_PAGE, cursor: str | None = None
    ) -> SessionPage:
        """The owner's sessions (of ``project``), last used first, keyset-paged."""
        limit = max(1, min(limit, MAX_PAGE))
        s = sessions_table.c
        query = select(sessions_table).where(s.owner == owner)
        if project is not None:
            query = query.where(s.project == stored_text(project))
        if cursor:
            at, last_id = _decode_cursor(cursor)
            query = query.where(or_(s.updated_at < at, and_(s.updated_at == at, s.id < last_id)))
        with self._sql.read_tx() as conn:
            rows = conn.execute(query.order_by(s.updated_at.desc(), s.id.desc()).limit(limit + 1)).mappings().all()
            page = rows[:limit]
            active = conn.execute(
                select(turns_table).where(
                    turns_table.c.session_id.in_([row["id"] for row in page]), turns_table.c.status.in_(_ACTIVE)
                )
            ).mappings()
            now = _clock(conn)
            running = {row["session_id"] for row in active if not _lost(row, now)}
        items = [_session(row, running=row["id"] in running) for row in page]
        return SessionPage(items, _encode_cursor(items[-1]) if len(rows) > limit else None)

    def get(self, owner: str, session_id: str) -> tuple[ChatSession, list[ChatTurn]]:
        """A session with all its turns (oldest first) and their tool calls."""
        with self._sql.read_tx() as conn:
            session = self._owned(conn, owner, session_id)
            mine = turns_table.c.session_id == session_id
            rows = conn.execute(select(turns_table).where(mine).order_by(turns_table.c.seq)).mappings().all()
            call_rows = conn.execute(
                select(calls_table)
                .join(turns_table, turns_table.c.id == calls_table.c.turn_id)
                .where(mine)
                .order_by(calls_table.c.turn_id, calls_table.c.seq)
            ).mappings()
            calls: dict[str, list[ToolCall]] = {}
            for row in call_rows:
                calls.setdefault(row["turn_id"], []).append(
                    ToolCall(row["tool"], row["arguments"], row["result"], bool(row["error"]), row["called_at"])
                )
            now = _clock(conn)
        turns = [_turn(row, now, calls.get(row["id"], ())) for row in rows]
        return _session(session, running=any(turn.status in ACTIVE_CHAT_TURNS for turn in turns)), turns

    def answered_before(self, turn: ChatTurn, limit: int) -> list[ChatTurn]:
        """The newest ``limit`` turns of ``turn``'s session that the copilot answered before it, newest first (no
        commands, no failed or cancelled turns)."""
        with self._sql.read_tx() as conn:
            rows = conn.execute(
                select(turns_table)
                .where(
                    turns_table.c.session_id == turn.session_id,
                    turns_table.c.seq < turn.seq,
                    turns_table.c.status == str(ChatTurnStatus.DONE),
                    turns_table.c.command.is_(False),
                )
                .order_by(turns_table.c.seq.desc())
                .limit(limit)
            ).mappings()
            now = _clock(conn)
            return [_turn(row, now) for row in rows]

    def delete(self, owner: str, session_id: str) -> None:
        """Delete a session with its turns and tool calls; a running turn stops at its next check-in."""
        with self._sql.write_tx() as conn:
            self._owned(conn, owner, session_id, lock=True)
            conn.execute(delete(sessions_table).where(sessions_table.c.id == session_id))


def _masked_json(value: object) -> str:
    """``value`` masked: a string as it is, anything else as JSON text."""
    if isinstance(value, str):
        return stored_text(value)
    plain = json.loads(json.dumps(value, default=str))
    return stored_text(json.dumps(redact_for_agent(plain), ensure_ascii=False))


def store() -> ChatSessionStore:
    """The session store on the SQL run store."""
    from .runstore_sql import store_for_url  # local: load SQLAlchemy's engine only when used

    return ChatSessionStore(store_for_url(config.db_url()))


@dataclass
class TurnRun:
    """What the chat needs of the turn it answers, and what it reports back about it.

    Without a stored ``turn`` (``fabrikant chat``) there is no history and nothing is recorded."""

    turn: ChatTurn | None = None
    status: ChatTurnStatus = ChatTurnStatus.DONE
    #: The message was a command; the chat clears it when it asks the copilot.
    command: bool = True
    #: The answer to store, if it differs from the reply shown (a reply can carry a notice that is not the copilot's).
    answer: str | None = None

    @property
    def session_id(self) -> str:
        return self.turn.session_id if self.turn else ""

    def earlier(self, limit: int) -> list[ChatTurn]:
        """The turns to replay, newest first (:meth:`ChatSessionStore.answered_before`)."""
        return store().answered_before(self.turn, limit) if self.turn else []

    def record_call(self, tool: str, arguments: object, result: object, *, error: bool = False) -> None:
        """Store a tool call of the turn. A store failure is logged and does not fail the call."""
        if self.turn is None:
            return
        try:
            store().add_tool_call(self.turn.id, tool, arguments, result, error=error)
        except RunStoreError as e:
            _logger.warning("chat turn %s: tool call %s not stored: %s", self.turn.id, tool, e)
