"""Run records: run slots (project and loop max_parallel, dedup, priority), directories, list/get.

Reading goes exclusively through the run store (:data:`fabrikant.runstore.STORE`, ADR 0034) — JSON or
SQL backend. Run logs (``runs/<project>/<id>.log``) remain files."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from . import config, metrics, run_lease, sessionlog
from .i18n import t
from .runmodel import Run, RunStatus, StepStatus
from .runstore import STORE, RecordError, RunStoreError, parse_run, valid_project, valid_run_id
from .safepath import path_below

LOCK_KEY_SEP = "::"  # separates project and loop in the scope key; forbidden in names (specs._validate_spec)
CLAIM_KEY_VAR = "_fabrikant_claim_dedupe_key"

# Status mark per step status (CLI `runs show`, `fabrikant run`).
STEP_MARKS = {"pass": "✔", "fail": "✖", "timeout": "⏱", "error": "✖", "waiting": "⏸", StepStatus.SKIPPED.value: "–"}


def uses_worktree(loop: dict) -> bool:
    """Loop needs a run worktree (default). ``worktree: false`` = no (ADR 0020)."""
    return loop.get("worktree", True) is not False


def uses_system_lane(loop: dict | None) -> bool:
    """Trigger runs of this loop use the bounded system lane instead of the worker pool (``lane: system``), so
    housekeeping such as a token refresh never queues behind long agent runs. The lane's cap
    (FABRIKANT_SYSTEM_WORKERS) is the enforcement; validation's step allowlist only describes light loops."""
    return bool(loop) and loop.get("lane") == "system"


def lane_step_defaults(loop: dict, step: dict) -> dict:
    """Step with the lane's defaults: in a ``lane: system`` loop a shell step without its own ``timeout`` gets
    :data:`config.SYSTEM_LANE_STEP_TIMEOUT_S` (instead of shell's 600 s), so one hanging command cannot hold a lane
    slot for long. Other steps are unchanged (http already defaults to 30 s)."""
    if step.get("type") == "shell" and "timeout" not in step and uses_system_lane(loop):
        return {**step, "timeout": config.SYSTEM_LANE_STEP_TIMEOUT_S}
    return step


def loop_lock_key(project: str, loop_name: str, loop: dict | None) -> str:
    """Scope key of a loop from its spec definition (ADR 0028/0020).

    Worktree loops share the project's slots (key = project name,
    limited by ``max_parallel``). Loops with ``worktree: false`` occupy
    no slot: own key per loop, they run in parallel to all
    other loops. Unknown loop (``None``) → project scope (safe default)."""
    if isinstance(loop, dict) and not uses_worktree(loop):
        return f"{project}{LOCK_KEY_SEP}{loop_name}"
    return project


def lock_key(project: str, loop_name: str) -> str:
    """Scope key for ``project``/``loop_name`` per the current spec state.

    Unknown project/loop or broken spec → project scope."""
    from .specs import load_projects  # local import: specs → branches → … (avoid import cycle)

    spec = load_projects().get(project) or {}
    loop = (spec.get("loops") or {}).get(loop_name) if not spec.get("_error") else None
    return loop_lock_key(project, loop_name, loop)


class RunClaim:
    """Occupied run slot (ADR 0028); `release()` is idempotent."""

    def __init__(self, project: str, scope: str, key: tuple[str, str, str]):
        self.scope = scope
        self._project, self._key, self._released = project, key, False

    @property
    def uses_slot(self) -> bool:
        """True if the claim occupies a ``max_parallel`` slot (worktree loop)."""
        return self.scope == self._project

    def release(self) -> None:
        global _release_seq
        with _slots_cond:
            if self._released:
                return
            self._released = True
            _release_seq += 1
            _active_keys.discard(self._key)
            if self.uses_slot:
                _slots_used[self._project] = max(0, _slots_used.get(self._project, 0) - 1)
            _slots_cond.notify_all()


log = logging.getLogger(__name__)
# Errors of a run store that a queued (blocking) claim retries; anything else is a bug and propagates.
_STORE_ERRORS = (OSError, RunStoreError, RecordError, sqlite3.Error)

