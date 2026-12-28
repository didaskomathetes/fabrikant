"""Run records: run slots (project and loop max_parallel, dedup, priority), directories, list/get.

Reading goes exclusively through the run store (:data:`fabrikant.runs.store.STORE`, ADR 0034, SQL
only). Run logs go through the run log port (:mod:`fabrikant.runs.log`, ADR 0083): files
(``runs/<project>/<id>.log``) by default, the database (``run_log_*`` tables) on Kubernetes."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from .. import config, metrics, sessionlog
from ..i18n import t
from ..steprecords import effective_status, effective_summary
from . import lease as run_lease
from .model import APPROVAL_QUEUED_VIEW, Run, RunStatus, StepStatus
from .store import STORE, RecordError, RunStoreError, parse_run, valid_project, valid_run_id

LOCK_KEY_SEP = "::"  # separates project and loop in the scope key; forbidden in names (specs._validate_spec)
CLAIM_KEY_VAR = "_fabrikant_claim_dedupe_key"

# Status mark per step status (CLI `runs show`, `fabrikant run`).
STEP_MARKS = {"pass": "✔", "fail": "✖", "timeout": "⏱", "error": "✖", "waiting": "⏸", StepStatus.SKIPPED.value: "–"}  # nosec B105 # status symbol map, not a password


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
    from ..specs import load_projects  # local import: specs → branches → … (avoid import cycle)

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


_log = logging.getLogger(__name__)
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
    from ..specs import load_projects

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
    from ..specs import load_projects

    try:
        if spec is None:
            spec = load_projects().get(project) or {}
    except (OSError, ValueError) as e:
        _log.warning("%s: spec unreadable, exclusive_group is not enforced for this claim: %s", project, e)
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
    from ..specs import load_projects

    try:
        if spec is None:
            spec = load_projects().get(project) or {}
    except (OSError, ValueError) as e:
        _log.warning("%s: spec unreadable, loop max_parallel is not enforced for this claim: %s", project, e)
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


def _change_priority(scope: str, delta: int) -> None:
    """Adjust the priority waiters of `scope` (call under `_slots_cond`); removes empty entries."""
    n = _priority_waiters.get(scope, 0) + delta
    if n > 0:
        _priority_waiters[scope] = n
    else:
        _priority_waiters.pop(scope, None)


def mark_priority_waiter(scope: str, delta: int) -> None:
    """Count priority waiters of a scope (:func:`lock_key`) (+1 when queueing, -1 on abort)."""
    with _slots_cond:
        _change_priority(scope, delta)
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
        _log.warning(t("runs.claim_store_error", project=self.project, e=error))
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


class _Uncounted:
    """Keeps a blocking claim out of the priority count; restores it on exit (balanced on errors).

    Scope changes happen under `_slots_cond`, while the body may sleep or wait without the lock."""

    def __init__(self, scope: str):
        self.scope, self.active = scope, False

    def __enter__(self) -> _Uncounted:
        with _slots_cond:
            self.drop()
        return self

    def __exit__(self, *_exc: object) -> None:
        with _slots_cond:
            self.restore()

    def drop(self) -> None:
        """Leave the priority count (call under `_slots_cond`); no-op if already out.

        No notify: no waiter depends on the count, and mutual wake-ups would spin."""
        if not self.active:
            _change_priority(self.scope, -1)
            self.active = True

    def restore(self) -> None:
        """Re-enter the priority count (call under `_slots_cond`); no-op if already counted."""
        if self.active:
            _change_priority(self.scope, +1)
            self.active = False


def _await_slot(request: _ClaimRequest, uncounted: _Uncounted) -> bool:
    """Wait (call under `_slots_cond`) until the claim can be checked. False: a non-blocking claim yields.

    Waiting for a project slot or a busy key is counted, also after a pause was found before;
    waiting only for the loop's own slot is not (ADR 0028)."""
    while not (request.is_free() and (request.blocking or not request.must_yield())):
        if not request.blocking:
            return False
        uncounted.restore()
        if request.waits_for_loop_slot_only():
            with uncounted:
                _slots_cond.wait()
        else:
            _slots_cond.wait()
    return True


