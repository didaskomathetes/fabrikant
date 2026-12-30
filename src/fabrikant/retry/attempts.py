"""Retry attempt execution (ADR 0036; package module :mod:`fabrikant.retry.attempts`).

:class:`_Attempt` holds a chain claim and runs (or aborts) one attempt; the scheduler
tick starts due attempts (:func:`start_due_attempts`), a restart releases stale claims
(:func:`release_stale_claims`). Collaborators that tests patch on
:mod:`fabrikant.retry_chains` (``ChainStore``, ``get_run``, ``load_projects``,
``_attempt_vars``, ``record_run_end``) are resolved through that facade at call time;
``engine``/``runs`` are imported function-locally (they import the facade). The legacy
``fabrikant.retry_attempts`` path aliases this module.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import ModuleType
from typing import TYPE_CHECKING, Any

from .. import config, pause
from ..context import note_origin_for_record
from ..gitops import SPEC_ENV_FILE_KEY, project_github
from ..i18n import t as _t
from ..runmodel import FAILED_RUN_STATUSES, InvalidTransition, RunStatus
from ..runstore import STORE, RunStoreError, attempt_of
from .chain_store import ChainState, RetryChain, _parse_iso
from .triggers import (
    _dedupe_vars,
    _is_update_trigger,
    _trigger_for_key,
    policy_for,
    pr_accepts_closed,
    pr_accepts_forks,
)

if TYPE_CHECKING:
    from ..runs import RunClaim
    from .chain_store import ChainStore

# A due attempt that could not start (no slot, loop paused,
# API error) is postponed by this time — otherwise every
# scheduler tick (2 s) would claim it again and query GitHub each time.
ATTEMPT_START_DEFER = timedelta(minutes=1)
# A blocked issue can stay blocked for days: check it much less often (no budget consumed).
BLOCKED_START_DEFER = timedelta(hours=1)
_logger = logging.getLogger(__name__)


def _rc() -> ModuleType:
    """The :mod:`fabrikant.retry_chains` facade, resolved lazily (it imports this module;
    tests patch ``retry_chains.*``)."""
    from .. import retry_chains

    return retry_chains


@dataclass(frozen=True, slots=True)
class _AttemptVars:
    """Outcome of checking an attempt's trigger (ADR 0036, gates before every attempt).

    ``vars`` set → the attempt may start. Otherwise ``reason`` names why:
    ``dismissed`` ends the chain (trigger gone, labels changed); ``blocked``
    waits for unresolved blockers; otherwise a transient wait (code-host/API error)."""

    vars: dict[str, Any] | None
    reason: str = ""
    dismissed: bool = False
    blocked: bool = False


@dataclass(frozen=True, slots=True)
class _Attempt:
    """An attempt of a chain that holds the chain claim.

    Scheduled attempts run in the worker pool (:meth:`run`): no free slot,
    pause or API error postpone them by :data:`ATTEMPT_START_DEFER`
    without consuming budget. ``manual`` (UI *retry now*,
    :meth:`run_manual`) waits like other manual runs with priority for a
    slot (ADR 0015); pause does not block (only ``disabled``). If it cannot
    start, the chain is back to ``exhausted`` and under the already
    reported run id there is an ``error`` record with the reason.
    ``accept_closed``/``accept_forks``: see :func:`pr_accepts_closed`/:func:`pr_accepts_forks`. ``actor``:
    triggering user → ``started_by`` (audit, ADR 0030). ``github_env_file``: token file
    of the project for reloading the trigger variables (``project_github``)."""

    chain: RetryChain
    run_id: str
    attempt: int
    manual: bool = False
    accept_closed: bool = False
    accept_forks: bool = False
    actor: str | None = None
    github_env_file: str | None = None
    spec: dict | None = None  # for the code host (`hosting`, `gitlab_host`)

    def blocked_reason(self) -> str | None:
        c = self.chain
        if self.manual:
            return pause.manual_block_reason(c.project, c.loop)
        return pause.trigger_block_reason(c.project, c.loop)

    def abort(self, reason: str, *, blocked: bool = False) -> None:
        """Attempt does not start: release the claim without consuming budget.

        ``blocked``: the issue waits for unresolved blockers, so a scheduled
        attempt is deferred by :data:`BLOCKED_START_DEFER` instead of
        :data:`ATTEMPT_START_DEFER`. No-op on the chain if the claim no longer
        belongs to us."""
        c = self.chain
        _logger.info(
            "%s", _t("retry_chains.fabrikant_retry_attempt_not_started", v1=self.run_id, v2=c.key, reason=reason)
        )
        now = config.utcnow()
        store = _rc().ChainStore()
        if self.manual:
            store.release_claim(
                c.project, c.loop, c.trigger_key, self.run_id, now, to=ChainState.EXHAUSTED, next_attempt_at=None
            )
            self._record_not_started(reason)
        else:
            delay = BLOCKED_START_DEFER if blocked else ATTEMPT_START_DEFER
            store.release_claim(c.project, c.loop, c.trigger_key, self.run_id, now, next_attempt_at=now + delay)

    def defer_blocked(self, reason: str) -> None:
        """Dispatcher: a queued automatic attempt waits for blockers; keep its queued
        record and claim, and move the chain's due time out by :data:`BLOCKED_START_DEFER`."""
        c = self.chain
        _logger.info(
            "%s", _t("retry_chains.fabrikant_retry_attempt_not_started", v1=self.run_id, v2=c.key, reason=reason)
        )
        now = config.utcnow()
        _rc().ChainStore().defer_claim(
            c.project,
            c.loop,
            c.trigger_key,
            self.run_id,
            now,
            next_attempt_at=now + BLOCKED_START_DEFER,
        )

    def dismiss(self, reason: str = "") -> None:
        """Trigger no longer applies (issue/PR gone or closed, trigger labels changed)."""
        c = self.chain
        _rc().ChainStore().release_claim(
            c.project,
            c.loop,
            c.trigger_key,
            self.run_id,
            config.utcnow(),
            to=ChainState.DISMISSED,
            next_attempt_at=None,
        )
        _logger.info("%s", _t("retry_chains.fabrikant_retry_chain_trigger_no", v1=c.key))
        if self.manual:
            self._record_not_started(reason or _t("retry_chains.trigger_no_longer_exists"))

    def _per_update(self) -> bool:
        """Was the retried run keyed per PR update (``on_pr:#N@u<stamp>``)? The attempt then
        uses the same key form, so the scheduler's reconcile check sees it."""
        c = self.chain
        last = _rc().get_run(c.last_run_id, c.project) if c.last_run_id else None
        return _is_update_trigger(str((last or {}).get("trigger") or ""))

    @staticmethod
    def _original_note(record: dict) -> str:
        """The note that reached the original run's prompts (``vars['note']`` when persisted, else ``note``)."""
        variables = record.get("vars")
        if isinstance(variables, dict) and "note" in variables:
            return str(variables["note"] or "")
        return str(record.get("note") or "")

    def _previous_note(self) -> tuple[str, str, str]:
        """``(display note, prompt note, recorded origin)`` of the previous attempt, for the new attempt."""
        c = self.chain
        last = _rc().get_run(c.last_run_id, c.project) if c.last_run_id else None
        if not last:
            return "", "", ""
        return (
            str(last.get("note") or ""),
            self._original_note(last),
            note_origin_for_record(last),
        )

    def _record_not_started(self, reason: str) -> None:
        """``error`` record under the run id of a manual attempt that the
        UI has already received — otherwise it would point to a run that never exists.
        An existing record (the run has begun) stays untouched."""
        c = self.chain
        if _rc().get_run(self.run_id, c.project) is not None:
            return
        now = config.utcnow().isoformat()
        record: dict[str, Any] = {
            "id": self.run_id,
            "project": c.project,
            "loop": c.loop,
            "trigger": _trigger_for_key(c.trigger_key, per_update=self._per_update()),
            "note": "",
            "started": now,
            "finished": now,
            "status": RunStatus.ERROR.value,
            "error": _t("retry_chains.retry_not_started", reason=reason),
            "steps": [],
            "started_by": self.actor,
            "approved_by": None,
            "rejected_by": None,
            "attempt": self.attempt,
            "retry_of": c.last_run_id,
            "trigger_key": c.trigger_key,
        }
        try:
            STORE.create(c.project, self.run_id, record)
        except (OSError, RunStoreError) as e:
            _logger.warning("%s", _t("retry_chains.fabrikant_retry_attempt_record_not", v1=self.run_id, e=e))

    def _prepare_attempt(self) -> _AttemptVars:
        """Check gates, load trigger variables, re-check claim ownership.

        Returns :class:`_AttemptVars`: on success ``vars`` is set; otherwise no
        attempt starts and ``reason``/``dismissed``/``blocked`` say why."""
        c = self.chain
        reason = self.blocked_reason()
        if reason:
            return _AttemptVars(None, reason)
        with project_github({SPEC_ENV_FILE_KEY: self.github_env_file}):
            result = _rc()._attempt_vars(
                c.trigger_key,
                self.spec,
                accept_closed=self.accept_closed,
                accept_forks=self.accept_forks,
                loop_name=c.loop,
            )
        if result.vars is None:
            return result
        # The claim may have been released between claim and start
        # (discard/state change release it unconditionally): the chain
        # has then already ended — do not start.
        fresh = _rc().ChainStore().get(c.project, c.loop, c.trigger_key)
        if fresh is None or fresh.claimed_run_id != self.run_id:
            return _AttemptVars(None, _t("retry_chains.claim_no_longer_held"))
        return result

    def _prepare(self) -> dict | None:
        """Check gates, load trigger variables, re-check claim ownership.

        Returns the trigger variables; None if the attempt does not start
        (chain already filed/postponed/discarded)."""
        result = self._prepare_attempt()
        if result.vars is not None:
            return result.vars
        if result.dismissed:
            self.dismiss(result.reason)
        elif result.reason:
            self.abort(result.reason, blocked=result.blocked)
        return None

    def _execute(self, scope: str, initial_vars: dict) -> None:
        """Execute the loop with a held run slot. The record carries the
        key of this chain (``chain_key``), not one computed from the
        (meanwhile possibly changed) spec."""
        from ..engine import run_loop

        c = self.chain
        note, operator_note, note_origin = self._previous_note()
        try:
            run_loop(
                c.project,
                c.loop,
                trigger=_trigger_for_key(c.trigger_key, initial_vars, per_update=self._per_update()),
                note=note,
                operator_note=operator_note,
                note_origin=note_origin,
                initial_vars=initial_vars,
                run_id=self.run_id,
                attempt=self.attempt,
                retry_of=c.last_run_id,
                held_scope=scope,
                claim_held=True,
                actor=self.actor,
                chain_key=c.trigger_key,
            )
        except Exception as e:
            _logger.warning("[fabrikant] Retry attempt %s failed: %s", self.run_id, e)
            if not self._finish_crashed(e):
                self.abort(f"Start failed: {e}")

    def _finish_crashed(self, exc: Exception) -> bool:
        """``run_loop`` aborted after the record was created (e.g.
        ``_persist`` fails): end the record as ``error`` and book the chain
        — the attempt consumes budget, otherwise a permanent crash would run
        endlessly every minute. False if there is no record (the
        attempt has not begun)."""
        from ..failures import classify_exception

        c = self.chain
        record = _rc().get_run(self.run_id, c.project)
        if record is None:
            return False
        if record.get("status") == RunStatus.RUNNING:
            record.update(
                status=RunStatus.ERROR.value,
                error=str(exc),
                finished=config.utcnow().isoformat(),
                **classify_exception(exc).fields(),
            )
            try:
                STORE.write(c.project, self.run_id, record, expect=RunStatus.RUNNING)
            except (OSError, RunStoreError) as e:
                _logger.warning("%s", _t("retry_chains.fabrikant_retry_attempt_record_not", v1=self.run_id, e=e))
        _rc().record_run_end(c.project, record)
        return True

    def enqueue(self) -> None:
        """Dispatcher mode: enqueue the attempt as a `queued` run record for `fabrikant dispatch`.

        No code-host lookup happens here (this runs on the scheduler/HTTP thread): the
        dispatcher refreshes the trigger variables with :func:`prepare_queued_attempt`
        before it claims and executes the record."""
        from ..engine import _write_queued_record

        c = self.chain
        trigger = _trigger_for_key(c.trigger_key, per_update=self._per_update())
        note, operator_note, note_origin = self._previous_note()
        _write_queued_record(
            c.project,
            c.loop,
            self.run_id,
            trigger,
            note,
            _dedupe_vars(c.trigger_key) or {},
            self.actor,
            attempt=self.attempt,
            retry_of=c.last_run_id,
            chain_key=c.trigger_key,
            operator_note=operator_note,
            note_origin=note_origin,
        )

    def run(self) -> None:
        """Scheduled attempt (worker pool): prepare, claim the run slot
        non-blockingly, execute the loop."""
        from ..runs import claim_run

        initial_vars = self._prepare()
        if initial_vars is None:
            return
        claim = claim_run(self.chain.project, self.chain.loop, initial_vars)
        if claim is None:
            self.abort(_t("retry_chains.no_run_slot_free"))
            return
        try:
            self._execute(claim.scope, initial_vars)
        finally:
            claim.release()

    def run_manual(self, held: RunClaim) -> None:
        """Manual attempt in the priority worker (:func:`fabrikant.engine.spawn_priority_worker`),
        which already holds the run slot ``held`` and releases it afterwards."""
        initial_vars = self._prepare()
        if initial_vars is not None:
            self._execute(held.scope, initial_vars)