_slots_cond = threading.Condition()
# Counts releases: a paused-run lookup made outside the lock is only valid if none happened meanwhile.
_release_seq = 0
_slots_used: dict[str, int] = {}
_active_keys: set[tuple[str, str, str]] = set()
# Priority waiters per scope (approved resumes, queued manual runs): new
# trigger runs yield to them, otherwise they starve (ADR 0015).
_priority_waiters: dict[str, int] = {}
# Blocking (queued) claims per (project, loop): trigger runs of a loop with its own `max_parallel` yield to them,
# and the schedule view shows them as the loop's waiting runs (ADR 0028, amendment 2026-12-08).
_loop_waiters: dict[tuple[str, str], int] = {}


def max_parallel_for(project: str, spec: dict | None = None) -> int:
    """Allowed parallel worktree runs of a project.

    From `max_parallel` of the spec (default `config.DEFAULT_MAX_PARALLEL`). Specs
    without `repo:` work without isolation directly in `root` → fixed 1 (ADR 0028).
    `spec` already loaded → no repeated `load_projects()`."""
    from .specs import load_projects

    try:
        if spec is None:
            spec = load_projects().get(project) or {}
        if spec and not spec.get("repo"):
            return 1
        value = int(spec.get("max_parallel", config.DEFAULT_MAX_PARALLEL))
    except (OSError, ValueError, TypeError):
        value = config.DEFAULT_MAX_PARALLEL
    return max(1, value)


def exclusive_groups(project: str, spec: dict | None = None) -> dict[str, str]:
    """Loop → `exclusive_group` of the spec: loops of the same group never run at the same time for the same
    issue/PR (e.g. `review-pr` + `pr-reply`: no review of a head that the running fix is about to replace).
    Like the dedup, the check against running runs is process-local; concurrent processes for the same
    project are unsupported (ADR 0028)."""
    from .specs import load_projects

    try:
        if spec is None:
            spec = load_projects().get(project) or {}
    except (OSError, ValueError) as e:
        log.warning("%s: spec unreadable, exclusive_group is not enforced for this claim: %s", project, e)
        return {}
    loops = spec.get("loops") or {}
    return {
        name: group
        for name, lp in loops.items()
        if isinstance(lp, dict) and isinstance((group := lp.get("exclusive_group")), str) and group
    }


def loop_limits(project: str, spec: dict | None = None) -> dict[str, int]:
    """Loop → its own `max_parallel` (loops without one are left out): at most that many runs of the loop at once,
    across all issues/PRs, on top of the project's limit. Applies to every loop of the project, also
    ``worktree: false`` and ``lane: system`` loops. Process-local like the project slots (ADR 0028)."""
    from .specs import load_projects

    try:
        if spec is None:
            spec = load_projects().get(project) or {}
    except (OSError, ValueError) as e:
        log.warning("%s: spec unreadable, loop max_parallel is not enforced for this claim: %s", project, e)
        return {}
    loops = spec.get("loops") or {}
    if not isinstance(loops, dict):
        return {}
    return {
        name: limit
        for name, lp in loops.items()
        if isinstance(lp, dict)
        and isinstance((limit := lp.get("max_parallel")), int)
        and not isinstance(limit, bool)
        and limit >= 1
    }


def loop_running(project: str, loop: str) -> int:
    """Claimed (running) runs of a loop in this process (call under `_slots_cond`); dedup makes keys unique."""
    return sum(1 for p, lp, _ in _active_keys if p == project and lp == loop)


def _group_busy(key: tuple[str, str, str], groups: Mapping[str, str]) -> bool:
    """Is another loop of the same `exclusive_group` already running for the same issue/PR?"""
    project, loop, item = key
    group = groups.get(loop)
    if not group or not item:
        return False
    return any(p == project and i == item and lp != loop and groups.get(lp) == group for p, lp, i in _active_keys)


def dedupe_key(variables: dict | None) -> str:
    """Issue/PR reference of a run ("" = loop without reference, e.g. cron)."""
    for k in config.DEDUPE_VARS:
        if variables and variables.get(k) not in (None, ""):
            return f"{k}={variables[k]}"
    return ""


def claim_item(variables: Mapping | None) -> str:
    """Issue/PR reference a run is claimed under: the one recorded at its start (:data:`CLAIM_KEY_VAR`),
    else derived from its vars (also for runs that started without a reference and got one later)."""
    return (variables or {}).get(CLAIM_KEY_VAR) or dedupe_key(dict(variables or {}))