def _prepare_lookup(request: _ClaimRequest, uncounted: _Uncounted, known_pause: bool) -> int | None:
    """Wait for a ready claim and capture the release sequence for the pause lookup. None: claim yields.

    Leaves the priority count under the same lock before re-reading a known pause (#63)."""
    with _slots_cond:
        if not _await_slot(request, uncounted):
            return None
        if known_pause:
            uncounted.drop()
        return _release_seq


def _read_pause(request: _ClaimRequest, retry: _StoreRetry, uncounted: _Uncounted) -> bool | None:
    """Read whether a paused run holds the item; None: backed off after a store error and retries.

    Only the backoff sleep after a store error is uncounted, and it leaves the count as it found it:
    an already uncounted claim (re-reading a known pause) stays out, a counted claim is restored afterwards."""
    try:
        return request.paused_conflict()
    except _STORE_ERRORS as e:
        delay = retry.delay(e)  # re-raises for non-blocking claims, which are never counted
        if uncounted.active:
            time.sleep(delay)
        else:
            with uncounted:
                time.sleep(delay)
        return None


def _wait_on_pause(request: _ClaimRequest, uncounted: _Uncounted) -> bool:
    """Wait uncounted on a known pause re-check (ADR 0043); False: a non-blocking claim cannot be granted.

    Stays uncounted after the wait until `_await_slot` or `_take` restores the count. The wait is bounded
    because a decision (approve/reject) does not notify the condition."""
    if not request.blocking:
        return False
    with _slots_cond:
        uncounted.drop()
        _slots_cond.wait(config.PAUSED_GROUP_RECHECK_SECONDS)
    return True


def _reserve(request: _ClaimRequest, seen: int) -> bool | None:
    """Reserve the claim if still valid (call under `_slots_cond`). None: state changed, retry."""
    if seen != _release_seq or not request.is_free():
        return None
    if not request.blocking and request.must_yield():
        return False
    _active_keys.add(request.key)
    if request.limit is not None:
        _slots_used[request.key[0]] = _slots_used.get(request.key[0], 0) + 1
    return True


