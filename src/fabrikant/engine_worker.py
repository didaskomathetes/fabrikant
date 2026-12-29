"""Worker pool, launcher singleton and run starting for the run engine (extracted from ``engine``).

The bounded daemon-thread pool, the launcher singleton (ADR 0057), queued/in-flight
trigger bookkeeping and the one start use case (:func:`start_run`, ADR 0015/0019/0075:
trigger runs discard when busy, priority runs wait) plus restart requeue live here.
Run execution itself stays in :mod:`fabrikant.engine` (``run_loop``), resolved lazily
through the engine module so existing ``engine.run_loop`` callers and monkeypatches
keep working.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import queue
import threading
import time
from collections.abc import Callable
from typing import Any

from . import config, datadog, pause, slack
from .context import NOTE_ORIGIN_FIELD, note_origin_for
from .failures import Failure, classify_exception
from .i18n import t as _t
from .launcher import LauncherStatus, RunLauncher, create_launcher
from .runmodel import RunStatus
from .runrequest import RunRequest, decode_queued_vars, encode_queued_vars
from .runs import (
    RunClaim,
    list_runs,
    lock_key,
    uses_system_lane,
)
from .runstore import STORE, PreconditionError

log = logging.getLogger(__name__)

_MSG_WORKER_START_FAILED = "engine.worker_start_failed"


class EnqueueError(RuntimeError):
    """A documented failure while enqueueing a run (e.g. the worker cannot be started).

    Callers may turn this into an operator-facing message; unexpected exceptions
    from the enqueue path propagate unchanged so internal bugs keep their traceback.
    """


class WorkerStartError(EnqueueError):
    """The launcher could not start a worker for an enqueued run."""


def _eng() -> Any:
    """The engine module, resolved lazily (it imports this module; tests/callers patch ``engine.*``)."""
    from . import engine

    return engine


class _WorkerPool:
    """Bounded pool of daemon worker threads (size = FABRIKANT_WORKERS).

    Daemon threads (not ThreadPoolExecutor): a Ctrl+C ends the process
    immediately without waiting for running runs. Locally: FABRIKANT_WORKERS=1 → all
    runs serially on a single worker.
    """

    def __init__(self, size: int):
        self._size = max(1, int(size))
        self._queue: queue.Queue = queue.Queue()
        self._busy = 0  # Workers currently executing a work item (schedule view)
        self._busy_guard = threading.Lock()
        self._threads = [
            threading.Thread(target=self._run, daemon=True, name=f"fabrikant-worker-{i}") for i in range(self._size)
        ]
        for t in self._threads:
            t.start()

    def _run(self):
        while True:
            work = self._queue.get()
            if work is None:
                break
            with self._busy_guard:
                self._busy += 1
            try:
                work()
            except Exception:
                log.exception("worker job failed")
            finally:
                with self._busy_guard:
                    self._busy -= 1

    def submit(self, work) -> None:
        self._queue.put(work)

    def shutdown(self) -> None:
        """Stop the workers after their running item; queued, not yet started items are dropped (server end:
        no new runs once the step processes are about to be killed; a queued trigger has claimed nothing yet
        and fires again after the restart)."""
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        for _ in range(self._size):
            self._queue.put(None)

    @property
    def size(self) -> int:
        return self._size

    @property
    def busy(self) -> int:
        """Workers that are currently busy."""
        return self._busy

    @property
    def waiting(self) -> int:
        """Queued, not yet started work items (approximately, like `Queue.qsize`)."""
        return self._queue.qsize()


_run_pool: _WorkerPool | None = None
_run_pool_guard = threading.Lock()


def _get_run_pool() -> _WorkerPool:
    eng = _eng()
    with eng._run_pool_guard:
        if eng._run_pool is None:
            eng._run_pool = _WorkerPool(config.configured_workers())
        return eng._run_pool


_launcher: RunLauncher | None = None
_launcher_guard = threading.Lock()


def _get_launcher() -> RunLauncher:
    """Run launcher (port) for the configured substrate (FABRIKANT_LAUNCHER).

    Singleton. In-process (default) delegates to the existing worker pool
    (:func:`_get_run_pool`) and daemon threads; the scheduling policy stays in the
    core. New substrates (k8s, ecs) attach via :mod:`fabrikant.launcher.registry`
    without changing this code."""
    eng = _eng()
    with eng._launcher_guard:
        if eng._launcher is None:
            # Late binding (lambda, no function reference): `pool_factory()`/
            # `pool_or_none()` resolve the pool at call time from the
            # module global — so tests that monkeypatch `engine._get_run_pool`
            # or `engine._run_pool` respect the injected pool.
            eng._launcher = create_launcher(
                config.configured_launcher(),
                pool_factory=lambda: _eng()._get_run_pool(),
                pool_or_none=lambda: _eng()._run_pool,
            )
        return eng._launcher


# Queued, not yet started triggers (project, loop, trigger) → submission time
# (schedule view: queue with real submission times). The persisted `queued`
# record mirrors this entry (written before pool submit, restart-safe); the
# in-memory map only deduplicates within this process while the pool is busy.
_queued_triggers: dict[tuple[str, str, str], float] = {}
_queued_guard = threading.Lock()

# Completion events of trigger work submitted in this process (queued or running),
# by (project, loop, trigger) → event set when the work ran or was discarded.
# A duplicate caller's `done` waits on this event instead of being set at once —
# otherwise the scheduler's on_start gate would open while the (requeued) start
# run is still in flight. `_restart_cron_gates` additionally retains the event of
# a cron run requeued at server start that actually claimed (registered from its
# `on_claimed`, kept set after it finishes): the new Scheduler finds it even when
# the run already started or finished before its first tick, and gates on it
# instead of firing a second on_start run. A requeued run discarded before its
# claim (paused/busy) never registers — the on_start fire stays due.
_inflight_triggers: dict[tuple[str, str, str], threading.Event] = {}
_inflight_waiters: dict[tuple[str, str, str], list[threading.Event]] = {}
_restart_cron_gates: dict[tuple[str, str], threading.Event] = {}

# Triggers whose string identifies a one-off event (issue, Slack message, Datadog trigger):
# if a run record with exactly this trigger already exists, a waiting copy is discarded.
_ONCE_TRIGGER_PREFIXES = ("on_issue:", "on_slack:", datadog.TRIGGER_PREFIX)


def _is_once_trigger(trigger: str) -> bool:
    """Does the trigger string identify a one-off event (execution-time dedup)?

    Besides on_issue/on_slack/on_alert:datadog also the on_pr reconcile keys ``on_pr:#N@<sha>``
    (`reconcile: head`, ADR 0023) and ``on_pr:#N@u<stamp>`` (`reconcile: updated`): the
    scheduler only produces an ``@`` key in these modes and checks it against all run
    records. The plain ``on_pr:#N`` stays repeatable — event mode fires again on updates."""
    return trigger.startswith(_ONCE_TRIGGER_PREFIXES) or (trigger.startswith("on_pr:#") and "@" in trigger)