def mark_priority_waiter(scope: str, delta: int) -> None:
    """Count priority waiters of a scope (:func:`lock_key`) (+1 when queueing, -1 on abort)."""
    with _slots_cond:
        n = _priority_waiters.get(scope, 0) + delta
        if n > 0:
            _priority_waiters[scope] = n
        else:
            _priority_waiters.pop(scope, None)
        _slots_cond.notify_all()


def paused_dedupe_keys(
    project: str,
    loop: str,
    exclude_run_id: str | None = None,
    *,
    also: Iterable[str] = (),
    skip: Callable[[dict], bool] | None = None,
) -> set[str]:
    """Issue/PR references (:func:`dedupe_key`) of paused `needs_approval` runs of loop `loop`
    (and of the loops in `also`, e.g. the other members of its `exclusive_group`).

    `exclude_run_id` leaves out the run that is being resumed itself —
    its own record would otherwise block the resume. `skip` leaves out further records."""
    loops = {loop, *also}
    keys: set[str] = set()
    for r in STORE.load_records(project, RunStatus.NEEDS_APPROVAL):
        if r.get("id") == exclude_run_id or r.get("loop") not in loops or (skip and skip(r)):
            continue
        vars_ = r.get("vars")
        variables = vars_ if isinstance(vars_, dict) else {}
        key = claim_item(variables)
        if key:
            keys.add(key)
    return keys


class _StoreRetry:
    """Bounded retries with backoff for the store reads of a blocking claim."""

    def __init__(self, project: str, blocking: bool):
        self.project, self.blocking, self.failures = project, blocking, 0

    def delay(self, error: Exception) -> float:
        """Seconds to wait before reading again; re-raises `error` once the claim must give up."""
        self.failures += 1
        if not self.blocking or self.failures >= config.CLAIM_STORE_MAX_ATTEMPTS:
            raise error
        log.warning(t("runs.claim_store_error", project=self.project, e=error))
        return min(config.CLAIM_STORE_RETRY_SECONDS * 2 ** (self.failures - 1), config.CLAIM_STORE_RETRY_MAX_SECONDS)


@dataclass(frozen=True)
class _ClaimRequest:
    """What one claim asks for, and the checks that decide whether it can be granted."""

    key: tuple[str, str, str]  # (project, loop, issue/PR)
    scope: str
    limit: int | None  # max_parallel; None = the loop needs no slot
    groups: Mapping[str, str]  # loop -> exclusive_group
    blocking: bool
    exclude_run_id: str | None
    loop_limit: int | None = None  # the loop's own max_parallel; None = no loop limit

    def _free_apart_from_loop_limit(self) -> bool:
        project = self.key[0]
        return (
            self.key not in _active_keys
            and not _group_busy(self.key, self.groups)
            and (self.limit is None or _slots_used.get(project, 0) < self.limit)
        )

    def _loop_full(self) -> bool:
        return self.loop_limit is not None and loop_running(self.key[0], self.key[1]) >= self.loop_limit

    def is_free(self) -> bool:
        """No active run holds the key or its group and a project and loop slot is available
        (call under `_slots_cond`)."""
        return self._free_apart_from_loop_limit() and not self._loop_full()

    def waits_for_loop_slot_only(self) -> bool:
        """Only the loop's own limit is in the way (call under `_slots_cond`): the claim then waits without
        holding back trigger runs of the project's other loops."""
        return self._loop_full() and self._free_apart_from_loop_limit()

    def must_yield(self) -> bool:
        """A non-blocking claim yields to queued claims of its scope, and to queued runs of its own loop if
        the loop has a limit (call under `_slots_cond`)."""
        project, loop, _ = self.key
        return bool(
            _priority_waiters.get(self.scope) or (self.loop_limit is not None and _loop_waiters.get((project, loop)))
        )

    def paused_loops(self) -> list[str]:
        """Loops whose paused runs hold the item: group-mates, and for trigger claims the own loop
        (a blocking claim ignores it, ADR 0043)."""
        loop = self.key[1]
        group = self.groups.get(loop)
        mates = [lp for lp, g in self.groups.items() if g == group and lp != loop] if group else []
        return mates if self.blocking else [loop, *mates]

    def paused_conflict(self) -> bool:
        """Is the item held by a paused run? Reads the run store.

        A resume ignores group-mates that started after it: two paused group-mates on one issue/PR
        would otherwise wait for each other forever once both are approved. Run ids start with their
        timestamp, so the older run goes first."""
        project, loop, item = self.key
        loops = self.paused_loops()
        if not item or not loops:
            return False

        def is_younger_mate(record: dict) -> bool:
            resumed = self.exclude_run_id
            return bool(resumed) and record.get("loop") != loop and str(record.get("id")) > str(resumed)

        return item in paused_dedupe_keys(project, loops[0], self.exclude_run_id, also=loops[1:], skip=is_younger_mate)


