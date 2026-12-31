"""Chat endpoints of the HTTP API: a chat request, its cancel, and the caller's stored sessions (#740).

A chat request is one turn of a stored session (:mod:`fabrikant.chat_sessions`). The request's thread waits for the
worker that answers and checks in with the store meanwhile: it renews the turn's heartbeat and learns there that the
turn was cancelled or its session deleted, also by another server process."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterator

from .. import auth, chat_sessions, config
from ..chat import _cancel_chat, _chat, _finish_chat, _register_chat
from ..chat_sessions import ChatSessionError, ChatTurn, TurnRun
from ..i18n import t
from ..runmodel import ChatTurnStatus
from ..runstore import RunStoreError
from .handler_base import HandlerBase

_logger = logging.getLogger(__name__)

#: How often a waiting request looks for its worker's end, asks the store whether the turn is still active, and
#: renews the turn's heartbeat (well within ``chat_sessions.TURN_STALE_S``).
WAIT_POLL_S = 0.2
CHECK_IN_S = 0.5
HEARTBEAT_S = 5.0


class _TurnWorker:
    """Answers one stored turn in a thread of its own."""

    def __init__(self, turn: ChatTurn, answer: Callable[[TurnRun], str]):
        self.turn = turn
        self.reply: str | None = None
        self._run = TurnRun(turn)
        self._answer = answer
        self._answered = threading.Event()  # set before the turn is finished in the store
        self._done = threading.Event()
        self._cancel = _register_chat(turn.id)  # cancellable immediately, even before the LLM start

    def start(self) -> None:
        threading.Thread(target=self._work, daemon=True).start()

    def _work(self) -> None:
        run = self._run
        try:
            reply = self._answer(run)
        except Exception as e:  # noqa: BLE001 — the user gets the reason as the answer
            reply, run.status, run.answer = f"✖ {e}", ChatTurnStatus.FAILED, None
        self._answered.set()
        try:
            answer = reply if run.answer is None else run.answer
            if not chat_sessions.store().finish(self.turn.id, run.status, answer, command=run.command):
                reply = t("chat.cancelled")
        except RunStoreError as e:  # the answer is there: show it; the turn reads as failed once its heartbeat is old
            _logger.warning("chat turn %s: answer not stored: %s", self.turn.id, e)
        finally:
            self.reply = reply
            self._done.set()
            _finish_chat(self.turn.id)

    def wait(self) -> str:
        """The reply. Returns at once when the turn is cancelled: a CLI is killed, an HTTP call to the provider runs
        to its end in the background and its result is discarded."""
        next_check = next_beat = time.monotonic()
        while not self._done.wait(timeout=WAIT_POLL_S):
            now = time.monotonic()
            if now >= next_check and not self._cancel.is_set():
                beat = now >= next_beat
                next_check = now + CHECK_IN_S
                next_beat = now + HEARTBEAT_S if beat else next_beat
                # Not active although the worker still answers: cancelled, or deleted with its session. Once it has
                # answered, the worker itself ends the turn (and learns of a cancel there).
                if not self._active(beat) and not self._answered.is_set():
                    self._cancel.set()
            if self._cancel.is_set():
                return t("chat.cancelled")
        return self.reply or ""

    def _active(self, beat: bool) -> bool:
        try:
            return chat_sessions.store().check_in(self.turn.id, beat=beat)
        except RunStoreError as e:  # a passing store failure does not end the request
            _logger.warning("chat turn %s: check-in failed: %s", self.turn.id, e)
            return True


class ChatEndpointsMixin(HandlerBase):
    """``/api/chat``, ``/api/chat/cancel`` and ``/api/chat/sessions``."""

    @property
    def _chat_owner(self) -> str:
        return chat_sessions.owner_of(self._who, via_token=self._via_token)

    @contextlib.contextmanager
    def _chat_errors(self) -> Iterator[None]:
        """Answer a refused session operation with its status and a store failure with ``503``."""
        try:
            yield
        except ChatSessionError as e:
            self._json({"error": str(e)}, e.status)
        except RunStoreError as e:
            self._json({"error": t("chat.store_unavailable", error=e)}, 503)

    def _post_chat(self) -> None:
        """POST /api/chat"""
        payload = self._read_json()
        if payload is None:
            return
        msg = str(payload.get("message", "")).strip()
        if not msg:
            self._json({"error": t("api.message_required")}, 400)
            return
        session = payload.get("session") or None
        if session is not None and not isinstance(session, str):
            self._json({"error": t("chat.session_invalid")}, 400)
            return
        # The client may send its own req_id (so it can cancel immediately
        # before the response is there); otherwise we generate one.
        req_id = str(payload.get("req_id", "")).strip() or config.now_id()
        project = str(payload.get("project") or "")
        who = self._who
        # The copilot's tools only for a logged-in user (ADR 0064 "Profiles", ADR 0078 "Chat copilot"): a session,
        # never auth mode `none`, never the shared API token.
        tool_user = who if auth.mode() != auth.MODE_NONE and not self._via_token else None
        with self._chat_errors():
            turn = chat_sessions.store().begin(
                self._chat_owner, msg, req_id=req_id, project=project, session_id=session
            )
            worker = _TurnWorker(
                turn, lambda run: _chat(msg, turn.project, req_id=turn.id, who=who, tool_user=tool_user, run=run)
            )
            worker.start()
            self._json({"reply": worker.wait(), "req_id": req_id, "session": turn.session_id})

    def _post_chat_cancel(self) -> None:
        """POST /api/chat/cancel"""
        payload = self._read_json()
        if payload is None:
            return
        rid = str(payload.get("req_id", "")).strip()
        if not rid:
            self._json({"error": t("api.req_id_required")}, 400)
            return
        with self._chat_errors():
            cancelled = chat_sessions.store().cancel(self._chat_owner, rid)
            for turn in cancelled:
                _cancel_chat(turn.id)  # answered by this process: stop it now, not at its next check-in
            ok = bool(cancelled)
            self._json({"ok": ok, "cancelled": ok, "session": cancelled[0].session_id if ok else None})

    def _list_chat_sessions(self) -> None:
        """GET /api/chat/sessions"""
        params = self._query_params()
        limit = params.get("limit") or str(chat_sessions.DEFAULT_PAGE)
        if not (limit.isascii() and limit.isdigit()):
            self._json({"error": t("chat.limit_invalid")}, 400)
            return
        with self._chat_errors():
            page = chat_sessions.store().list(
                self._chat_owner,
                project=params.get("project") or None,
                # Long digit strings are cut first: int() refuses thousands of digits.
                limit=int(limit[: len(str(chat_sessions.MAX_PAGE)) + 1]),
                cursor=params.get("cursor") or None,
            )
            self._json({"sessions": [s.to_payload() for s in page.items], "next_cursor": page.next_cursor})

    def _get_chat_session(self, session_id: str) -> None:
        """GET /api/chat/sessions/<id>"""
        with self._chat_errors():
            session, turns = chat_sessions.store().get(self._chat_owner, session_id)
            self._json({**session.to_payload(), "turns": [turn.to_payload() for turn in turns]})

    def _delete_chat_session(self, session_id: str) -> None:
        """DELETE /api/chat/sessions/<id>"""
        with self._chat_errors():
            chat_sessions.store().delete(self._chat_owner, session_id)
            self._json({"ok": True})