def _attempt_for_record(record: dict) -> _Attempt | None:
    """Rebuild the :class:`_Attempt` of a queued retry record (None: not a retry record)."""
    key = str(record.get("trigger_key") or "")
    project = str(record.get("project") or "")
    loop = str(record.get("loop") or "")
    run_id = str(record.get("id") or "")
    if not key or not project or not loop or not run_id:
        return None
    chain = _rc().ChainStore().get(project, loop, key)
    if chain is None:
        chain = RetryChain(
            project=project,
            loop=loop,
            trigger_key=key,
            state=ChainState.PENDING,
            last_run_id=str(record.get("retry_of") or ""),
            claimed_run_id=run_id,
        )
    spec = _rc().load_projects().get(project) or {}
    attempt = attempt_of(record)
    actor = record.get("started_by")
    return _Attempt(
        chain,
        run_id,
        attempt,
        manual=attempt == 0 and bool(record.get("retry_of")),
        accept_closed=pr_accepts_closed(spec, loop),
        accept_forks=pr_accepts_forks(spec, loop),
        actor=actor if isinstance(actor, str) else None,
        github_env_file=spec.get(SPEC_ENV_FILE_KEY),
        spec=spec,
    )


def abort_queued_attempt(record: dict, reason: str) -> None:
    """Dispatcher: end the chain of a queued retry attempt that may not start (like `_Attempt.abort`).

    The caller fails/discards the queued record itself."""
    attempt = _attempt_for_record(record)
    if attempt is not None:
        attempt.abort(reason)