def _read_resumed(run_id: str, project: str, retry: _StoreRetry) -> dict | None:
    """Record of the run being resumed (a blocking claim rides out store errors)."""
    while True:
        try:
            return STORE.get_record(run_id, project)
        except _STORE_ERRORS as e:
            time.sleep(retry.delay(e))


def _wait_without_priority(scope: str, seconds: float | None) -> None:
    """Wait (holding `_slots_cond`) without holding back trigger runs: an approval or a broken store
    can take long. No notify: no waiter depends on the count, and mutual wake-ups would spin."""
    _priority_waiters[scope] = _priority_waiters.get(scope, 0) - 1
    try:
        _slots_cond.wait(seconds)
    finally:
        _priority_waiters[scope] = _priority_waiters.get(scope, 0) + 1


def _take(request: _ClaimRequest) -> bool:
    """Wait for and reserve the requested key. False: a non-blocking claim cannot be granted.

    The store is read outside the lock, so a slow store does not stall other claims and releases.
    A pause is persisted before its claim is released, so a lookup is still valid if no release
    happened since it started; otherwise it is repeated."""
    retry = _StoreRetry(request.key[0], request.blocking)
    while True:
        with _slots_cond:
            if not (request.is_free() and (request.blocking or not request.must_yield())):
                if not request.blocking:
                    return False
                if request.waits_for_loop_slot_only():
                    # Released by the loop's own runs (notify on release); other loops' triggers go ahead.
                    _wait_without_priority(request.scope, None)
                else:
                    _slots_cond.wait()
                continue
            seen = _release_seq
        pause_for = 0.0
        try:
            held_by_pause = request.paused_conflict()
        except _STORE_ERRORS as e:
            held_by_pause, pause_for = True, retry.delay(e)
        with _slots_cond:
            if held_by_pause:
                if not request.blocking:
                    return False
                # A decision (approve/reject) does not notify the condition: re-check periodically.
                _wait_without_priority(request.scope, pause_for or config.PAUSED_GROUP_RECHECK_SECONDS)
                continue
            if seen != _release_seq or not request.is_free():
                continue
            if not request.blocking and request.must_yield():
                return False
            _active_keys.add(request.key)
            if request.limit is not None:
                _slots_used[request.key[0]] = _slots_used.get(request.key[0], 0) + 1
            return True