def inflight_trigger_event(project: str, loop: str, trigger: str) -> threading.Event | None:
    """Completion event of queued/running trigger work in this process, else None.

    Set when the work ran or was discarded (paused/busy/duplicate/submit failure)."""
    with _queued_guard:
        return _eng()._inflight_triggers.get((project, loop, trigger))


def restart_cron_gate(project: str, loop: str) -> threading.Event | None:
    """Completion event of a cron run requeued at server start that claimed its start.

    Retained (already set) after the run finishes, so the scheduler's first tick
    skips its `on_start` fire — and gates on the event — even if the requeued run
    finished before that tick. None if no claimed requeued cron run for the loop."""
    with _queued_guard:
        return _eng()._restart_cron_gates.get((project, loop))


def _finish_inflight_trigger(qkey: tuple[str, str, str], finished: threading.Event) -> None:
    """Release the in-flight entry of a trigger submission and set its completion event
    plus the `done` events of duplicate callers linked to it."""
    with _queued_guard:
        waiters = []
        if _eng()._inflight_triggers.get(qkey) is finished:
            _eng()._inflight_triggers.pop(qkey, None)
            # Only our own waiters: a newer same-key submission may already own the
            # entry (and its waiters) — those are released by its finish, not ours.
            waiters = _eng()._inflight_waiters.pop(qkey, [])
    finished.set()
    for waiter in waiters:
        waiter.set()


def queued_trigger_snapshot() -> list[dict]:
    """Pool queue: queued trigger runs (cron/file/issue/PR), sorted by submission.

    `enqueued_at` = timestamp (epoch) of submission (also the persisted queued
    record's start time — the snapshot only refines the queue estimate)."""
    with _queued_guard:
        return [
            {"project": p, "loop": ln, "trigger": tg, "enqueued_at": ts}
            for (p, ln, tg), ts in sorted(_eng()._queued_triggers.items(), key=lambda kv: kv[1])
        ]


def pool_status() -> LauncherStatus:
    """Substrate status of the configured run launcher (ADR 0057): size,
    busy workers (`busy`) + queue length.

    Delegates to the launcher — the in-process variant reports the
    configured size (FABRIKANT_WORKERS) as long as the pool is not yet
    created (not 0 — misleading)."""
    return _eng()._get_launcher().status()


def shutdown_launcher(timeout: float = config.SYSTEM_LANE_DRAIN_S) -> None:
    """Server end: drain the launcher if one was built (drops queued work, waits up to ``timeout`` s for running
    system-lane work).

    The singletons are dropped first, so a later use (several servers in one process, tests) builds fresh ones
    instead of submitting to a drained pool. The dropped triggers leave the queue snapshot too: their key would
    otherwise keep the same trigger from being queued again in this process. Their persisted `queued`
    records stay in the store and are resumed by the next server start (`requeue_queued_runs`)."""
    eng = _eng()
    with eng._launcher_guard:
        launcher, eng._launcher = eng._launcher, None
        with eng._run_pool_guard:
            pool, eng._run_pool = eng._run_pool, None
    if pool is not None:
        pool.shutdown()  # workers stop after the queued work (the launcher no longer sees this pool)
    if launcher is not None and not launcher.shutdown(timeout):
        log.warning("system lane still busy after %.0f s; stopping anyway", timeout)
    with _queued_guard:  # queued, never started: dropped above (a started run removed its own key)
        _eng()._queued_triggers.clear()
        dropped = list(_eng()._inflight_triggers.values())
        for waiters in _eng()._inflight_waiters.values():
            dropped.extend(waiters)
        _eng()._inflight_triggers.clear()
        _eng()._inflight_waiters.clear()
        dropped.extend(_eng()._restart_cron_gates.values())
        _eng()._restart_cron_gates.clear()
    for event in dropped:  # dropped work never runs: release waiters/gates instead of stranding them
        event.set()