def _chain_claim_deferred(attempt: _Attempt) -> bool:
    """Dispatcher: is the chain claim of ``attempt`` deferred to a later due time?"""
    chain = _rc().ChainStore().get(attempt.chain.project, attempt.chain.loop, attempt.chain.trigger_key)
    if chain is None or chain.claimed_run_id != attempt.run_id:
        return False
    due = _parse_iso(chain.next_attempt_at)
    return due is not None and due > config.utcnow()


def queued_attempt_deferred(record: dict) -> bool:
    """Dispatcher: does this queued retry record wait on its deferred chain claim
    (e.g. unresolved blockers) and should therefore stay queued without an error record?"""
    attempt = _attempt_for_record(record)
    return attempt is not None and _chain_claim_deferred(attempt)


def prepare_queued_attempt(record: dict) -> tuple[dict | None, str | None]:
    """Dispatcher: refresh the trigger variables of a queued retry attempt before executing.

    Runs on the dispatcher (never the server's scheduler/HTTP thread). Returns
    ``(updated_record, None)`` with refreshed ``queued_vars``/``trigger`` on success, or
    ``(None, failure_reason)`` when the attempt does not start — the chain is then
    aborted/postponed or dismissed like in-process `_Attempt.abort`/`dismiss` and the
    caller fails the queued record. An automatic attempt waiting for blockers keeps its
    queued record and claim (:meth:`_Attempt.defer_blocked`); ``(None, None)`` means its
    deferred due time has not arrived yet."""
    attempt = _attempt_for_record(record)
    if attempt is None:
        return record, None
    if _chain_claim_deferred(attempt):
        return None, None
    result = attempt._prepare_attempt()
    if result.vars is None:
        if result.dismissed:
            attempt.dismiss(result.reason)
        elif result.blocked and not attempt.manual:
            attempt.defer_blocked(result.reason)
        else:
            attempt.abort(result.reason, blocked=result.blocked)
        failure = result.reason or _t("retry_chains.trigger_no_longer_exists")
        if attempt.manual:
            failure = _t("retry_chains.retry_not_started", reason=failure)
        return None, failure
    trigger = _trigger_for_key(attempt.chain.trigger_key, result.vars, per_update=attempt._per_update())
    return {**record, "trigger": trigger, "queued_vars": dict(result.vars)}, None