def claim_run(
    project: str,
    loop: str,
    variables: dict | None = None,
    *,
    blocking: bool = False,
    registered: bool = False,
    exclude_run_id: str | None = None,
) -> RunClaim | None:
    """Reserves a run (ADR 0028): dedup, `exclusive_group`, project slot (max_parallel, worktree loops only) and
    loop slot (the loop's own max_parallel, :func:`loop_limits`, every loop).

    None if for loop + issue/PR a run is already active or paused
    (`needs_approval`) (dedup), another loop of the same `exclusive_group` runs for this
    issue/PR (:func:`exclusive_groups`), the limit
    is reached or a priority waiter in the same scope is waiting (ADR 0015) and
    `blocking=False`. `blocking=True` is a priority claim: it waits for a
    free slot **and** for the end of an active run of the same loop +
    issue/PR (resume after approval, queued manual run), and new
    non-blocking claims yield to it meanwhile. ``registered=True``: the
    caller has already registered synchronously via :func:`mark_priority_waiter`
    (before the thread start, so trigger runs yield immediately); the entry
    is removed again here. A blocking claim also waits while a group-mate
    (same `exclusive_group`) is paused for approval on the same issue/PR; it
    does not count as a priority waiter meanwhile. `exclude_run_id` (resume):
    the resumed run itself does not block its own claim. A blocking claim
    retries run-store errors and raises after `CLAIM_STORE_MAX_ATTEMPTS`. A blocking claim that waits only
    for a loop slot does not hold back trigger runs of other loops."""
    scope = lock_key(project, loop)
    if blocking and not registered:
        mark_priority_waiter(scope, +1)
    if blocking:
        _mark_loop_waiter(project, loop, +1)
    try:
        resumed = _read_resumed(exclude_run_id, project, _StoreRetry(project, blocking)) if exclude_run_id else None
        item = ((resumed or {}).get("vars") or {}).get(CLAIM_KEY_VAR) or claim_item(variables)
        request = _ClaimRequest(
            key=(project, loop, item),
            scope=scope,
            limit=max_parallel_for(project) if scope == project else None,
            groups=exclusive_groups(project) if item else {},
            blocking=blocking,
            exclude_run_id=exclude_run_id,
            loop_limit=loop_limits(project).get(loop),
        )
        if not _take(request):
            return None
    finally:
        if blocking:
            mark_priority_waiter(scope, -1)
            _mark_loop_waiter(project, loop, -1)
    return RunClaim(project, scope, request.key)


def _mark_loop_waiter(project: str, loop: str, delta: int) -> None:
    """Count queued (blocking) claims of a loop (+1 while it waits, -1 when it got or gave up its claim)."""
    with _slots_cond:
        n = _loop_waiters.get((project, loop), 0) + delta
        if n > 0:
            _loop_waiters[(project, loop)] = n
        else:
            _loop_waiters.pop((project, loop), None)


def has_priority_waiter(scope: str) -> bool:
    """True if a priority claim is waiting in the scope (:func:`lock_key`)."""
    with _slots_cond:
        return bool(_priority_waiters.get(scope))


def slot_snapshot() -> dict:
    """Slots & waiters per scope (schedule view): used/limit context without spec access.

    `slots_used`/`priority_waiters` per scope, `active` = active (project, loop,
    dedupe) keys — the UI can derive from them what a waiting run is
    concretely waiting for (slot free? same loop+issue active?). `loop_waiters` = queued runs per
    ``project::loop`` (manual/chat/API runs, approved resumes)."""
    with _slots_cond:
        return {
            "slots_used": dict(_slots_used),
            "active": [list(k) for k in _active_keys],
            "priority_waiters": {k: v for k, v in _priority_waiters.items() if v},
            "loop_waiters": {f"{p}{LOCK_KEY_SEP}{lp}": n for (p, lp), n in _loop_waiters.items() if n},
        }


def runs_dir_for(project: str) -> Path:
    d = config.RUNS_DIR / project
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_runs(project: str | None = None) -> list[Run]:
    """Typed runs of all or one project (unsorted); unloadable records are skipped.

    Read path of the :class:`~fabrikant.runstore.RunStore`; ``project`` is the directory name. Unloadable
    records (with reason) are provided by ``STORE.load_report()``."""
    return STORE.load_all(project)


def find_run(run_id: str, project: str | None = None) -> Run | None:
    """Typed run by id (optionally in the project); None if unknown or unloadable."""
    return STORE.get(run_id, project)


def pending_approval_runs(project: str | None = None) -> list[Run]:
    """Runs in status ``needs_approval`` (approval open or queued), newest first.

    Typed counterpart to :func:`pending_approvals` (``list[dict]``). The dict-based
    function is replaced by this one in step 2 (ADR 0034, #276) and removed —
    callers should use :func:`pending_approval_runs`."""
    out = [r for r in load_runs(project) if r.status is RunStatus.NEEDS_APPROVAL]
    out.sort(key=lambda r: r.started, reverse=True)
    return out


class LastRun(TypedDict):
    """JSON projection of the most recent run of a loop (``failure_kind`` ``""`` = none)."""

    status: str
    finished: str
    id: str
    failure_kind: str


