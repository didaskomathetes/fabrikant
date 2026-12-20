"""In-process run launcher: worker pool, system lane and daemon threads (today's behavior).

The substrate fabrikant uses today: trigger runs run in a bounded
worker pool (``FABRIKANT_WORKERS``), trigger runs of ``lane: system`` loops in
a second, small bounded pool (``FABRIKANT_SYSTEM_WORKERS``, owned by the
launcher), priority runs in their own daemon threads. The
launcher is a thin wrapper around the core's existing pool
(``engine._get_run_pool``) — it does not own the pool but delegates, so
the scheduling policy and the existing tests (``engine._run_pool``) stay
unchanged.

No import of ``engine`` (import cycle): the core injects the pool accessors
as callables when building the launcher (``engine._get_launcher``).
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .. import config
from ..i18n import t as _t
from ..runmodel import TERMINAL_RUN_STATUSES, RunStatus
from .port import LauncherStatus, RunHandle, RunOutcome

if TYPE_CHECKING:
    from ..runrequest import RunRequest

log = logging.getLogger(__name__)


@dataclass
class _Active:
    """Local state of a run started by one launcher instance."""

    event: threading.Event = field(default_factory=threading.Event)
    outcome: RunOutcome | None = None
    started: bool = False


_TERMINAL = frozenset(status.value for status in TERMINAL_RUN_STATUSES)
#: Polling interval of :meth:`InProcessLauncher.wait` while it watches the store (seconds).
_WAIT_POLL_S = 0.05
#: Retry interval of :meth:`InProcessLauncher.cancel` while a just-started run writes its record (seconds).
_CANCEL_POLL_S = 0.02
#: How long :meth:`InProcessLauncher.cancel` waits for a just-started run to write its record (seconds).
_CANCEL_RECORD_WAIT_S = 30.0


def _load_record(run_id: str, project: str | None = None) -> dict[str, Any] | None:
    from ..runstore import STORE, RunStoreError

    try:
        return STORE.get_record(run_id, project) if project else STORE.get_record(run_id)
    except (RunStoreError, OSError):
        return None


def _record_outcome(record: dict[str, Any]) -> RunOutcome:
    return RunOutcome(
        run_id=str(record.get("id") or ""),
        project=str(record.get("project") or ""),
        status=str(record.get("status") or ""),
        record=record,
    )


class SystemLane:
    """Bounded execution context of the system lane: ``limit`` worker threads and a queue.

    The cap is what keeps the lane light: however many system-lane triggers fire, at most ``limit`` run at once
    and the rest wait in the queue (the spec allowlist only describes what belongs here). Daemon threads like the
    worker pool; they start with the first submission. :meth:`shutdown` refuses new work, lets queued work
    run and waits for it up to a deadline."""

    def __init__(self, limit: int):
        self.limit = max(1, int(limit))
        self._queue: queue.Queue = queue.Queue()
        self._busy = 0
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._closed = False

    def submit(self, work: Callable[[], None]) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("system lane is shut down")
            if not self._threads:
                threads = [
                    threading.Thread(target=self._run, daemon=True, name=f"fabrikant-system-{i}")
                    for i in range(self.limit)
                ]
                for t in threads:
                    t.start()  # RuntimeError reaches the core, which cleans up
                self._threads = threads
            self._queue.put(work)

    def _run(self) -> None:
        while True:
            work = self._queue.get()
            if work is None:
                break
            with self._lock:
                self._busy += 1
            try:
                work()
            except Exception:
                log.exception("system lane work item failed")
            finally:
                with self._lock:
                    self._busy -= 1

    def _drop_queued(self) -> int:
        """Remove every queued, not yet started item; returns how many. Runs after ``_closed``, so nothing
        is added meanwhile."""
        dropped = 0
        while True:
            try:
                work = self._queue.get_nowait()
            except queue.Empty:
                return dropped
            if work is not None:
                dropped += 1

    @property
    def busy(self) -> int:
        return self._busy

    @property
    def waiting(self) -> int:
        """Queued, not yet started work items (approximately, like `Queue.qsize`); 0 once closed (queued work is
        dropped, what is left are the workers' stop markers)."""
        return 0 if self._closed else self._queue.qsize()

    def shutdown(self, timeout: float) -> bool:
        """Refuse new work, drop what is queued, wait up to ``timeout`` s for the running work.

        Queued items are dropped, not started: a shutdown must not begin new runs it then cannot wait for.
        Dropping is safe because a queued trigger has not claimed anything yet (the claim happens inside the
        work item); its trigger fires again after the restart. Idempotent; True if the lane is idle."""
        with self._lock:
            first = not self._closed
            self._closed = True
            threads = list(self._threads)
        if first:
            dropped = self._drop_queued()
            if dropped:
                log.warning("system lane closed: %s queued run(s) dropped, not started", dropped)
            for _ in threads:
                self._queue.put(None)  # the workers finish their running item, then stop
        deadline = time.monotonic() + max(0.0, timeout)
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))
        return not any(t.is_alive() for t in threads)


