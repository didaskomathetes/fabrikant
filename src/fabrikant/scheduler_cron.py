"""Cron evaluation, catch-up, ``on_start`` gating and one-time overrides.

Extracted from :mod:`fabrikant.scheduler`; the public/patchable names are
re-exported there and collaborators are resolved through the scheduler facade
so existing monkeypatches keep reaching the live implementation.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from . import config, cron, pause, retry_chains, schedule
from .i18n import t as _t
from .runstore import STORE, RunStoreError

_logger = logging.getLogger(__name__)

#: The project's other triggers wait at most this long for its `on_start` fires
#: (e.g. if the run hangs in the queue behind busy workers).
START_GATE_MAX_S = 120
#: Cron catch-up (#389): a cron minute missed between two ticks still fires if it lies within this many times the
#: cron's shortest interval (`retry_chains.cron_min_interval`), else within ``CRON_CATCHUP_DEFAULT``.
CRON_CATCHUP_FACTOR = 2
CRON_CATCHUP_DEFAULT = timedelta(hours=1)
_MINUTE = timedelta(minutes=1)


def _sched() -> Any:
    """The scheduler facade module, resolved lazily (it imports this module)."""
    from . import scheduler

    return scheduler


@dataclass
class CronState:
    """In-memory cron/on_start state of one Scheduler instance.

    ``evaluated`` maps ``(project, loop, expr)`` to the minute last evaluated
    (reset for blocked loops), ``last_fired`` maps ``(project, loop)`` to the
    minute a cron of the loop last fired, ``started`` remembers loops whose
    ``on_start`` fire is done and ``gates`` holds their running start events.
    """

    last_fired: dict[tuple[str, str], datetime] = field(default_factory=dict)
    evaluated: dict[tuple[str, str, str], datetime] = field(default_factory=dict)
    started: set[tuple[str, str]] = field(default_factory=set)
    gates: dict[str, list[tuple[threading.Event, float]]] = field(default_factory=dict)

    def forget_loop(self, project: str, loop: str) -> None:
        """Forget where the loop's crons were last evaluated (paused/disabled loop, #389)."""
        for key in [k for k in self.evaluated if k[:2] == (project, loop)]:
            del self.evaluated[key]


def _cron_chain_pending(project: str, loop: str, spec: dict) -> bool:
    """Does the loop's cron trigger have a ``pending`` retry chain (ADR 0036)?

    An unreadable chain store does not stop the cron triggers (False + log)."""
    tkey = retry_chains.trigger_key(spec, loop, "cron")
    if not tkey:
        return False
    try:
        chain = retry_chains.ChainStore().get(project, loop, tkey)
    except (OSError, ValueError) as e:
        _logger.warning(_t("scheduler.fabrikant_retry_chain_unreadable", project=project, loop=loop, e=e))
        return False
    return chain is not None and chain.state is retry_chains.ChainState.PENDING


def _catchup_window(expr: str) -> timedelta:
    """How far back a tick looks for a missed minute of the cron `expr` (#389)."""
    interval = retry_chains.cron_min_interval(expr)
    return CRON_CATCHUP_FACTOR * interval if interval else CRON_CATCHUP_DEFAULT


def due_cron_minute(expr: str, last: datetime | None, now: datetime) -> datetime | None:
    """The cron minute a tick at local time `now` fires for, or None (#389).

    `last` is the minute the trigger was last evaluated. The latest matching minute in ``(last, now]`` wins, bounded
    to the catch-up window (:func:`_catchup_window`), so a tick that took longer than a minute still fires a minute it
    jumped over, and several missed minutes fire once. Without `last` (first evaluation after server start or after a
    pause) or when the clock went back (DST), only the current minute counts: no catch-up storm after a stop."""
    cur = now.replace(second=0, microsecond=0)
    lower = cur - _MINUTE if last is None or cur < last else max(last, cur - _catchup_window(expr))
    minute = cur
    while minute > lower:
        if cron.matches(expr, minute):
            return minute
        minute -= _MINUTE
    return None


def _is_start_cron(trig: dict) -> bool:
    """Cron triggers with `on_start: true` (fire once after server start, before the other triggers)."""
    return trig.get("type") == "cron" and bool(trig.get("on_start"))