def _take(request: _ClaimRequest) -> bool:
    """Wait for and reserve the requested key. False: a non-blocking claim cannot be granted.

    The store is read outside the lock, so a slow store does not stall other claims and releases.
    A pause is persisted before its claim is released, so a lookup is still valid if no release
    happened since it started. A blocking claim is out of the priority count only while it waits on
    or re-reads a known pause (#63), backs off after a store error, or waits for its own loop slot;
    while it waits for a project slot or a busy key it is counted, also after finding a pause before."""
    retry = _StoreRetry(request.key[0], request.blocking)
    uncounted = _Uncounted(request.scope)
    known_pause = False
    try:
        while True:
            seen = _prepare_lookup(request, uncounted, known_pause)
            if seen is None:
                return False
            held = _read_pause(request, retry, uncounted)
            if held is None:
                continue
            if held:
                known_pause = True
                if _wait_on_pause(request, uncounted):
                    continue
                return False
            known_pause = False
            with _slots_cond:
                uncounted.restore()
                outcome = _reserve(request, seen)
            if outcome is not None:
                return outcome
    finally:
        with _slots_cond:
            uncounted.restore()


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

    Read path of the run store (:class:`~fabrikant.runs.store.BaseRunStore`); ``project`` is the directory name.
    Unloadable
    records (with reason) are provided by ``STORE.load_report()``."""
    return STORE.load_all(project)


def find_run(run_id: str, project: str | None = None) -> Run | None:
    """Typed run by id (optionally in the project); None if unknown or unloadable."""
    return STORE.get(run_id, project)


def pending_approval_runs(project: str | None = None) -> list[Run]:
    """Runs that wait for a human decision (:func:`awaits_human`; not the approved ones waiting for a slot), newest
    first.

    Typed counterpart to :func:`pending_approvals` (``list[dict]``). The dict-based
    function is replaced by this one in step 2 (ADR 0034, #276) and removed —
    callers should use :func:`pending_approval_runs`."""
    out = [r for r in load_runs(project) if awaits_human(r)]
    out.sort(key=lambda r: r.started, reverse=True)
    return out


class LastRun(TypedDict):
    """JSON projection of the most recent run of a loop (``failure_kind`` ``""`` = none)."""

    status: str
    finished: str
    id: str
    failure_kind: str
    approval_queued: str  # set: approved, waiting for a slot (:func:`is_queued_resume`); "" otherwise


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
            "approval_queued": r.approval_queued if is_queued_resume(r) else "",
        }
        for loop, r in newest.items()
    }


def _list_key(r: dict) -> tuple[str, str, str]:
    """Sort key of ``list_runs``: (started, project, id) — the fields of :func:`runquery.sort_key`.

    Started alone leaves runs that began at the same instant in storage scan order (glob order of
    the JSON directory, SQLite natural order): the list would flip between calls and machines.
    The project/id tie-break makes it deterministic — newest first, id descending among equal
    timestamps."""
    started = r.get("started")
    return (
        started if isinstance(started, str) else "",
        str(r.get("project") or ""),
        str(r.get("id") or ""),
    )


def list_runs(project: str | None = None, limit: int | None = 50) -> list[dict]:
    """Run records (without steps_output), newest first; limit=None = all."""
    # Collect all runs, then sort globally by (started, project, id) and only then
    # truncate. (Formerly: early return per project directory → with several
    # projects the "newest" of the first directory came first, no matter
    # how old they were.)
    out = STORE.load_records(project)
    out.sort(key=_list_key, reverse=True)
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


def awaits_human(run: Mapping | Run) -> bool:
    """The run waits for a human decision: paused (``needs_approval``) and not yet approved.

    An approved run whose resume waits for a free project or loop slot keeps the status ``needs_approval`` and gets
    ``approval_queued`` (ADR 0015, ADR 0028 amendment 2026-12-08): it is decided and only waits for a slot
    (:func:`is_queued_resume`). Every count or list of "awaiting approval" goes through this helper (issue #397);
    the web UI mirrors it as ``awaitsHuman`` in ``app.js``."""
    if isinstance(run, Run):
        return run.status is RunStatus.NEEDS_APPROVAL and not run.approval_queued
    return run.get("status") == RunStatus.NEEDS_APPROVAL.value and not run.get("approval_queued")


def is_queued_resume(run: Mapping | Run) -> bool:
    """Approved, and its resume waits for a free slot (``needs_approval`` + ``approval_queued``, ADR 0015)."""
    if isinstance(run, Run):
        return run.status is RunStatus.NEEDS_APPROVAL and bool(run.approval_queued)
    return run.get("status") == RunStatus.NEEDS_APPROVAL.value and bool(run.get("approval_queued"))


def display_status(run: Mapping) -> str:
    """Status to show: :data:`~fabrikant.runs.model.APPROVAL_QUEUED_VIEW` for an approved run waiting for a slot,
    otherwise the stored status (CLI lists; the web UI mirrors it as ``runStatusKey``)."""
    return APPROVAL_QUEUED_VIEW if is_queued_resume(run) else str(run.get("status") or "")


class QueuedResume(TypedDict):
    """An approved run that waits for a slot (``queue.queued_resumes`` of ``/api/schedule``, the project view, the run
    view). ``waits_for``: ``loop`` (the loop's own ``max_parallel``), ``project`` (the project's ``max_parallel``) or
    ``run`` (a ``worktree: false`` loop without a limit: another run of the loop on the same issue/PR). ``limit`` and
    ``running`` belong to that scope (``running``/``limit`` are 0 for ``run``). ``position``: 1-based place in line
    among the scope's waiting runs (approved resumes and queued runs, by the time they started waiting; the slot
    goes to whichever waiter is woken first, so it is a good estimate, not a promise); ``waiting`` = the length of
    that line. ``approved_by``/``approved_at``: who approved (``None`` without auth or when it was decided on a
    decision request) and when the approval was queued."""

    id: str
    project: str
    loop: str
    trigger: str
    note: str
    approved_by: str | None
    approved_at: str
    waits_for: str
    limit: int
    running: int
    position: int
    waiting: int


def _str_field(rec: Mapping, key: str) -> str:
    value = rec.get(key)
    return value if isinstance(value, str) else ""


def queued_resumes(
    records: Iterable[Mapping], specs: Mapping[str, dict], snap: Mapping | None = None
) -> list[QueuedResume]:
    """Approved runs waiting for a slot (:func:`is_queued_resume`) in ``records`` with what they wait for and their
    place in line (:class:`QueuedResume`), oldest approval first. ``specs``: project → spec (limits); ``snap``: a
    :func:`slot_snapshot` (taken here if omitted). Slot counts are process-local like the slots themselves."""
    records = [r for r in records if isinstance(r.get("id"), str) and r["id"]]
    if not any(is_queued_resume(r) for r in records):
        return []
    snap = snap if snap is not None else slot_snapshot()
    loop_running: dict[tuple[str, str], int] = {}
    for project, loop, _item in snap["active"]:
        loop_running[(project, loop)] = loop_running.get((project, loop), 0) + 1

    def scope_of(rec: Mapping) -> tuple[str, tuple[str, ...], int, int]:
        """(waits_for, line key, limit, running) of a waiting run."""
        project, loop = _str_field(rec, "project"), _str_field(rec, "loop")
        spec = specs.get(project) or {}
        limit = loop_limits(project, spec).get(loop)
        if limit is not None:
            return "loop", (project, loop), limit, loop_running.get((project, loop), 0)
        loop_def = (spec.get("loops") or {}).get(loop) if isinstance(spec.get("loops"), dict) else None
        if loop_def is None or uses_worktree(loop_def):
            return "project", (project,), max_parallel_for(project, spec), snap["slots_used"].get(project, 0)
        return "run", (project, loop), 0, 0

    def since(rec: Mapping) -> str:
        return _str_field(rec, "approval_queued") if is_queued_resume(rec) else _str_field(rec, "started")

    lines: dict[tuple[str, ...], list[Mapping]] = {}
    scopes: dict[str, tuple[str, tuple[str, ...], int, int]] = {}
    for rec in records:
        if not (is_queued_resume(rec) or rec.get("status") == RunStatus.QUEUED.value):
            continue
        scope = scope_of(rec)
        scopes[rec["id"]] = scope
        lines.setdefault(scope[1], []).append(rec)
    out: list[QueuedResume] = []
    for line in lines.values():
        line.sort(key=lambda r: (since(r), r["id"]))
        for pos, rec in enumerate(line, 1):
            if not is_queued_resume(rec):
                continue
            waits_for, _key, limit, running = scopes[rec["id"]]
            approver = rec.get("approved_by")
            out.append(
                {
                    "id": rec["id"],
                    "project": _str_field(rec, "project"),
                    "loop": _str_field(rec, "loop"),
                    "trigger": _str_field(rec, "trigger"),
                    "note": _str_field(rec, "note"),
                    "approved_by": approver if isinstance(approver, str) and approver else None,
                    "approved_at": _str_field(rec, "approval_queued"),
                    "waits_for": waits_for,
                    "limit": limit,
                    "running": running,
                    "position": pos,
                    "waiting": len(line),
                }
            )
    out.sort(key=lambda e: (e["approved_at"], e["id"]))
    return out


def select_pending_approvals(records: Iterable[dict]) -> list[dict]:
    """Records that wait for a human decision (:func:`awaits_human`) with valid `id` from `records`, newest first.
    Approved runs waiting for a slot are not among them (:func:`queued_resumes`)."""
    out = [r for r in records if awaits_human(r) and isinstance(r.get("id"), str) and r["id"]]
    out.sort(key=_list_key, reverse=True)
    return out


def pending_approvals(project: str | None = None) -> list[dict]:
    """Open approval requests: runs that wait for a human decision (:func:`awaits_human`), newest first.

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
    lease (:mod:`fabrikant.runs.lease` — host-local file lease or heartbeat row in the
    shared store, ADR 0075 stage 2 — e.g. a CLI ``fabrikant run`` started before the
    server, or a run whose orchestrator lives on another host sharing only the database);
    such runs are left alone. `needs_approval` stays (paused, resumable).
    Every cleaned-up run updates its retry chain (ADR 0036: the
    restart consumes the attempt, the next one is planned after backoff).
    Returns the cleaned-up run ids."""
    from .. import retry_chains  # local: retry_chains imports get_run from this module
    from ..specs import load_projects

    reaped: list[str] = []
    projects: dict[str, dict] | None = None  # load once, only when a run is cleaned up
    try:
        running = STORE.load_records(status=RunStatus.RUNNING)
    except (OSError, RunStoreError) as e:
        _log.warning(t("runs.fabrikant_orphaned_runs_unreadable", e=e))
        running = []
    for r in running:
        project, run_id = r["project"], r.get("id", "")
        if run_lease.is_held_elsewhere(project, run_id):
            _log.info("run %s is still alive in another process → not reaped", run_id)
            continue
        # Via the store: precondition `running` — a run that has meanwhile a
        # different status is not overwritten (PreconditionError → skip).
        try:
            error = sessionlog.interrupted_error(t("runs.restart_error"), run_id)
            r = STORE.reap(project, run_id, error=error)
        except (RunStoreError, OSError):
            continue
        run_lease.forget(project, run_id)  # the dead owner's store lease row goes with the run
        if projects is None:
            projects = load_projects()
        retry_chains.record_run_end(project, r, projects)
        metrics.FABRIKANT_REAPED_RUNS_TOTAL.inc(reason="restart")
        reaped.append(run_id)
        _log.warning("orphaned run %s → error (restart)", run_id)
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
        _log.warning(t("runs.fabrikant_run_unreadable", run_id=run_id, e=e))
        return None


#: How far a replay or retry chain is followed at most (guards a broken record that links in a circle).
CHAIN_MAX = 50


def linked_runs(run_id: str, project: str, link: str) -> list[dict]:
    """The records linked from ``run_id`` by ``link`` (``replay_of`` or ``retry_of``), nearest first."""
    out: list[dict] = []
    seen = {run_id}
    current = get_run(run_id, project)
    while current is not None and len(out) < CHAIN_MAX:
        target = str(current.get(link) or "")
        if not target or target in seen:
            break
        seen.add(target)
        current = get_run(target, project)
        if current is not None:
            out.append(current)
    return out


def export_run(run_id: str, project: str | None = None) -> dict | None:
    """Run record + session log as a JSON-capable dict (``fabrikant runs export``).

    ``session_log`` contains ``events``/``checkpoints``/``artifacts`` (from the SQL store).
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
        f"{rec['id']}  {rec['project']}/{rec['loop']}  {display_status(rec)}",
        t("runs.started_ended", v1=rec.get("started", ""), v2=rec.get("finished", "")),
        f"  Trigger: {rec.get('trigger', '')}" + (f"  Notiz: {rec['note']}" if rec.get("note") else ""),
    ]
    if is_queued_resume(rec):
        lines.append(t("runs.approval_queued", by=rec.get("approved_by") or "-", at=rec.get("approval_queued", "")))
    for s in rec.get("steps", []):
        status, summary = effective_status(s), effective_summary(s)
        lines.append(f"  {STEP_MARKS.get(status, '?')} {s.get('name', '')} [{s.get('type', '')}] {summary}")
    log = sessionlog.session_log_dump(run_id)
    lines.append(
        f"  Session log: {len(log['events'])} events, {len(log['checkpoints'])} checkpoints, "
        f"{len(log['artifacts'])} artifacts"
    )
    return "\n".join(lines)


def get_run_log_path(run_id: str, project: str | None = None) -> Path | None:
    """Path of the log file (`<runs>/<project>/<id>.log`, or under `FABRIKANT_RUN_LOG_DIR`); None on
    invalid id/project or missing file.

    Resolved through the configured store (ADR 0083): only the ``file`` adapter has a path — with the
    ``database`` store there is none, use :func:`get_run_log` or :func:`run_log_exists`."""
    from .log import FileRunLogStore, configured_store

    store = configured_store()
    return store.find_path(project, run_id) if isinstance(store, FileRunLogStore) else None


def run_log_exists(run_id: str, project: str | None = None) -> bool:
    """Whether a run log exists in the configured store (ADR 0083 port); False on invalid ids."""
    from .log import configured_store

    return configured_store().exists(project, run_id)


def get_run_log(run_id: str, project: str | None = None) -> str | None:
    """Raw run log as text, read through the run log port (ADR 0083; file or database store).

    None if the id is invalid or no log exists (e.g. runs that ran before the log feature)."""
    from .log import configured_store

    return configured_store().read_text(project, run_id)