class InProcessLauncher:
    """Run launcher that executes work in this process (port: :class:`RunLauncher`).

    The in-process adapter ignores ``RunRequest.spec_snapshot``: the reference is
    for remote orchestrators (the engine builds its own snapshot); see #648.
    """

    name = "inprocess"

    def __init__(
        self,
        pool_factory: Callable[[], Any],
        pool_or_none: Callable[[], Any | None],
        runner: Callable[[RunRequest], object] | None = None,
    ):
        # pool_factory: returns the (possibly newly created) pool — for submit.
        # pool_or_none: returns the current pool or None — for status/shutdown
        # (deliberately creates no pool if None).
        # runner: executes a parsed RunRequest and returns the run record (default: engine.run_loop).
        self._pool_factory = pool_factory
        self._pool_or_none = pool_or_none
        self._runner = runner or run_request
        self._beside = 0  # priority work running in its own thread (status)
        self._beside_lock = threading.Lock()
        self._system: SystemLane | None = None  # created with the first system-lane submission
        self._system_guard = threading.Lock()
        self._system_closed = False
        self._runs: dict[str, Callable[[], None]] = {}
        self._runs_guard = threading.Lock()
        self._active: dict[tuple[str, str], _Active] = {}
        self._active_guard = threading.Lock()
        self._closed = False

    def start(self, request: RunRequest) -> RunHandle:
        """Start a run request asynchronously on the pool after a JSON round trip.

        When called from one of the engine's execution lanes (worker pool, system lane
        or priority thread), the request runs inline in that lane: submitting it to the
        pool again would queue behind (or deadlock on) the lane itself while the core
        already owns the execution slot."""
        from ..runrequest import RunRequest

        parsed = RunRequest.from_json(request.to_json())
        handle = RunHandle(parsed.run_id, parsed.project, self.name)
        entry = _Active()
        key = (parsed.project, parsed.run_id)
        with self._active_guard:
            if self._closed:
                # A run started after shutdown would queue on a drained pool and wait() would block forever.
                raise RuntimeError(_t("launcher.shut_down"))
            self._active[key] = entry

        def work() -> None:
            with self._active_guard:
                if entry.event.is_set():  # shutdown already gave up on this queued item
                    return
                entry.started = True
            outcome: RunOutcome | None = None
            try:
                record = self._runner(parsed)
                outcome = (
                    _record_outcome(record)
                    if isinstance(record, dict)
                    else RunOutcome(parsed.run_id, parsed.project, str(getattr(record, "status", "")))
                )
            except Exception as e:  # noqa: BLE001 - reported through wait(), core books errors
                log.exception("run %s failed in-process", parsed.run_id)
                outcome = RunOutcome(
                    parsed.run_id,
                    parsed.project,
                    RunStatus.ERROR.value,
                    {"id": parsed.run_id, "error": str(e)},
                    exception=e,
                )
            finally:
                with self._active_guard:
                    entry.outcome = outcome
                    entry.event.set()

        if _is_engine_execution_thread() or _in_launcher_work():
            _mark_launcher_work(work)
            return handle
        try:
            self._pool_factory().submit(work)
        except Exception:
            with self._active_guard:
                if self._active.get(key) is entry:
                    self._active.pop(key, None)
            raise
        return handle

    def wait(self, handle: RunHandle, timeout: float | None = None) -> RunOutcome | None:
        """Wait for a local run or poll the store for an adopted foreign run."""
        key = (handle.project, handle.run_id)
        entry: _Active | None = None
        if handle.launcher == self.name:
            with self._active_guard:
                entry = self._active.get(key)
        if entry is not None:
            if not entry.event.wait(timeout):
                return None
            with self._active_guard:
                outcome = entry.outcome
                if self._active.get(key) is entry:
                    self._active.pop(key, None)
            return outcome
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while True:
            record = _load_record(handle.run_id, handle.project)
            if record is not None and str(record.get("status") or "") in _TERMINAL:
                return _record_outcome(record)
            if deadline is not None and time.monotonic() >= deadline:
                return None
            time.sleep(_WAIT_POLL_S)

    def cancel(self, handle: RunHandle) -> bool:
        """Use the core cancel path (ADR 0098): record request, stop local token.

        A run that was just started may not have written its record yet. While its
        active entry is alive, retry recording the request until the record exists
        (or the run finished) so an early cancel is not lost. An existing cancel
        request keeps its requester's audit fields. A terminal or unknown run
        returns False."""
        from .. import cancellation
        from ..runstore import RunStoreError

        local = handle.launcher == self.name
        entry: _Active | None = None
        if local:
            with self._active_guard:
                entry = self._active.get((handle.project, handle.run_id))
        record = _load_record(handle.run_id, handle.project)
        if record is not None and str(record.get("status") or "") in _TERMINAL:
            return False
        requested = bool(record and record.get("cancel_requested_at"))
        deadline = time.monotonic() + _CANCEL_RECORD_WAIT_S
        while not requested:
            try:
                cancellation.request_cancel(handle.project, handle.run_id, actor="launcher")
                break
            except (RunStoreError, ValueError):
                if entry is None or entry.event.is_set() or time.monotonic() >= deadline:
                    return False
                entry.event.wait(_CANCEL_POLL_S)
                if entry.event.is_set():
                    return False
                current = _load_record(handle.run_id, handle.project)
                if current is not None:
                    if str(current.get("status") or "") in _TERMINAL:
                        return False
                    requested = bool(current.get("cancel_requested_at"))
        if local:
            token = cancellation.current(handle.project, handle.run_id)
            if token is not None:
                token.stop()
            self.stop(handle.run_id)
        return True

    def adopt(self, run_id: str) -> RunHandle | None:
        """Re-attach to a running run whose lease is still live (ADR 0075 stage 2)."""
        from .. import run_lease

        record = _load_record(run_id)
        if record is None or str(record.get("status") or "") != "running":
            return None
        project = str(record.get("project") or "")
        if not project or not run_lease.is_held(project, run_id):
            return None
        return RunHandle(run_id, project, self.name)

    def submit(self, work: Callable[[], None]) -> None:
        with self._active_guard:
            if self._closed:
                return  # drained pool: never run work submitted after shutdown
        self._pool_factory().submit(_MarkedWork(work))

    def submit_system(self, work: Callable[[], None]) -> None:
        with self._system_guard:
            if self._system_closed or self._closed:
                raise RuntimeError("system lane is shut down")
            if self._system is None:
                self._system = SystemLane(config.configured_system_workers())
            lane = self._system
        lane.submit(_MarkedWork(work))

    def submit_priority(self, work: Callable[[], None]) -> None:
        with self._active_guard:
            if self._closed:
                raise RuntimeError(_t("launcher.shut_down"))

        # RuntimeError (e.g. thread start fails) is passed on to the core,
        # which cleans up claim/wait counter there.
        def counted() -> None:
            try:
                _mark_launcher_work(work)
            finally:
                with self._beside_lock:
                    self._beside -= 1

        with self._beside_lock:
            self._beside += 1
        try:
            threading.Thread(target=counted, daemon=True, name="fabrikant-priority").start()
        except RuntimeError:
            with self._beside_lock:
                self._beside -= 1
            raise

    def register_run(self, run_id: str, stop: Callable[[], None]) -> None:
        with self._runs_guard:
            self._runs[run_id] = stop

    def unregister_run(self, run_id: str) -> None:
        with self._runs_guard:
            self._runs.pop(run_id, None)

    def stop(self, run_id: str) -> bool:
        with self._runs_guard:
            stop = self._runs.get(run_id)
        if stop is None:
            return False
        stop()
        return True

    def status(self) -> LauncherStatus:
        # Pool/lane not yet created: report the configured size (not 0).
        pool = self._pool_or_none()
        lane = self._system
        return {
            "workers": pool.size if pool is not None else config.configured_workers(),
            "busy": pool.busy if pool is not None else 0,
            "queue": pool.waiting if pool is not None else 0,
            "beside": self._beside,
            "system_workers": lane.limit if lane is not None else config.configured_system_workers(),
            "system_busy": lane.busy if lane is not None else 0,
            "system_queue": lane.waiting if lane is not None else 0,
        }

    def shutdown(self, timeout: float = config.SYSTEM_LANE_DRAIN_S) -> bool:
        with self._active_guard:
            self._closed = True
        pool = self._pool_or_none()
        if pool is not None:
            pool.shutdown()
        with self._active_guard:
            for (project, run_id), entry in self._active.items():
                if not entry.started and not entry.event.is_set():
                    # The pool dropped queued work: never let wait(handle, None) block forever.
                    entry.outcome = RunOutcome(run_id, project, RunStatus.ERROR.value)
                    entry.event.set()
        with self._system_guard:
            self._system_closed = True  # a lane not yet created is never created
            lane = self._system
        return lane.shutdown(timeout) if lane is not None else True


