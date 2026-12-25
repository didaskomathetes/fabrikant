"""Cooperative cancellation of a running run (ADR 0098).

A cancel request is a run-store transition (:meth:`RunStore.request_cancel`). The orchestrator
checks it between steps and while it waits for an execution. Each active run has a
:class:`CancelToken`: wait loops poll :meth:`CancelToken.check` and stop their execution when the
token is set. Stopping goes through the launcher port (:meth:`RunLauncher.stop`) so a remote
launcher can implement it by cancelling the job/pod instead.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal

from .runmodel import TERMINAL_RUN_STATUS_VALUES
from .runstore import STORE, RunStoreError

#: Minimum interval between two store lookups while an execution waits (seconds).
POLL_INTERVAL_S = 0.5
#: Retry interval while a just-started run has not written its run record yet (seconds).
CANCEL_RECORD_POLL_S = 0.02
#: How long a cancel waits for a just-started run to write its run record (seconds).
CANCEL_RECORD_WAIT_S = 30.0

_logger = logging.getLogger(__name__)

_CancelState = Literal["terminal", "requested", "open"]


def _log_warning(message: str) -> None:
    """Emit a cleanup warning through the module logger (no run log available on the cancel path)."""
    _logger.warning("%s", message)


def _cancel_state(record: dict | None) -> _CancelState:
    """Classify a stored run record for cancel-request handling."""
    if record is None:
        return "open"
    if str(record.get("status") or "") in TERMINAL_RUN_STATUS_VALUES:
        return "terminal"
    if record.get("cancel_requested_at"):
        return "requested"
    return "open"


def _settled_cancel_result(state: _CancelState) -> bool | None:
    """Map a settled cancel state to the answer of :func:`ensure_cancel_requested`, else ``None``."""
    if state == "terminal":
        return False
    if state == "requested":
        return True
    return None


class RunCanceled(Exception):
    """The run was cancelled by a human; the orchestrator books it as ``canceled``.

    ``output``/``stderr`` carry what the stopped execution had written so far (ADR 0081), so the step
    record and run log keep the partial output at the cancel point."""

    def __init__(self, output: str = "", stderr: str = "") -> None:
        super().__init__()
        self.output = output
        self.stderr = stderr


class CancelToken:
    """Cancellation signal of one active run: set by a cancel request or by the launcher."""

    def __init__(self, project: str, run_id: str, on_stop: Callable[[], None] | None = None):
        self.project = project
        self.run_id = run_id
        self.event = threading.Event()
        self._on_stop = on_stop
        self._last_check = 0.0

    def stop(self) -> None:
        """Mark the run as cancelled (idempotent)."""
        self.event.set()

    def check(self, *, force: bool = False) -> bool:
        """Whether a cancel request exists; polls the store at most every :data:`POLL_INTERVAL_S`.

        When a request is found the launcher is asked to stop the run (``on_stop``), so the stop
        goes through the launcher port. The signal event is set for the waiting execution."""
        if self.event.is_set():
            return True
        now = time.monotonic()
        if not force and now - self._last_check < POLL_INTERVAL_S:
            return False
        self._last_check = now
        try:
            rec = STORE.get_record(self.run_id, self.project)
        except RunStoreError:
            return False
        if not rec or not rec.get("cancel_requested_at"):
            return False
        if self._on_stop is not None:
            self._on_stop()
        self.event.set()
        return True


_tokens: dict[tuple[str, str], CancelToken] = {}
_tokens_lock = threading.Lock()


def current(project: str, run_id: str) -> CancelToken | None:
    """The active token of a run, if this process runs it."""
    with _tokens_lock:
        return _tokens.get((project, run_id))


def requested(project: str, run_id: str, *, force: bool = False) -> bool:
    """Whether the run's cancellation was requested (False when no token is active).

    Polls the run store at most every :data:`POLL_INTERVAL_S`; ``force`` reads it fresh, for
    checks that must observe a request shortly before or after an irreversible action."""
    token = current(project, run_id)
    return bool(token and token.check(force=force))


def _requested_now(project: str, run_id: str) -> bool:
    """Fresh cancel-request check: reads the store when the run's token is active (no poll throttle)."""
    token = current(project, run_id)
    if token is not None:
        return token.check(force=True)
    return requested(project, run_id)


def wait(
    delay: float,
    *,
    project: str | None = None,
    run_id: str | None = None,
    deadline: float | None = None,
) -> None:
    """Sleep up to ``delay`` seconds (never past ``deadline`` on the monotonic clock) cancel-aware.

    In-process polls in a step call this instead of ``time.sleep`` so a cancel request is seen
    at least every :data:`POLL_INTERVAL_S` and ends the wait at once by raising :class:`RunCanceled`.
    The request is read fresh from the store before sleeping and after every poll interval. Without
    an active run token (plain unit tests, no run context) it is an ordinary bounded sleep."""
    has_run = bool(project and run_id)
    project_s, run_id_s = (str(project), str(run_id)) if has_run else ("", "")
    token = current(project_s, run_id_s) if has_run else None
    if has_run and _requested_now(project_s, run_id_s):
        raise RunCanceled()
    end = time.monotonic() + max(0.0, delay)
    if deadline is not None:
        end = min(end, deadline)
    if token is None:
        pause = max(0.0, delay)
        if deadline is not None:
            pause = min(pause, max(0.0, deadline - time.monotonic()))
        if pause > 0:
            time.sleep(pause)
        return
    while True:
        now = time.monotonic()
        if now >= end:
            return
        interval = POLL_INTERVAL_S if POLL_INTERVAL_S > 0 else end - now
        chunk = min(end - now, interval)
        time.sleep(chunk)
        if _requested_now(project_s, run_id_s):
            raise RunCanceled()
        # A monkeypatched/no-op sleep must not spin until the wall-clock deadline.
        if chunk > 0 and time.monotonic() - now < chunk * 0.5:
            return