def _submit(attempt: _Attempt) -> None:
    if config.execution_is_dispatcher():
        attempt.enqueue()
        return
    from ..engine import _get_launcher  # local: engine imports this module

    _get_launcher().submit(attempt.run)


def _spawn_manual(attempt: _Attempt) -> None:
    """Start a manual attempt with priority: immediately, or it waits for the
    slot (like manual runs, ADR 0015). RuntimeError if the thread does not start."""
    if config.execution_is_dispatcher():
        attempt.enqueue()
        return
    from ..engine import spawn_priority_worker  # local: engine imports this module

    c = attempt.chain
    spawn_priority_worker(c.project, c.loop, _dedupe_vars(c.trigger_key), work=attempt.run_manual)


def _end_chain(store: ChainStore, chain: RetryChain, to: ChainState, now: datetime, why: str) -> None:
    """End an unclaimed chain (developed further in parallel → do nothing)."""
    with contextlib.suppress(InvalidTransition):
        store.transition(
            chain.project, chain.loop, chain.trigger_key, to=to, now=now, next_attempt_at=None, expect_claim=""
        )
        _logger.info("[fabrikant] Retry chain %s: %s → %s", chain.key, why, to)


def start_due_attempts(projects: dict[str, dict] | None = None) -> list[str]:
    """Start due attempts (ADR 0036, decision 5) — also after restart.

    Exactly one starter per chain (the claim succeeds for exactly one). Paused/
    disabled loops wait until release and consume no budget.
    A deleted loop ends the chain as ``dismissed``; if retry is meanwhile
    disabled for the loop, it is filed as ``exhausted``. Whether issue/PR
    still apply is checked by the attempt in the worker (:meth:`_Attempt.run`) — the
    scheduler tick makes no GitHub lookups. ``projects``: already loaded
    specs (scheduler tick); None = load yourself. Returns the started run ids."""
    store = _rc().ChainStore()
    now = config.utcnow()
    started: list[str] = []
    due = store.due(now)
    if not due:
        return started
    specs: dict[str, dict] = _rc().load_projects() if projects is None else projects
    for chain in due:
        spec = specs.get(chain.project)
        if spec is None or spec.get("_error"):
            continue  # Project missing/broken: chain stays pending (next tick)
        if chain.loop not in (spec.get("loops") or {}):
            _end_chain(store, chain, ChainState.DISMISSED, now, _t("retry_chains.loop_no_longer_exists"))
            continue
        if policy_for(spec, chain.loop) is None:
            _end_chain(store, chain, ChainState.EXHAUSTED, now, _t("retry_chains.retry_disabled_for_the_loop"))
            continue
        if pause.trigger_blocked(chain.project, chain.loop):
            continue  # paused/disabled: waits, no budget consumption
        # Derive the attempt number from the last run (ADR 0036, decision 3).
        last = _rc().get_run(chain.last_run_id, chain.project) if chain.last_run_id else None
        attempt = attempt_of(last) + 1
        run_id = config.new_run_id(chain.loop)
        if not store.claim(chain.project, chain.loop, chain.trigger_key, run_id, now):
            continue  # another starter got the attempt
        started.append(run_id)
        _logger.info(
            "%s", _t("retry_chains.fabrikant_retry_attempt_for_run", attempt=attempt, v2=chain.key, run_id=run_id)
        )
        _submit(
            _Attempt(
                chain,
                run_id,
                attempt,
                accept_closed=pr_accepts_closed(spec, chain.loop),
                accept_forks=pr_accepts_forks(spec, chain.loop),
                github_env_file=spec.get(SPEC_ENV_FILE_KEY),
                spec=spec,
            )
        )
    return started