_EXECUTION_THREAD_PREFIXES = ("fabrikant-worker-", "fabrikant-system-", "fabrikant-priority")
_work_state = threading.local()


def _is_engine_execution_thread() -> bool:
    """Is the current thread one of the engine's execution lanes (pool/system/priority)?"""
    return threading.current_thread().name.startswith(_EXECUTION_THREAD_PREFIXES)


def _in_launcher_work() -> bool:
    """Is the current thread already executing a work item handed out by this launcher?"""
    return getattr(_work_state, "depth", 0) > 0


def _mark_launcher_work(work: Callable[[], None]) -> None:
    """Run ``work`` marked as a launcher execution context, so nested run starts run inline.

    A work item may run on a caller/test thread (e.g. an inline or fake pool invoked directly);
    the thread-name check alone would then submit the nested run back to the same pool and its
    ``wait()`` would block until that queued work runs — which cannot happen before the caller
    returns. The thread-local covers every execution lane regardless of thread naming."""
    _work_state.depth = getattr(_work_state, "depth", 0) + 1
    try:
        work()
    finally:
        _work_state.depth -= 1


class _MarkedWork:
    """Wraps a submitted work item to mark the executing thread as a launcher execution context.

    Delegates unknown attributes (e.g. ``__self__`` of a submitted bound method) to the wrapped
    callable so callers and tests inspecting the submission keep seeing the original work."""

    def __init__(self, work: Callable[[], None]):
        self._work = work

    def __call__(self) -> None:
        _mark_launcher_work(self._work)

    def __getattr__(self, name: str) -> object:
        return getattr(self._work, name)