def _system_lane(project: str, loop_name: str) -> bool:
    """Whether trigger runs of the loop use the system lane (``lane: system``); False if the spec is unreadable."""
    try:
        loop = (_eng().load_projects().get(project) or {}).get("loops", {}).get(loop_name)
    except Exception:  # noqa: BLE001 - an unreadable spec must not stop the trigger; the run reports it
        return False
    return uses_system_lane(loop if isinstance(loop, dict) else None)


# Trigger strings that originate from the scheduler (ADR 0075 stage 2): a persisted
# `queued` record with one of these triggers is requeued through the trigger path on
# restart (pool/system lane, pause blocks), not through the manual priority path.
_TRIGGER_ORIGIN_PREFIXES = ("on_file:", "on_issue:", "on_pr:", "on_slack:", datadog.TRIGGER_PREFIX)


def _is_trigger_origin(trigger: str) -> bool:
    """Does this trigger string come from a scheduler trigger (cron/file/issue/PR/Slack)?"""
    return trigger == "cron" or trigger.startswith(_TRIGGER_ORIGIN_PREFIXES)


def _start_block_reason(name: str, lname: str, *, trigger_origin: bool) -> str | None:
    """Pause/disable rule of the one start use case, by origin (ADR 0019).

    Trigger runs are blocked by any non-active state (paused or disabled);
    manual/chat/API runs are blocked only when disabled (paused allows them).
    Returns the block reason, or None if the run may start."""
    if not trigger_origin:
        return pause.manual_block_reason(name, lname)
    return pause.trigger_block_reason(name, lname)


def run_request(
    name: str,
    lname: str,
    *,
    trigger: str = "manual",
    note: str = "",
    resume_id: str | None = None,
    initial_vars: dict | None = None,
    run_id: str | None = None,
    held_scope: str | None = None,
    actor: str | None = None,
    attempt: int = 0,
    retry_of: str = "",
    chain_key: str = "",
    replay_of: str = "",
    lease_token: str = "",
    record_claimed: bool = False,
    claim_held: bool = False,
    nested_under: str = "",
    operator_note: str | None = None,
    note_origin: str = "",
) -> dict:
    """Execute one run through the launcher's serialized request contract (ADR 0057/0075).

    Builds a :class:`RunRequest`, starts it via ``launcher.start`` and waits for the
    outcome; booking and errors stay in the core runner. Callers with a structured
    claim pass its scope (``held_scope``) and ``claim_held=True`` so no second claim
    is taken and the config-change note is preserved. ``nested_under`` is only for the
    deliberate nested ``alert_route`` hotfix start (ADR 0045)."""
    request = RunRequest(
        project=name,
        loop=lname,
        trigger=trigger,
        run_id=resume_id or run_id or config.new_run_id(lname),
        initial_vars=dict(initial_vars or {}),
        attempt=attempt,
        retry_of=retry_of,
        replay_of=replay_of,
        note=note,
        operator_note=operator_note,
        note_origin=note_origin,
        actor=actor,
        resume_id=resume_id,
        chain_key=chain_key,
        held_scope=held_scope or "",
        lease_token=lease_token,
        record_claimed=record_claimed,
        claim_held=claim_held,
        nested_under=nested_under,
    )
    launcher = _eng()._get_launcher()
    if not (hasattr(launcher, "start") and hasattr(launcher, "wait")):
        # Legacy/structural doubles and adapters without the run-level contract keep
        # the direct core path (the launcher port requires start/wait since #644).
        eng = _eng()
        eng._enter_launcher_runner()
        kwargs: dict[str, Any] = {
            "trigger": trigger,
            "note": note,
            "resume_id": resume_id,
            "initial_vars": initial_vars,
            "run_id": run_id,
            "held_scope": held_scope,
            "actor": actor,
            "attempt": attempt,
            "retry_of": retry_of,
            "chain_key": chain_key,
            "replay_of": replay_of,
            "lease_token": lease_token,
            "record_claimed": record_claimed,
            "claim_held": claim_held,
            "nested_under": nested_under,
        }
        if operator_note is not None:
            kwargs["operator_note"] = operator_note
        if note_origin:
            kwargs["note_origin"] = note_origin
        try:
            return eng.run_loop(name, lname, **kwargs)
        finally:
            eng._leave_launcher_runner()
    handle = launcher.start(request)
    outcome = launcher.wait(handle)
    if outcome is None:
        raise RuntimeError(_t("engine.run_outcome_missing", run_id=request.run_id))
    record = outcome.record
    if outcome.exception is not None:
        # Local adapter: preserve the runner's original exception type and traceback for callers.
        raise outcome.exception
    if record is not None:
        # Adapters that only report a runner exception as this minimal error record:
        # re-raise so callers can fail a queued placeholder as before.
        if set(record) == {"id", "error"} and outcome.status == RunStatus.ERROR.value:
            raise RuntimeError(str(record["error"]))
        return record
    stored = _eng().get_run(request.run_id, name)
    if stored is not None:
        return stored
    return {"id": request.run_id, "project": name, "loop": lname, "status": outcome.status}