def release_stale_claims() -> int:
    """Restart: release claims of runs that are no longer running (ADR 0036,
    decision 3). The reaper (ADR 0035) has previously ended the runs as
    ``interrupted`` and updated the chain; what remains are claims
    whose run is missing or whose end never reached the chain. A finished
    run is booked afterwards (:func:`record_run_end`), otherwise the claim is only
    released. Returns the number of released claims."""
    store = _rc().ChainStore()
    now = config.utcnow()
    freed = 0
    for chain in store.all():
        if not chain.is_claimed:
            continue
        run = _rc().get_run(chain.claimed_run_id, chain.project)
        status = run.get("status") if run is not None else None
        if status in (RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.NEEDS_APPROVAL):
            continue  # attempt still queued/running/dispatcher-owned
        if run is not None and status in (
            *FAILED_RUN_STATUSES,
            RunStatus.PASS,
            RunStatus.REJECTED,
            RunStatus.CANCELED,
        ):
            _rc().record_run_end(chain.project, run)
        if chain.next_attempt_at == "":
            # Forced claim (retry now): the attempt never wrote a
            # run record → back to exhausted. A
            # pending chain without next_attempt_at would never be due again
            # (cron loop dead).
            store.release_claim(
                chain.project,
                chain.loop,
                chain.trigger_key,
                chain.claimed_run_id,
                now,
                to=ChainState.EXHAUSTED,
                next_attempt_at=None,
            )
        else:
            store.release_claim(chain.project, chain.loop, chain.trigger_key, chain.claimed_run_id, now)
        freed += 1
        _logger.info(
            "%s", _t("retry_chains.fabrikant_retry_chain_claim_released", v1=chain.key, v2=chain.claimed_run_id)
        )
    return freed