def run_request(request: RunRequest) -> dict[str, Any]:
    """Execute a serialized run request through the core ``engine.run_loop``.

    ``request.spec_snapshot`` is ignored here: the engine builds its own snapshot
    (the reference is for remote orchestrators, see #648). Optional fields are only
    passed when set, keeping the call shape of the direct core path unchanged."""
    from .. import engine

    kwargs: dict[str, Any] = {
        "trigger": request.trigger,
        "note": request.note,
        "initial_vars": request.initial_vars or None,
        "run_id": request.run_id,
        "actor": request.actor,
    }
    if request.held_scope:
        kwargs["held_scope"] = request.held_scope
    if request.resume_id is not None:
        kwargs["resume_id"] = request.resume_id
    if request.attempt:
        kwargs["attempt"] = request.attempt
    if request.retry_of:
        kwargs["retry_of"] = request.retry_of
    if request.chain_key:
        kwargs["chain_key"] = request.chain_key
    if request.replay_of:
        kwargs["replay_of"] = request.replay_of
    if request.lease_token:
        kwargs["lease_token"] = request.lease_token
    if request.record_claimed:
        kwargs["record_claimed"] = True
    engine._enter_launcher_runner()
    try:
        return engine.run_loop(request.project, request.loop, **kwargs)
    finally:
        engine._leave_launcher_runner()