def last_run_per_loop(runs: Iterable[Run]) -> dict[str, LastRun]:
    """Most recent run (by ``started``) per loop as {loop: LastRun}.

    Expects *all* runs of a project (:func:`load_runs` or :func:`parse_runs`),
    not just the N newest — otherwise rarely running loops appear in the UI
    as "never ran". Runs without loop are skipped; unloadable records
    (missing ``id``, unknown status) were already discarded during parsing."""
    newest: dict[str, Run] = {}
    for r in runs:
        cur = newest.get(r.loop)
        if r.loop and (cur is None or r.started > cur.started):
            newest[r.loop] = r
    return {
        loop: {
            "status": r.status.value,
            "finished": r.finished,
            "id": r.id,
            "failure_kind": r.failure_kind.value if r.failure_kind else "",
        }
        for loop, r in newest.items()
    }


def _started_key(r: dict) -> str:
    """Sort key: `started` as string (damaged non-strings sort as empty)."""
    started = r.get("started")
    return started if isinstance(started, str) else ""


def list_runs(project: str | None = None, limit: int | None = 50) -> list[dict]:
    """Run records (without steps_output), newest first; limit=None = all."""
    # Collect all runs, then sort globally by start time and only then
    # truncate. (Formerly: early return per project directory → with several
    # projects the "newest" of the first directory came first, no matter
    # how old they were.)
    out = STORE.load_records(project)
    out.sort(key=_started_key, reverse=True)
    return out[:limit]


def load_records(project: str | None = None) -> list[dict]:
    """Raw run records (without steps_output) of all or one project, unsorted."""
    return STORE.load_records(project)


def parse_runs(records: Iterable[dict], project: str) -> list[Run]:
    """Raw records of `project` → typed runs; unloadable ones are skipped (like :func:`load_runs`)."""
    out = []
    for rec in records:
        try:
            out.append(parse_run(rec, project))
        except RecordError:
            continue
    return out


def select_pending_approvals(records: Iterable[dict]) -> list[dict]:
    """Records in status `needs_approval` with valid `id` from `records`, newest first."""
    out = [r for r in records if r.get("status") == "needs_approval" and isinstance(r.get("id"), str) and r["id"]]
    out.sort(key=_started_key, reverse=True)
    return out


def pending_approvals(project: str | None = None) -> list[dict]:
    """Open approval requests: runs in status `needs_approval`, newest first.

    .. note::
        Typed counterpart: :func:`pending_approval_runs` (``list[Run]``). This
        dict-based function is removed in step 2 (ADR 0034, #276) —
        new callers should use :func:`pending_approval_runs`.

    `steps_output` is removed as in :func:`list_runs`. project=None →
    all projects. The UI shows from it the count per project and the
    expandable list (click opens the run-log modal with the
    approval context). Records without a valid (non-empty string) `id` are
    skipped so a damaged record does not topple `/api/projects`.
    Whoever has the records loaded anyway uses :func:`select_pending_approvals`."""
    return select_pending_approvals(load_records(project))


def loop_run_triggers(project: str, loop: str, statuses: tuple[str, ...] | None = None) -> set[str]:
    """Trigger strings (e.g. "on_issue:#12") of all runs of `project`/`loop`.

    Persistent source for reconcile triggers (survives restarts). `statuses`
    optionally filters by run status; without a filter every run counts. Unreadable
    records are skipped by the store; unexpected errors (e.g.
    PermissionError, DB error) are NOT swallowed but propagated to the
    calling error path (on_issue poll or scheduler loop) —
    an incomplete set would break the reconcile idempotence (double run)."""
    if not valid_project(project):
        return set()
    return STORE.loop_triggers(project, loop, statuses)