@contextmanager
def active(
    project: str,
    run_id: str,
    *,
    on_stop: Callable[[], None] | None = None,
    launcher: object | None = None,
) -> Iterator[CancelToken]:
    """Hold the cancel token of a run while the orchestrator executes it, registered with the launcher."""
    token = CancelToken(project, run_id, on_stop=on_stop)
    with _tokens_lock:
        _tokens[(project, run_id)] = token
    register = getattr(launcher, "register_run", None) if launcher is not None else None
    unregister = getattr(launcher, "unregister_run", None) if launcher is not None else None
    if callable(register):
        register(run_id, token.stop)
    try:
        yield token
    finally:
        if callable(unregister):
            unregister(run_id)
        with _tokens_lock:
            if _tokens.get((project, run_id)) is token:
                _tokens.pop((project, run_id), None)


def _load_record(project: str, run_id: str) -> dict | None:
    """The stored run record, or ``None`` when it does not exist yet or cannot be read."""
    try:
        return STORE.get_record(run_id, project)
    except (RunStoreError, OSError):
        return None


def _wait_for_cancel_record(
    project: str,
    run_id: str,
    *,
    finished: threading.Event | None,
    end: float,
) -> bool | None:
    """Wait one retry interval and re-check the record; ``None`` means keep retrying."""
    if finished is None or finished.is_set() or time.monotonic() >= end:
        return False
    finished.wait(min(CANCEL_RECORD_POLL_S, max(0.0, end - time.monotonic())))
    if finished.is_set():
        return False
    return _settled_cancel_result(_cancel_state(_load_record(project, run_id)))


def ensure_cancel_requested(
    project: str,
    run_id: str,
    *,
    finished: threading.Event | None = None,
    deadline: float | None = None,
) -> bool:
    """Record a cancel request for a run (ADR 0098), retrying while a just-started run has no record.

    An existing request keeps its requester's audit fields (the store is not written again).
    Returns ``False`` for a terminal run, an unknown run without an active entry, or when
    ``deadline`` passes before the record appears. ``finished`` is the event that finishes when
    the local run ends; it is waited on between retries."""
    settled = _settled_cancel_result(_cancel_state(_load_record(project, run_id)))
    if settled is not None:
        return settled
    end = time.monotonic() + max(0.0, CANCEL_RECORD_WAIT_S) if deadline is None else deadline
    while True:
        try:
            request_cancel(project, run_id, actor="launcher")
            return True
        except (RunStoreError, ValueError):
            settled = _wait_for_cancel_record(project, run_id, finished=finished, end=end)
            if settled is not None:
                return settled


def request_cancel(project: str, run_id: str, *, actor: str | None = None, note: str | None = None) -> dict:
    """Record a cancel request and act on the states that no orchestrator loop handles (ADR 0098).

    A queued run is booked ``canceled`` directly (it never starts); a paused run
    (``needs_approval``) is booked ``canceled``, its pending decision request goes stale and its
    worktree is cleaned up. A running run only gets the request recorded — the orchestrator
    stops the execution and books the run."""
    from .decisions import service as decisions_service
    from .i18n import t
    from .runmodel import RunStatus

    record = STORE.request_cancel(project, run_id, actor=actor, note=note)
    status = record.get("status")
    if status not in (RunStatus.QUEUED.value, RunStatus.NEEDS_APPROVAL.value):
        return record
    if status == RunStatus.NEEDS_APPROVAL.value:
        raw_approval = record.get("approval")
        approval = raw_approval if isinstance(raw_approval, dict) else {}
        request_id = str(approval.get("decision_request") or "")
        if request_id:
            with contextlib.suppress(Exception):
                decisions_service.mark_stale(
                    request_id,
                    actor_name=actor,
                    reason=t("decisions.stale_run_canceled", run_id=run_id),
                )
    record = STORE.book_canceled(project, run_id)
    if status == RunStatus.NEEDS_APPROVAL.value:
        with contextlib.suppress(Exception):
            from .engine_checkpoint import _CHECKPOINT_CLEARED, _drop_run_checkpoint, cleanup_rejected_run

            if _drop_run_checkpoint(project, run_id, str(record.get("checkpoint_store") or ""), _log_warning):
                record = STORE.update_fields(project, run_id, _CHECKPOINT_CLEARED)
            errors = cleanup_rejected_run(project, run_id, _log_warning, record)
            if errors:
                record = STORE.update_fields(project, run_id, errors)
    with contextlib.suppress(Exception):
        from . import retry_chains

        retry_chains.record_run_end(project, record)
    return record