class CronMixin:
    """Scheduler methods for cron triggers and one-time overrides."""

    _cron_state: CronState

    if TYPE_CHECKING:

        def _timed(self, label: str) -> Any: ...

    def _check_cron(self, name: str, lname: str, spec: dict, trig: dict, local: datetime) -> None:
        """Cron trigger: at most one fire per tick and cron minute, with catch-up (#389).

        A matching minute that passed since the last evaluation (a slow tick jumped over it) still fires, once and
        late (:func:`due_cron_minute`). `on_start: true` additionally fires once per server process as soon as the
        trigger is active (first tick or first tick after resume) — for loops whose result may already be
        missing at start, e.g. an expired 1h token after a server pause (token-refresh)."""
        sched = _sched()
        state = self._cron_state
        key = (name, lname)
        expr = str(trig.get("cron", ""))
        cur = local.replace(second=0, microsecond=0)
        due = sched.due_cron_minute(expr, state.evaluated.get((name, lname, expr)), local)
        state.evaluated[(name, lname, expr)] = cur
        if due is not None and state.last_fired.get(key) == due:
            due = None  # another cron trigger of the loop already fired for this minute
        on_start = bool(trig.get("on_start")) and key not in state.started
        if not (on_start or due):
            return
        state.started.add(key)
        state.last_fired[key] = due or cur
        # Pending retry chain: skip the tick — the chain
        # plans the next attempt (ADR 0036, decision 2).
        if sched._cron_chain_pending(name, lname, spec):
            _logger.info(_t("scheduler.fabrikant_cron_tick_skipped_retry", name=name, lname=lname))
            return
        fire = schedule.CronFire(at=local, due=due or cur)
        if fire.late_s >= _MINUTE.total_seconds():
            _logger.warning(
                _t("scheduler.cron_fired_late", name=name, lname=lname, late=fire.late_s, due=f"{fire.due:%H:%M}")
            )
        schedule.record_cron_fire(name, lname, fire)
        if not on_start:
            sched._safe_run(name, lname, "cron")
            return
        # Restart: a cron run requeued at server start from its persisted `queued`
        # record covers this start fire — gate on its completion instead of firing
        # a second on_start run (or releasing the gate via the in-memory dedup).
        done = sched.restart_cron_gate(name, lname)
        if done is None and self._active_cron_run(name, lname):
            done = sched.inflight_trigger_event(name, lname, "cron") or threading.Event()
        fire_start = done is None
        if fire_start:
            done = threading.Event()
        state.gates.setdefault(name, []).append((done, time.monotonic() + START_GATE_MAX_S))
        if fire_start:
            sched._safe_run(name, lname, "cron", done=done)

    def _active_cron_run(self, name: str, lname: str) -> bool:
        """A queued/running cron run of the loop exists (e.g. requeued at server start,
        before its gate was registered — still queued in the pool). Store unreadable → False
        (the regular fire path; `record_cron_fire` above already touched the store)."""
        try:
            records = STORE.load_records(name)
        except (OSError, RunStoreError):
            return False
        return any(
            rec.get("loop") == lname and rec.get("trigger") == "cron" and rec.get("status") in ("queued", "running")
            for rec in records
        )

    def _start_gate_open(self, name: str) -> bool:
        """True if no `on_start` fires of the project are running any more (or their wait time is over)."""
        now = time.monotonic()
        pending = []
        for done, deadline in self._cron_state.gates.get(name, []):
            if done.is_set():
                continue
            if now >= deadline:
                _logger.warning(_t("scheduler.fabrikant_on_start_run_not", name=name, v2=START_GATE_MAX_S))
                continue
            pending.append((done, deadline))
        self._cron_state.gates[name] = pending
        return not pending

    def _fire_onetimes(self, local: datetime) -> None:
        """One-time overrides (schedule view): due entries fire like manual runs.

        Discard on `disabled` (manual runs are forbidden there, ADR 0019); `paused`
        allows them. The server-wide trigger switch holds them too. `pop_due` has
        already removed due entries; a start error reschedules the entry with
        backoff (`schedule.requeue_failed`, limited attempts, an entry meanwhile
        newly scheduled wins)."""
        sched = _sched()
        if config.triggers_paused():
            return
        for entry in schedule.pop_due(local):
            name, lname = entry["project"], entry["loop"]
            if pause.effective_state(name, lname) == pause.DISABLED:
                _logger.warning("One-time %s/%s discarded: disabled", name, lname)
                continue
            run_id = config.new_run_id(lname)
            try:
                sched.start_priority_run(
                    name,
                    lname,
                    "once",
                    run_id=run_id,
                    note=f"one-time (scheduled {entry['at']})" + (f": {entry['note']}" if entry.get("note") else ""),
                    operator_note=str(entry.get("note") or ""),
                    actor="scheduler",
                )
                _logger.info(_t("scheduler.fabrikant_one_time_started", name=name, lname=lname, run_id=run_id))
            except Exception as e:
                retry = schedule.requeue_failed(entry, local)
                outcome = f"new attempt {retry['at']}" if retry else "discarded"
                _logger.warning(
                    _t("scheduler.fabrikant_one_time_not_started", name=name, lname=lname, outcome=outcome, e=e)
                )

    def _tick_crons(self, name: str, spec: dict, loops: list[tuple[str, list[dict]]], local: datetime) -> bool:
        """Check the cron triggers of a project's active loops; True if its other triggers may run (start gate).

        Cron triggers with `on_start` first. As long as their start fire is running (e.g. token-refresh after
        a server pause), all other triggers of the project wait — otherwise they would still read
        the expired token (401) in the same tick. A deferred cron fires in a later tick (catch-up, #389)."""
        sched = _sched()
        for lname, triggers in loops:
            for trig in triggers:
                if sched._is_start_cron(trig):
                    with self._timed(f"{name}/{lname} cron"):
                        self._check_cron(name, lname, spec, trig, local)
        if not self._start_gate_open(name):
            return False
        for lname, triggers in loops:
            for trig in triggers:
                if trig.get("type") == "cron" and not sched._is_start_cron(trig):  # Start crons: already checked above
                    with self._timed(f"{name}/{lname} cron"):
                        self._check_cron(name, lname, spec, trig, local)
        return True


# Re-exported for typing/compatibility: ``RunStatus`` is used by scheduler's tick helpers.
__all__ = [
    "CRON_CATCHUP_DEFAULT",
    "CRON_CATCHUP_FACTOR",
    "START_GATE_MAX_S",
    "CronMixin",
    "CronState",
    "_MINUTE",
    "_catchup_window",
    "_cron_chain_pending",
    "_is_start_cron",
    "due_cron_minute",
]