def reap_orphaned_runs() -> list[str]:
    """Server start: orphaned 'running' records → error (no alert, log only).

    A 'running' record is orphaned unless another live process still holds its liveness
    lease (:mod:`fabrikant.run_lease`, e.g. a CLI ``fabrikant run`` started before the
    server); such runs are left alone. `needs_approval` stays (paused, resumable).
    Every cleaned-up run updates its retry chain (ADR 0036: the
    restart consumes the attempt, the next one is planned after backoff).
    Returns the cleaned-up run ids."""
    from . import retry_chains  # local: retry_chains imports get_run from this module
    from .specs import load_projects

    reaped: list[str] = []
    projects: dict[str, dict] | None = None  # load once, only when a run is cleaned up
    try:
        running = STORE.load_records(status=RunStatus.RUNNING)
    except (OSError, RunStoreError) as e:
        print(t("runs.fabrikant_orphaned_runs_unreadable", e=e))
        running = []
    for r in running:
        project, run_id = r["project"], r.get("id", "")
        if run_lease.is_held_elsewhere(project, run_id):
            print(f"[fabrikant] run {run_id} is still alive in another process → not reaped")
            continue
        # Via the store: precondition `running` — a run that has meanwhile a
        # different status is not overwritten (PreconditionError → skip).
        try:
            r = STORE.reap(project, run_id, error=t("runs.restart_error"))
        except (RunStoreError, OSError):
            continue
        sessionlog.finish_orphaned_run(run_id, r["finished"])
        if projects is None:
            projects = load_projects()
        retry_chains.record_run_end(project, r, projects)
        metrics.FABRIKANT_REAPED_RUNS_TOTAL.inc(reason="restart")
        reaped.append(run_id)
        print(f"[fabrikant] orphaned run {run_id} → error (restart)")
    # Release remaining claims of runs that are no longer running (ADR 0036,
    # decision 3) — otherwise the chain would stay claimed forever.
    retry_chains.release_stale_claims()
    return reaped


_valid_run_id = valid_run_id
_valid_project = valid_project


def get_run(run_id: str, project: str | None = None) -> dict | None:
    """Raw run record by id; first in the project, otherwise across all projects (fallback).

    None if id/project is invalid, the run is unknown or its record is broken (is logged)."""
    if not _valid_run_id(run_id) or (project and not _valid_project(project)):
        return None
    try:
        found = STORE.get_record(run_id, project) if project else None
        return found if found is not None else STORE.get_record(run_id)
    except RunStoreError as e:
        print(t("runs.fabrikant_run_unreadable", run_id=run_id, e=e))
        return None


def export_run(run_id: str, project: str | None = None) -> dict | None:
    """Run record + session log as a JSON-capable dict (``fabrikant runs export``).

    ``session_log`` contains ``events``/``checkpoints``/``artifacts`` (both backends).
    None if the run is unknown (like :func:`get_run`)."""
    rec = get_run(run_id, project)
    if rec is None:
        return None
    return {**rec, "session_log": sessionlog.session_log_dump(run_id)}


def show_run(run_id: str, project: str | None = None) -> str | None:
    """Human-readable single run (``fabrikant runs show``): fields, steps with status mark,
    session-log counts. None if the run is unknown (like :func:`get_run`)."""
    rec = get_run(run_id, project)
    if rec is None:
        return None
    lines = [
        f"{rec['id']}  {rec['project']}/{rec['loop']}  {rec['status']}",
        t("runs.started_ended", v1=rec.get("started", ""), v2=rec.get("finished", "")),
        f"  Trigger: {rec.get('trigger', '')}" + (f"  Notiz: {rec['note']}" if rec.get("note") else ""),
    ]
    for s in rec.get("steps", []):
        lines.append(
            f"  {STEP_MARKS.get(s.get('status'), '?')} {s.get('name', '')} [{s.get('type', '')}] {s.get('summary', '')}"
        )
    log = sessionlog.session_log_dump(run_id)
    lines.append(
        f"  Session log: {len(log['events'])} events, {len(log['checkpoints'])} checkpoints, "
        f"{len(log['artifacts'])} artifacts"
    )
    return "\n".join(lines)


def get_run_log_path(run_id: str, project: str | None = None) -> Path | None:
    """Path of the log file (`runs/<project>/<id>.log`); None on invalid id/project or missing file."""
    if not _valid_run_id(run_id):
        return None
    if project:
        if not _valid_project(project):
            return None
        f = path_below(config.RUNS_DIR, project, f"{run_id}.log")
        return f if f.is_file() else None
    if config.RUNS_DIR.is_dir():
        for d in config.RUNS_DIR.iterdir():
            f = path_below(d, f"{run_id}.log")
            if f.is_file():
                return f
    return None


def get_run_log(run_id: str, project: str | None = None) -> str | None:
    """Raw run log (`runs/<project>/<id>.log`) as text.

    None if the id is invalid or no log file exists (e.g.
    runs that ran before the log feature)."""
    f = get_run_log_path(run_id, project)
    return f.read_text(encoding="utf-8") if f else None