def _safe_run(
    name: str,
    lname: str,
    trigger: str,
    initial_vars: dict | None = None,
    done: threading.Event | None = None,
    *,
    on_claimed: Callable[[], None] | None = None,
    on_rejected: Callable[[], None] | None = None,
    operator_note: str | None = None,
    note_origin: str = "",
):
    """Start a trigger run in the worker pool; discard instead of waiting if no slot is free.

    `done` is set as soon as the trigger is handled — ran or discarded. For an
    identical trigger that is already queued, `done` is linked to the in-flight
    run and set only when that run finishes (the scheduler thereby waits for
    `on_start` fires without releasing its gate early). Per queued call exactly
    one of the optional callbacks runs:
    `on_claimed` after a successful claim (before the run), otherwise `on_rejected`
    (pause, already ran, limit/lock, error before the claim). An identical trigger
    that is already queued is ignored (no callback)."""
    start_run(
        name,
        lname,
        trigger,
        initial_vars=initial_vars,
        done=done,
        on_claimed=on_claimed,
        on_rejected=on_rejected,
        operator_note=operator_note,
        note_origin=note_origin,
    )


def start_run(
    name: str,
    lname: str,
    trigger: str,
    *,
    run_id: str | None = None,
    note: str = "",
    initial_vars: dict | None = None,
    actor: str | None = None,
    priority: bool = False,
    persist: bool = True,
    done: threading.Event | None = None,
    on_claimed: Callable[[], None] | None = None,
    on_rejected: Callable[[], None] | None = None,
    operator_note: str | None = None,
    note_origin: str = "",
) -> bool:
    """The one start use case for every run (manual and trigger, ADR 0015/0019/0075).

    `priority=True` (manual/chat/API): never discard — if no slot is free, the run
    is persisted as `queued` and a daemon thread waits blockingly for the slot;
    only `disabled` blocks it (see :func:`_start_block_reason`).
    `priority=False` (scheduler triggers): discard instead of waiting if no slot
    is free, but persist a `queued` record *before* submitting to the pool/system
    lane — the closure in the pool queue is lost on restart, the record is not
    (`requeue_queued_runs` resumes it). A discarded placeholder is marked `error`
    with its trigger cleared, so reconcile dedup does not count a run that never
    started as done. `persist=False` skips the record write (restart requeue: the
    record already exists). Returns True if the run is queued (waiting for a slot,
    or — trigger path — submitted with a persisted queued record)."""
    if priority:
        return _start_priority_run(
            name,
            lname,
            trigger,
            run_id=run_id or config.new_run_id(lname),
            note=note,
            operator_note=operator_note,
            note_origin=note_origin,
            initial_vars=initial_vars,
            actor=actor,
        )

    if config.execution_is_dispatcher():
        return _start_dispatcher_trigger(
            name,
            lname,
            trigger,
            run_id=run_id,
            note=note,
            initial_vars=initial_vars,
            actor=actor,
            persist=persist,
            done=done,
            on_claimed=on_claimed,
            operator_note=operator_note,
            note_origin=note_origin,
        )

    # Resolve the launcher before mutating `_queued_triggers`: an unknown
    # substrate (FABRIKANT_LAUNCHER) raises without permanently suppressing the trigger.
    launcher = _eng()._get_launcher()

    qkey = (name, lname, trigger)
    finished = _register_queued_trigger(qkey, done)
    if finished is None:
        return False

    run_id = run_id or config.new_run_id(lname)
    _persist_trigger_record(
        name,
        lname,
        trigger,
        run_id,
        note,
        initial_vars,
        actor,
        persist=persist,
        qkey=qkey,
        finished=finished,
        done=done,
        operator_note=operator_note,
        note_origin=note_origin,
    )
    work = functools.partial(
        _run_trigger_work,
        name,
        lname,
        trigger,
        run_id=run_id,
        note=note,
        initial_vars=initial_vars,
        actor=actor,
        qkey=qkey,
        finished=finished,
        done=done,
        on_claimed=on_claimed,
        on_rejected=on_rejected,
        operator_note=operator_note,
        note_origin=note_origin,
    )
    _submit_trigger_work(launcher, name, lname, work, qkey, finished, run_id, done)
    return True


def _start_dispatcher_trigger(
    name: str,
    lname: str,
    trigger: str,
    *,
    run_id: str | None,
    note: str,
    initial_vars: dict | None,
    actor: str | None,
    persist: bool,
    done: threading.Event | None,
    on_claimed: Callable[[], None] | None,
    operator_note: str | None = None,
    note_origin: str = "",
) -> bool:
    """Dispatcher mode: the server only enqueues; `fabrikant dispatch` claims and executes the record."""
    run_id = run_id or config.new_run_id(lname)
    if persist:
        _eng()._write_queued_record(
            name,
            lname,
            run_id,
            trigger,
            note,
            initial_vars,
            actor,
            operator_note=operator_note,
            note_origin=note_origin,
        )
    _run_callback(on_claimed, name, lname)
    if done is not None:
        done.set()
    return True


def _link_duplicate_done(qkey: tuple[str, str, str], done: threading.Event | None) -> None:
    """Release a duplicate caller's `done` only when the in-flight run finishes (caller holds `_queued_guard`)."""
    if done is None:
        return
    inflight = _eng()._inflight_triggers.get(qkey)
    if inflight is not None and not inflight.is_set():
        # Same in-flight run: release the caller's `done` only when it
        # finishes — setting it now would open the scheduler's start
        # gate while the (e.g. requeued) on_start run is still queued.
        _eng()._inflight_waiters.setdefault(qkey, []).append(done)
    else:
        done.set()


def _register_queued_trigger(qkey: tuple[str, str, str], done: threading.Event | None) -> threading.Event | None:
    """Register a trigger in the in-memory queue; return its completion event, or None if already queued."""
    finished = threading.Event()
    with _queued_guard:
        if qkey in _eng()._queued_triggers:
            _link_duplicate_done(qkey, done)
            return None
        _eng()._queued_triggers[qkey] = time.time()
        _eng()._inflight_triggers[qkey] = finished
    return finished


def _clear_queued_trigger(qkey: tuple[str, str, str], finished: threading.Event, done: threading.Event | None) -> None:
    """Roll back an in-memory trigger registration and release its completion waiters."""
    with _queued_guard:
        _eng()._queued_triggers.pop(qkey, None)
    _finish_inflight_trigger(qkey, finished)
    if done is not None:
        done.set()


def _persist_trigger_record(
    name: str,
    lname: str,
    trigger: str,
    run_id: str,
    note: str,
    initial_vars: dict | None,
    actor: str | None,
    *,
    persist: bool,
    qkey: tuple[str, str, str],
    finished: threading.Event,
    done: threading.Event | None,
    operator_note: str | None = None,
    note_origin: str = "",
) -> None:
    """Write the queued placeholder before submitting; roll back the in-memory entry on failure."""
    if not persist:
        return
    try:
        _eng()._write_queued_record(
            name,
            lname,
            run_id,
            trigger,
            note,
            initial_vars,
            actor,
            operator_note=operator_note,
            note_origin=note_origin,
        )
    except Exception:
        _clear_queued_trigger(qkey, finished, done)
        raise


def _claim_trigger_or_reject(
    name: str,
    lname: str,
    trigger: str,
    initial_vars: dict | None,
    run_id: str,
    on_rejected: Callable[[], None] | None,
) -> RunClaim | None:
    """Claim at execution time, failing the placeholder and notifying callers when rejected."""
    try:
        claim, reason = _eng()._claim_trigger_run_checked(name, lname, trigger, initial_vars)
    except BaseException:
        # The claim check itself failed (e.g. store unreadable): fail the placeholder
        # (trigger cleared — it never started) instead of stranding it as `queued`.
        with contextlib.suppress(Exception):
            _fail_queued_record(name, run_id, _t("engine.trigger_check_failed"), clear_trigger=True)
        _run_callback(on_rejected, name, lname)
        raise
    if claim is None:
        # Fail the placeholder before the callback: when observers are told
        # "rejected", the record already no longer counts as queued/done.
        _fail_queued_record(name, run_id, reason or _t("engine.trigger_discarded"), clear_trigger=True)
        _run_callback(on_rejected, name, lname)
        return None
    return claim


def _execute_claimed_trigger(
    name: str,
    lname: str,
    trigger: str,
    *,
    run_id: str,
    note: str,
    initial_vars: dict | None,
    actor: str | None,
    qkey: tuple[str, str, str],
    on_claimed: Callable[[], None] | None,
    on_rejected: Callable[[], None] | None,
    operator_note: str | None = None,
    note_origin: str = "",
) -> None:
    """Claim and execute one queued trigger work item, failing its placeholder on error."""
    # From here on the claim (active run) or the record protects against duplicates.
    with _queued_guard:
        _eng()._queued_triggers.pop(qkey, None)
    claim = _claim_trigger_or_reject(name, lname, trigger, initial_vars, run_id, on_rejected)
    if claim is None:
        return
    _run_callback(on_claimed, name, lname)
    try:
        run_kwargs: dict[str, Any] = {
            "trigger": trigger,
            "note": note,
            "initial_vars": initial_vars,
            "run_id": run_id,
            "held_scope": claim.scope,
            "claim_held": True,
            "actor": actor,
        }
        if operator_note is not None:
            run_kwargs["operator_note"] = operator_note
        if note_origin:
            run_kwargs["note_origin"] = note_origin
        run_request(name, lname, **run_kwargs)
    except Exception as e:
        log.exception("Trigger run %s/%s failed: %s", name, lname, e)
        _fail_queued_record(name, run_id, str(e), classify_exception(e))
    finally:
        claim.release()


def _run_trigger_work(
    name: str,
    lname: str,
    trigger: str,
    *,
    run_id: str,
    note: str,
    initial_vars: dict | None,
    actor: str | None,
    qkey: tuple[str, str, str],
    finished: threading.Event,
    done: threading.Event | None,
    on_claimed: Callable[[], None] | None,
    on_rejected: Callable[[], None] | None,
    operator_note: str | None = None,
    note_origin: str = "",
) -> None:
    """Pool/system-lane work item: execute the trigger and release its completion event."""
    try:
        _execute_claimed_trigger(
            name,
            lname,
            trigger,
            run_id=run_id,
            note=note,
            initial_vars=initial_vars,
            actor=actor,
            qkey=qkey,
            on_claimed=on_claimed,
            on_rejected=on_rejected,
            operator_note=operator_note,
            note_origin=note_origin,
        )
    finally:
        _finish_inflight_trigger(qkey, finished)
        if done is not None:
            done.set()


def _submit_trigger_work(
    launcher: RunLauncher,
    name: str,
    lname: str,
    work: Callable[[], None],
    qkey: tuple[str, str, str],
    finished: threading.Event,
    run_id: str,
    done: threading.Event | None,
) -> None:
    """Submit trigger work to the pool/system lane; roll back and fail the placeholder on failure."""
    try:
        if _eng()._system_lane(name, lname):
            launcher.submit_system(work)  # bounded system lane: never queued behind long runs in the pool
        else:
            launcher.submit(work)
    except Exception:
        # Submit failed (e.g. invalid FABRIKANT_WORKERS when building the pool):
        # do not suppress the trigger permanently — remove the entry and fail the placeholder.
        _clear_queued_trigger(qkey, finished, done)
        with contextlib.suppress(Exception):
            _fail_queued_record(name, run_id, _t(_MSG_WORKER_START_FAILED), clear_trigger=True)
        raise


def _claim_trigger_run(name: str, lname: str, trigger: str, initial_vars: dict | None) -> RunClaim | None:
    """Execution-time checks of a trigger run; claim or None (= discarded)."""
    claim, _reason = _eng()._claim_trigger_run_checked(name, lname, trigger, initial_vars)
    return claim


def _claim_trigger_run_checked(
    name: str, lname: str, trigger: str, initial_vars: dict | None
) -> tuple[RunClaim | None, str | None]:
    """Claim plus discard reason (the reason fails the persisted placeholder)."""
    # Check pause/disable at execution time (ADR 0019): the work item may have
    # sat in the pool queue for a long time; the scheduler only checks when
    # queueing — otherwise all waiting triggers would still run after a pause.
    if blocked := _start_block_reason(name, lname, trigger_origin=True):
        log.info("Trigger run %s/%s (%s) discarded: %s", name, lname, trigger, blocked)
        return None, blocked
    # Persistent dedup at execution time (one-off events: on_issue,
    # on_slack, on_pr reconcile keys `@<sha>`/`@u<stamp>`): the work item may have sat in the
    # pool queue for a long time while an earlier run for the same event had already finished
    # and its record been written. The poll-time dedup is then not enough — otherwise
    # all queued copies run one after another (double runs, issue #226, Oct 2026).
    # Plain `on_pr:#N` stays excluded: event mode intentionally fires again on PR updates.
    # Checked while holding the claim: a copy of the same trigger has the same claim key, so an
    # earlier run is either finished (record visible) or still active (claim refused). Checking
    # before the claim would leave a gap — check, earlier run finishes and releases, claim.
    # Over the limit (max_parallel), with an active run for loop + issue/PR or
    # a waiting priority claim, the trigger is discarded; the next
    # poll/cron tick tries again.
    claim = _eng().claim_run(name, lname, initial_vars)
    if claim is None:
        return None, _t("engine.no_free_slot")
    if not _is_once_trigger(trigger):
        return claim, None
    try:
        seen = _once_trigger_already_ran(name, lname, trigger)
    except BaseException:
        claim.release()
        raise
    if seen:
        claim.release()
        return None, _t("engine.trigger_already_ran")
    return claim, None


def _once_trigger_already_ran(name: str, lname: str, trigger: str) -> bool:
    """Execution-time dedup of a once trigger (checked while holding the run claim).

    ``queued`` placeholders do not count: our own persisted record carries this trigger,
    and a still-queued copy has claimed nothing (the claim and the in-memory queue dedup
    serialize the copies). A started/finished record counts."""
    if not _is_once_trigger(trigger):
        return False
    seen_statuses = tuple(s.value for s in RunStatus if s is not RunStatus.QUEUED)
    return trigger in _eng().loop_run_triggers(name, lname, statuses=seen_statuses)


def _run_callback(callback: Callable[[], None] | None, name: str, lname: str) -> None:
    """Run a trigger callback; log errors with exception type only (no abort)."""
    if callback is None:
        return
    try:
        callback()
    except Exception as e:
        log.warning("Trigger status %s/%s failed: %s", name, lname, type(e).__name__)


def _write_queued_record(
    name: str,
    lname: str,
    run_id: str,
    trigger: str,
    note: str,
    initial_vars: dict | None,
    actor: str | None = None,
    *,
    attempt: int = 0,
    retry_of: str = "",
    replay_of: str = "",
    chain_key: str = "",
    operator_note: str | None = None,
    note_origin: str = "",
):
    """Placeholder record (status `queued`): the UI shows the waiting state, and a
    server restart resumes the run (requeue_queued_runs). run_loop
    overwrites it at start; in dispatcher mode `fabrikant dispatch` claims it."""
    record: dict[str, Any] = {
        "id": run_id,
        "project": name,
        "loop": lname,
        "trigger": trigger,
        "note": note,
        NOTE_ORIGIN_FIELD: note_origin_for(trigger, actor, note_origin),
        "started": config.utcnow().isoformat(),
        "status": "queued",
        # Copy: the store redacts string values in place (observability.redact_run_record);
        # the caller's dict must keep the real trigger payload for the run itself.
        "queued_vars": encode_queued_vars(initial_vars, note=note, operator_note=operator_note),
        "steps": [],
        "started_by": actor,
        "approved_by": None,
        "rejected_by": None,
    }
    if attempt:
        record["attempt"] = attempt
    if retry_of:
        record["retry_of"] = retry_of
    if replay_of:
        record["replay_of"] = replay_of
    if chain_key:
        record["trigger_key"] = chain_key
    # New: file missing; requeue after restart: an existing queued placeholder is overwritten.
    STORE.write(name, run_id, record, allow_missing=True)


def start_priority_run(
    name: str,
    lname: str,
    trigger: str,
    *,
    run_id: str,
    note: str = "",
    initial_vars: dict | None = None,
    actor: str | None = None,
    operator_note: str | None = None,
    note_origin: str = "",
) -> bool:
    """Start a manual run (UI/API/chat) in a daemon thread — never discard.

    If a slot is free, it runs immediately. Otherwise (limit reached or run for
    loop + issue/PR active) it is persisted as `queued` and waits with
    priority over trigger runs (ADR 0015). Returns True if queued.
    :class:`EnqueueError` if the worker does not start (claim/wait counter are then
    free again). Delegates to the one start use case (`start_run`, priority path)."""
    return start_run(
        name,
        lname,
        trigger,
        run_id=run_id,
        note=note,
        operator_note=operator_note,
        note_origin=note_origin,
        initial_vars=initial_vars,
        actor=actor,
        priority=True,
    )


def _start_priority_run(
    name: str,
    lname: str,
    trigger: str,
    *,
    run_id: str,
    note: str = "",
    initial_vars: dict | None = None,
    actor: str | None = None,
    operator_note: str | None = None,
    note_origin: str = "",
) -> bool:
    """Priority path of `start_run`: blocking claim, queued record only when busy (ADR 0015)."""
    if config.execution_is_dispatcher():
        # Dispatcher mode: always enqueue; `fabrikant dispatch` claims and executes the run.
        _eng()._write_queued_record(
            name,
            lname,
            run_id,
            trigger,
            note,
            initial_vars,
            actor,
            operator_note=operator_note,
            note_origin=note_origin,
        )
        return True
    queued = False

    def work(held: RunClaim) -> None:
        try:
            # Disabled while waiting (ADR 0019) → do not start any more.
            if blocked := _start_block_reason(name, lname, trigger_origin=False):
                log.info("Run %s/%s discarded: %s", name, lname, blocked)
                _fail_queued_record(name, run_id, blocked)
                return
            run_kwargs: dict[str, Any] = {
                "trigger": trigger,
                "note": note,
                "initial_vars": initial_vars,
                "run_id": run_id,
                "held_scope": held.scope,
                "claim_held": True,
                "actor": actor,
            }
            if operator_note is not None:
                run_kwargs["operator_note"] = operator_note
            if note_origin:
                run_kwargs["note_origin"] = note_origin
            run_request(name, lname, **run_kwargs)
        except Exception as e:
            log.exception("Run %s/%s failed: %s", name, lname, e)
            _fail_queued_record(name, run_id, str(e), classify_exception(e))

    def on_start_error() -> None:
        if queued:
            _fail_queued_record(name, run_id, _t(_MSG_WORKER_START_FAILED))

    def on_queued() -> None:
        nonlocal queued
        queued = True
        _eng()._write_queued_record(
            name,
            lname,
            run_id,
            trigger,
            note,
            initial_vars,
            actor,
            operator_note=operator_note,
            note_origin=note_origin,
        )

    try:
        spawn_priority_worker(name, lname, initial_vars, work=work, on_queued=on_queued, on_start_error=on_start_error)
    except WorkerStartError as e:
        # Documented enqueue failure (worker start); unexpected bugs stay distinct.
        raise EnqueueError(str(e)) from e
    return queued


def spawn_priority_worker(
    project: str,
    loop: str,
    variables: dict | None,
    *,
    claim: RunClaim | None = None,
    work: Callable[[RunClaim], None],
    on_queued: Callable[[], None] | None = None,
    on_start_error: Callable[[], None] | None = None,
    exclude_run_id: str | None = None,
) -> bool:
    """Daemon thread for a run with priority over trigger runs (ADR 0015).

    The helper first claims non-blockingly. If no slot is free,
    it synchronously registers a priority waiter and the thread waits
    blockingly for the slot. `work(held)` catches its own errors; the
    claim is released afterwards in any case. If the thread does not start,
    the claim is released or the wait counter taken back,
    `on_start_error()` is called and :class:`WorkerStartError` is raised.
    `exclude_run_id` (resume): the resumed run does not block its own
    claim (ADR 0043). Returns whether the run was queued."""
    scope = lock_key(project, loop)
    held = claim if claim is not None else _eng().claim_run(project, loop, variables, exclude_run_id=exclude_run_id)
    queued = held is None
    if queued:
        _queue_priority_waiter(scope, on_queued, on_start_error)
    target = functools.partial(
        _run_priority_target,
        project,
        loop,
        variables,
        work=work,
        held=held,
        on_start_error=on_start_error,
        exclude_run_id=exclude_run_id,
    )
    try:
        _eng()._get_launcher().submit_priority(target)
    except RuntimeError as e:
        _rollback_priority_submission(held, scope, on_start_error)
        raise WorkerStartError(str(e)) from e
    return queued


def _queue_priority_waiter(
    scope: str,
    on_queued: Callable[[], None] | None,
    on_start_error: Callable[[], None] | None,
) -> None:
    """Register a priority waiter and roll it back if persisting the queued record fails."""
    _eng().mark_priority_waiter(scope, +1)
    if on_queued is None:
        return
    try:
        on_queued()
    except Exception:
        _eng().mark_priority_waiter(scope, -1)
        if on_start_error is not None:
            on_start_error()
        raise


def _run_priority_target(
    project: str,
    loop: str,
    variables: dict | None,
    work: Callable[[RunClaim], None],
    *,
    held: RunClaim | None,
    on_start_error: Callable[[], None] | None,
    exclude_run_id: str | None,
) -> None:
    """Wait for the priority slot when queued and run the work under the acquired claim."""
    try:
        acquired = held or _eng().claim_run(
            project, loop, variables, blocking=True, registered=True, exclude_run_id=exclude_run_id
        )
    except Exception:
        # The claim gave up (e.g. run store unreadable): fail the queued record instead of stranding it.
        if on_start_error is not None:
            on_start_error()
        raise
    assert acquired is not None  # blocking=True always returns a claim  # nosec B101 # internal invariant, not input validation
    try:
        work(acquired)
    finally:
        acquired.release()


def _rollback_priority_submission(
    held: RunClaim | None,
    scope: str,
    on_start_error: Callable[[], None] | None,
) -> None:
    """Release a claim or wait counter after the launcher failed to start the priority worker."""
    if held is not None:
        held.release()
    else:
        _eng().mark_priority_waiter(scope, -1)
    if on_start_error is not None:
        on_start_error()


def _fail_queued_record(
    name: str, run_id: str, error: str, failure: Failure | None = None, *, clear_trigger: bool = False
) -> None:
    """A still `queued` record (run_loop failed before writing, e.g.
    loop unknown) becomes `error` — otherwise it would hang in the UI forever.

    `clear_trigger` (discarded before its claim — busy/paused/duplicate/submit
    failure): the run never started, so its trigger must not count as done for
    reconcile dedup (`loop_run_triggers`); the next poll/cron tick fires again."""
    rec = _eng().get_run(run_id, name)
    if rec and rec.get("status") == "queued":
        rec["status"] = "error"
        rec["error"] = error
        if clear_trigger:
            rec["trigger"] = ""
        rec.update((failure or Failure()).fields())
        # Compare-and-set: if run_loop has meanwhile taken over the record (running), it stays.
        with contextlib.suppress(PreconditionError):
            STORE.write(name, run_id, rec, expect=RunStatus.QUEUED)


def _slack_claimed_callback(
    project: str, loop: str, trigger: str, initial_vars: dict | None
) -> Callable[[], None] | None:
    """Rebuild the `on_claimed` callback of a persisted on_slack run after a restart.

    The scheduler's closure (mark the alert started in its state file) died with
    the process; the queued record's variables carry channel/ts/text, so the
    callback can be rebuilt here. Without it the alert would stay `pending` in
    the state file and be discarded as a duplicate on every poll."""
    if not initial_vars or not trigger.startswith(slack.TRIGGER_PREFIX):
        return None
    channel = str(initial_vars.get(slack.VAR_CHANNEL) or "")
    ts = str(initial_vars.get(slack.VAR_TS) or "")
    if not channel or not ts:
        return None
    alert = slack.Alert(text=str(initial_vars.get(slack.VAR_TEXT) or ""), channel=channel, ts=ts)
    path = slack.state_path(project, loop)

    def claimed() -> None:
        slack.mark_started(path, alert)

    return claimed


def _restart_cron_claimed(project: str, loop: str, gate: threading.Event) -> Callable[[], None]:
    """Register the start gate of a requeued cron run once it claims (see ``_restart_cron_gates``)."""

    def claimed() -> None:
        with _queued_guard:
            _eng()._restart_cron_gates[(project, loop)] = gate

    return claimed


def _requeue_trigger_run(run: dict, trigger: Any, variables: dict | None, operator_note: str | None = None) -> bool:
    """Requeue a persisted scheduler-trigger record through the trigger path; False if still in flight."""
    # A requeued cron run covers the new Scheduler's on_start fire of its
    # loop: hand it a gate event (set when the run finishes) and register
    # it on claim, so the scheduler gates on the requeued run instead of
    # firing a duplicate — or releasing early via the in-memory dedup.
    gate = threading.Event() if str(trigger) == "cron" else None
    on_claimed = (
        _restart_cron_claimed(run["project"], run["loop"], gate)
        if gate is not None
        else _slack_claimed_callback(run["project"], run["loop"], str(trigger), variables)
    )
    extra: dict[str, Any] = {"note_origin": str(run[NOTE_ORIGIN_FIELD])} if run.get(NOTE_ORIGIN_FIELD) else {}
    return start_run(
        run["project"],
        run["loop"],
        trigger,
        run_id=run["id"],
        note=run.get("note", ""),
        operator_note=operator_note,
        initial_vars=variables,
        actor=run.get("started_by"),
        persist=False,
        done=gate,
        on_claimed=on_claimed,
        **extra,
    )


def _requeue_run(run: dict, trigger: Any, variables: dict | None, operator_note: str | None = None) -> bool:
    """Requeue one persisted record through its origin path; False if a trigger copy is still in flight."""
    if _is_trigger_origin(str(trigger)):
        return _requeue_trigger_run(run, trigger, variables, operator_note)
    extra: dict[str, Any] = {"note_origin": str(run[NOTE_ORIGIN_FIELD])} if run.get(NOTE_ORIGIN_FIELD) else {}
    start_priority_run(
        run["project"],
        run["loop"],
        trigger,
        run_id=run["id"],
        note=run.get("note", ""),
        operator_note=operator_note,
        initial_vars=variables,
        actor=run.get("started_by"),
        **extra,
    )
    return True


def requeue_queued_runs() -> list[str]:
    """Server start: requeue persisted `queued` runs (manual and trigger, ADR 0075 stage 2).

    Manual records go through the priority path (paused allowed, disabled blocks);
    scheduler-trigger records through the trigger path (pool/system lane, paused
    or disabled discards) — the record keeps its id and queued variables."""
    if config.execution_is_dispatcher():
        # Dispatcher mode: queued records are already the queue; the dispatcher claims them itself.
        return []
    started = []
    for run in list_runs(limit=None):
        if run.get("status") != "queued":
            continue
        trigger = run.get("trigger", "manual")
        variables, operator_note = decode_queued_vars(run.get("queued_vars"))
        try:
            if not _requeue_run(run, trigger, variables or None, operator_note):
                continue
        except RuntimeError as e:
            log.warning("Requeue %s failed: %s", run["id"], e)
            continue
        started.append(run["id"])
    return started
