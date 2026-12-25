"""Retry chains (ADR 0036): retry state per (project, loop, trigger).

A chain holds ``(project, loop, trigger_key)``, ``state``, ``next_attempt_at``,
``last_run_id`` and ``claimed_run_id`` — nothing more. Attempt count and history
live on the runs (``attempt``, ``retry_of``) and are derived via ``last_run_id``.
The state machine is small (``pending → exhausted | resolved |
dismissed``, ``exhausted → pending | resolved | dismissed``); the runs keep
their own state machine from ADR 0034.

Storage (JSON phase, until the SQL store #277): ``state/retry-chains.json`` under
the exclusive file lock (:mod:`fabrikant.filelock`), atomic write
(temp file + ``rename``). Uniqueness (at most one ``pending`` chain
per key) and claim (``claimed_run_id`` ``NULL`` → run id, conditional on
``state = 'pending'`` and ``next_attempt_at <= now``) are the same operations
as in the SQL store (ADR 0036, decision 3).

The claim belongs to the running attempt: only the run with ``claimed_run_id``
decides about the chain when it fails, and every end of an attempt
(failure, rejection, restart, start not possible) releases it again.

Module layout: the policy lives in :mod:`fabrikant.retry.policy`, the store in
:mod:`fabrikant.retry.chain_store`, the trigger-key / cron policy in
:mod:`fabrikant.retry.triggers` and attempt execution in :mod:`fabrikant.retry.attempts`.
This module keeps the run-outcome decision, the attempt variables, the backfill and the UI
actions, and re-exports the moved public names (identical objects). The legacy
``fabrikant.retry_chains`` path is a compatibility alias for this module.
"""

from __future__ import annotations

import logging
import urllib.error
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, cast

from .. import config, pause
from ..failures import parse_kind, parse_retry_after
from ..gitops import SPEC_ENV_FILE_KEY
from ..hosting import Issue, PullRequest, get_provider
from ..i18n import t as _t
from ..runmodel import FAILED_RUN_STATUSES, FailureKind, InvalidTransition, RunStatus
from ..runs import get_run as get_run  # re-export: retry_attempts resolves it here (tests patch it)
from ..runs import load_records
from ..runstore import attempt_of
from ..specs import load_projects
from .attempts import (
    ATTEMPT_START_DEFER,
    BLOCKED_START_DEFER,
    _Attempt,
    _AttemptVars,
    _spawn_manual,
    queued_attempt_deferred,
    release_stale_claims,
    start_due_attempts,
)
from .chain_store import (
    _UNSET,
    CHAIN_TRANSITIONS,
    ChainState,
    ChainStore,
    ChainStoreCorrupt,
    ClaimConflict,
    RetryBlocked,
    RetryChain,
    _parse_iso,
)
from .policy import RetryPolicy
from .triggers import (
    _GH_KEY_RE,
    cron_min_interval,
    key_for_record,
    parse_trigger_key,
    policy_for,
    pr_accepts_closed,
    pr_accepts_forks,
    pr_reconciles_per_head,
    trigger_key,
    trigger_labels_hold,
    trigger_repo,
    trigger_skips_blocked,
    validate_retry_cron,
)
from .triggers import (
    _cron_interval_cache as _cron_interval_cache,
)
from .triggers import (
    _trigger_for_key as _trigger_for_key,
)

log = logging.getLogger(__name__)

# Minimum spacing between backfilled pending chains of the same loop: the n-th
# chain is due at least n * BACKFILL_STAGGER after the backfill run.
BACKFILL_STAGGER = timedelta(seconds=60)

__all__ = [
    "ATTEMPT_START_DEFER",
    "BLOCKED_START_DEFER",
    "CHAIN_TRANSITIONS",
    "BackfillSummary",
    "ChainAction",
    "ChainDecision",
    "ChainState",
    "ChainStore",
    "ChainStoreCorrupt",
    "ClaimConflict",
    "RetryBlocked",
    "RetryChain",
    "RunEnd",
    "backfill_chains",
    "cron_min_interval",
    "dismiss_chain",
    "key_for_record",
    "on_run_finished",
    "on_run_finished_safe",
    "parse_trigger_key",
    "policy_for",
    "pr_accepts_closed",
    "pr_accepts_forks",
    "pr_reconciles_per_head",
    "queued_attempt_deferred",
    "record_run_end",
    "release_stale_claims",
    "retry_now",
    "start_due_attempts",
    "trigger_key",
    "trigger_repo",
    "validate_retry_cron",
]


# ---------------------------------------------------------------- Chain updates


@dataclass(frozen=True, slots=True)
class RunEnd:
    """The facts of a finished (or paused) run that are relevant for the chain."""

    run_id: str
    status: str | None
    kind: FailureKind
    attempt: int = 0
    retry_of: str = ""
    finished: datetime | None = None
    retry_after: datetime | None = None
    retry_blocked: bool = False

    @classmethod
    def from_record(cls, record: dict, now: datetime) -> RunEnd:
        return cls(
            run_id=str(record.get("id") or ""),
            status=record.get("status"),
            kind=parse_kind(record.get("failure_kind")),
            attempt=attempt_of(record),
            retry_of=str(record.get("retry_of") or ""),
            finished=_parse_iso(str(record.get("finished") or "")) or now,
            retry_after=parse_retry_after(record.get("retry_after")),
            retry_blocked=record.get("retry_blocked") is True,
        )

    def belongs_to(self, chain: RetryChain | None) -> bool:
        """Is the run an attempt of this chain?

        Yes if it holds the claim — or (without claim, e.g. legacy data) if
        it is the successor of the chain's last run."""
        if chain is None:
            return False
        if chain.is_claimed:
            return chain.claimed_run_id == self.run_id
        return bool(self.retry_of) and self.retry_of == chain.last_run_id


class ChainAction(StrEnum):
    NONE = "none"  # write nothing
    CREATE = "create"  # new chain
    TRANSITION = "transition"  # state change (+ claim release)


@dataclass(frozen=True, slots=True)
class ChainDecision:
    """Result of :func:`_decide_outcome`.

    ``target=None`` for ``TRANSITION``: state stays (only fields/claim).
    ``next_attempt_at``: ``_UNSET`` = unchanged, ``None`` = delete,
    ``datetime`` = set. ``attempt``: attempt count for :func:`_chain_info`.
    ``in_chain=False``: the run belongs to no chain — alerts as without retry."""

    action: ChainAction
    target: ChainState | None = None
    next_attempt_at: datetime | None | object = _UNSET
    last_run_id: str | None = None
    attempt: int = 0
    in_chain: bool = True


_NOT_IN_CHAIN = ChainDecision(ChainAction.NONE, in_chain=False)


def _chain_info(chain: RetryChain | None, policy: RetryPolicy | None, decision: ChainDecision) -> dict[str, Any]:
    """Info for UI/alerts: chain present? State, next attempt, budget."""
    if chain is None or not decision.in_chain:
        return {"in_chain": False}
    return {
        "in_chain": True,
        "state": chain.state.value,
        "next_attempt_at": chain.next_attempt_at,
        "attempt": decision.attempt,
        "max": policy.max if policy else 0,
    }


def _decide_outcome(chain: RetryChain | None, policy: RetryPolicy | None, run: RunEnd) -> ChainDecision:
    """Pure chain decision at the end of a run (ADR 0036, decision 4).

    - ``pass`` (of any run) → ``resolved``.
    - If *another* run holds the claim, only that one decides — do nothing.
    - ``rejected`` or ``canceled`` of an attempt → ``dismissed`` (human decision, ADR 0098).
    - Not yet finished (``needs_approval``): do nothing, the claim stays.
    - Failure of an attempt of a finished chain (e.g. discarded during the
      attempt): plans nothing any more.
    - Failure of a foreign run while the chain is ``pending`` (e.g.
      manual run in backoff): the chain keeps planning unchanged, the budget
      stays.
    - Failure without policy, with a class outside ``on`` or ``n >= max``:
      an attempt exhausts the chain; otherwise no chain (classic
      ``run_failed``).
    - Otherwise: ``n < max`` → ``pending`` with backoff (new chain if no
      active one exists; an ``exhausted`` chain is reopened with full
      budget)."""
    belongs = run.belongs_to(chain)
    active = chain is not None and chain.is_active
    if run.status == RunStatus.PASS:
        return (
            ChainDecision(ChainAction.TRANSITION, ChainState.RESOLVED, attempt=run.attempt) if active else _NOT_IN_CHAIN
        )
    if chain is not None and chain.is_claimed and not belongs:
        return _NOT_IN_CHAIN
    if run.status in (RunStatus.REJECTED, RunStatus.CANCELED):
        if belongs and active:
            return ChainDecision(
                ChainAction.TRANSITION, ChainState.DISMISSED, next_attempt_at=None, attempt=run.attempt
            )
        return _NOT_IN_CHAIN
    if run.status not in FAILED_RUN_STATUSES:
        return ChainDecision(ChainAction.NONE, attempt=run.attempt, in_chain=belongs)
    if belongs and not active:
        return ChainDecision(ChainAction.NONE, attempt=run.attempt)  # discarded/resolved: no alert
    if chain is not None and chain.state is ChainState.PENDING and not belongs:
        return _NOT_IN_CHAIN
    if policy is None or not policy.allows(run.kind) or run.attempt >= policy.max or run.retry_blocked:
        if belongs:
            return ChainDecision(ChainAction.TRANSITION, ChainState.EXHAUSTED, None, run.run_id, attempt=run.attempt)
        return _NOT_IN_CHAIN
    next_at = policy.next_attempt_at(run.attempt + 1, run.finished or config.utcnow(), run.retry_after)
    action = ChainAction.TRANSITION if active else ChainAction.CREATE
    return ChainDecision(action, ChainState.PENDING, next_at, run.run_id, attempt=run.attempt + 1)


def on_run_finished(spec: dict, project: str, loop_name: str, record: dict) -> dict[str, Any]:
    """Chain update at the end of a run (ADR 0036, decision 4).

    The decision (:func:`_decide_outcome`) is pure; it is applied
    atomically (:meth:`ChainStore.transition` with compare-and-set on the
    read claim / :meth:`ChainStore.create`). If the chain changes
    between read and write (parallel end, new claim), it is decided once
    more — a conflict does not abort the run.

    The chain key comes from the run record (:func:`key_for_record`).

    Returns :func:`_chain_info` (``in_chain`` controls, among other things, the
    ``run_failed`` alert damping, ADR 0036 decision 6)."""
    key = key_for_record(spec, loop_name, record)
    if not key:
        return {"in_chain": False}  # no canonical trigger → no chain
    policy = policy_for(spec, loop_name)
    store = ChainStore()
    now = config.utcnow()
    run = RunEnd.from_record(record, now)

    for _ in range(2):  # one conflict retry on a parallel state change
        chain = store.get(project, loop_name, key)
        decision = _decide_outcome(chain, policy, run)
        try:
            if decision.action is ChainAction.CREATE:
                chain = store.create(
                    project,
                    loop_name,
                    key,
                    next_attempt_at=cast(datetime, decision.next_attempt_at),
                    last_run_id=cast(str, decision.last_run_id),
                    now=now,
                )
            elif decision.action is ChainAction.TRANSITION:
                chain = store.transition(
                    project,
                    loop_name,
                    key,
                    to=decision.target,
                    now=now,
                    next_attempt_at=decision.next_attempt_at,
                    last_run_id=decision.last_run_id,
                    expect_claim=chain.claimed_run_id if chain is not None else None,
                )
        except ChainStoreCorrupt:
            raise  # no conflict: broken store → on_run_finished_safe reports it
        except ValueError:  # pending chain created in parallel / InvalidTransition / ClaimConflict
            continue
        return _chain_info(chain, policy, decision)
    return {"in_chain": False}


def on_run_finished_safe(spec: dict, project: str, loop_name: str, record: dict) -> dict[str, Any]:
    """Best-effort :func:`on_run_finished` for the run-end paths (engine,
    stale-run check, reaper, rejection): store errors (e.g. full
    file system) are logged, not propagated — the chain bookkeeping
    must not skip the run's alert or make the server start
    fail."""
    try:
        return on_run_finished(spec, project, loop_name, record)
    except (OSError, ValueError) as e:
        log.warning(_t("retry_chains.fabrikant_retry_chain_run_end", project=project, loop_name=loop_name, e=e))
        return {"in_chain": False}


def record_run_end(project: str, record: dict, projects: Mapping[str, dict] | None = None) -> dict[str, Any]:
    """:func:`on_run_finished` for callers without a spec at hand (reaper,
    rejection at the approval gate). Unknown project → no chain.
    ``projects``: already loaded specs (callers with many runs load them
    once instead of per run); otherwise :func:`load_projects`.
    Best-effort (see :func:`on_run_finished_safe`)."""
    spec = (load_projects() if projects is None else projects).get(project)
    if not spec:
        return {"in_chain": False}
    return on_run_finished_safe(spec, project, str(record.get("loop") or ""), record)


# ---------------------------------------------------------------- Starting attempts


def _blocked_attempt_vars(repo: str, spec: dict, loop_name: str, item: Issue) -> _AttemptVars | None:
    """Wait result if ``item`` has unresolved blockers under the matching ``skip_blocked`` trigger."""
    from ..scheduler import _unresolved_blockers  # local: scheduler imports engine (cycle)

    if not trigger_skips_blocked(spec, loop_name, repo=repo, labels=item.labels):
        return None
    try:
        provider = get_provider(repo, spec=spec)
        blockers = _unresolved_blockers(repo, provider, item)
    except Exception as e:
        log.warning(_t("retry_chains.fabrikant_retry_could_not_be", label=f"{repo} issue #{item.number} blockers", e=e))
        return _AttemptVars(None, _t("retry_chains.blockers_unavailable"))
    if not blockers:
        return None
    return _AttemptVars(None, _t("retry_chains.issue_blocked", blockers=", ".join(blockers)), blocked=True)


def _attempt_vars(
    trigger_key: str,
    spec: dict | None = None,
    *,
    accept_closed: bool = False,
    accept_forks: bool = False,
    loop_name: str = "",
) -> _AttemptVars:
    """Fresh trigger variables for an attempt (issue/PR content may have
    changed; an attempt passes through all gates again, ADR 0036 no. 5).

    Returns :class:`_AttemptVars`: ``vars`` set means the trigger still applies.
    ``dismissed``: issue/PR gone or closed, fork skipped, or trigger labels no
    longer match. ``blocked``: unresolved blockers (wait without consuming
    budget). Otherwise a transient code-host/API wait. ``accept_closed``
    (:func:`pr_accepts_closed`): a closed PR still counts. A PR from a fork
    counts as gone unless ``accept_forks`` (:func:`pr_accepts_forks`). Cron
    triggers have no variables: ``vars={}``.

    With ``spec`` and ``loop_name`` the loop's trigger conditions are re-checked:
    labels no longer matching → dismissed; an issue with unresolved blockers
    under ``skip_blocked: true`` → blocked."""
    from ..scheduler import issue_vars, pr_vars, unknown_origin_message  # local

    m = _GH_KEY_RE.match(trigger_key)
    if not m:
        return _AttemptVars({})
    kind, repo, num = m.groups()
    item, api_error = _load_item(spec or {}, repo, kind, int(num), accept_closed=accept_closed and kind == "pr")
    if item is None:
        if api_error:
            return _AttemptVars(None, _t("retry_chains.github_not_reachable"))
        return _AttemptVars(None, _t("retry_chains.trigger_no_longer_exists"), dismissed=True)
    if spec and loop_name:
        ttype = "on_issue" if kind == "issue" else "on_pr"
        if not trigger_labels_hold(spec, loop_name, ttype, item.labels, repo=repo):
            return _AttemptVars(None, _t("retry_chains.trigger_labels_changed"), dismissed=True)
        if kind == "issue" and isinstance(item, Issue):
            blocked = _blocked_attempt_vars(repo, spec, loop_name, item)
            if blocked is not None:
                return blocked
    if isinstance(item, Issue):
        return _AttemptVars(issue_vars(item))
    if not item.same_repository and not accept_forks:
        if item.from_fork is None:
            log.info("%s", unknown_origin_message(get_provider(repo, spec=spec or {}), repo, int(num)))
        return _AttemptVars(None, _t("retry_chains.trigger_no_longer_exists"), dismissed=True)
    return _AttemptVars(pr_vars(item))


def _load_item(
    spec: dict, repo: str, kind: str, num: int, *, accept_closed: bool = False
) -> tuple[Issue | PullRequest | None, bool]:
    """Load the open issue or open PR ``num`` of ``repo`` from the project's code host.

    Returns ``(item, api_error)``:

    - ``(item, False)``: present and open (or closed with ``accept_closed``);
    - ``(None, False)``: definitively gone (HTTP 404, closed, merged);
    - ``(None, True)``: API error or no token (transient — chain stays pending)."""
    label = f"{repo} {kind} #{num}"
    try:
        provider = get_provider(repo, spec=spec)
        if not provider.has_credentials():
            return None, True
        item = (provider.get_issue if kind == "issue" else provider.get_pr)(repo, num)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, False
        log.warning(_t("retry_chains.fabrikant_retry_could_not_be", label=label, e=e))
        return None, True
    except (AttributeError, KeyError, TypeError):  # the answer is not an issue/PR
        return None, False
    except Exception as e:
        log.warning(_t("retry_chains.fabrikant_retry_could_not_be", label=label, e=e))
        return None, True
    if item.number != num or (item.state != "open" and not accept_closed):
        return None, False
    return item, False


# ---------------------------------------------------------------- Backfill / reconciliation


@dataclass(slots=True)
class BackfillSummary:
    """Result of :func:`backfill_chains` (counts per effect)."""

    pending: int = 0
    exhausted: int = 0
    skipped: int = 0


def backfill_chains(
    projects: dict[str, dict] | None = None,
    store: ChainStore | None = None,
    now: datetime | None = None,
) -> BackfillSummary:
    """One-off backfill (#290): chains for triggers that have completely failed.

    For every loop with a retry policy, the run records are grouped by canonical
    trigger keys (:func:`key_for_record`). A group in which
    **every** run is ``fail``/``error`` and for which no chain exists yet
    gets one:

    - class of the last run (by ``started``) is in ``on`` of the loop's
      policy → ``pending``, due after the backoff before attempt 1, measured from the
      end of the last run, and staggered per loop: the n-th pending chain of a
      loop is due at least ``n * BACKFILL_STAGGER`` after ``now``. A reported
      ``retry_after`` of the last run shifts the due time, capped at
      ``max_wait`` (same semantics as :meth:`RetryPolicy.next_attempt_at`);
    - every other class (``environment``/``outcome``/``unknown``/none) →
      ``exhausted`` — lands in the UI list "Filed away" for review.

    The failed legacy runs do not count against the budget: the first attempt
    of the chain is attempt 1 (``attempt`` of the last run + 1; legacy runs carry
    0 or no field), so the full budget of ``max`` further attempts. Whether
    the trigger still exists (issue closed, PR merged) is not checked by the
    backfill — the attempt asks GitHub on the first tick and ends
    the chain as ``dismissed`` if the trigger is gone.

    Idempotent: existing chains (any state), keys without a chain (e.g.
    ``manual``) and groups with a non-failed run (``pass``,
    ``rejected``, ``queued``, …) are skipped — running or discarded
    chains are not touched by the backfill. ``projects``/``store``/``now`` can be overridden
    for tests; the default loads specs/store/time from the environment."""
    if projects is None:
        projects = load_projects()
    if store is None:
        store = ChainStore()
    if now is None:
        now = config.utcnow()
    summary = BackfillSummary()
    for name, spec in projects.items():
        if spec.get("_error"):
            continue
        # Effective policy per loop (loop ``retry`` replaces the project block) —
        # resolve once, then keep (None = no retry).
        policies = {lname: pol for lname in spec.get("loops") or {} if (pol := policy_for(spec, lname)) is not None}
        if not policies:
            continue
        groups: dict[str, dict[str, list[dict]]] = {lname: {} for lname in policies}
        for r in load_records(name):
            groups_by_key = groups.get(str(r.get("loop") or ""))
            if groups_by_key is None:
                continue
            key = key_for_record(spec, str(r.get("loop") or ""), r)
            if key:
                groups_by_key.setdefault(key, []).append(r)
        for lname, groups_by_key in groups.items():
            policy = policies[lname]
            pending: list[tuple[datetime, str, str, FailureKind]] = []
            for key, group in groups_by_key.items():
                if store.get(name, lname, key) is not None:
                    summary.skipped += 1
                    continue
                if any(str(r.get("status")) not in FAILED_RUN_STATUSES for r in group):
                    summary.skipped += 1
                    continue
                last = max(group, key=lambda r: str(r.get("started") or ""))
                # Effective policy of the loop (not the global retry classes):
                # an `on` subset must not be widened in the reconciliation.
                kind = parse_kind(last.get("failure_kind"))
                if policy.allows(kind) and last.get("retry_blocked") is not True:
                    finished = _parse_iso(str(last.get("finished") or "")) or now
                    due = policy.next_attempt_at(1, finished, parse_retry_after(last.get("retry_after")))
                    pending.append((due, key, str(last.get("id") or ""), kind))
                else:
                    store.create(
                        name,
                        lname,
                        key,
                        next_attempt_at=None,
                        last_run_id=str(last.get("id") or ""),
                        now=now,
                        state=ChainState.EXHAUSTED,
                    )
                    summary.exhausted += 1
                    log.info(
                        "[fabrikant] Backfill %s/%s %s: chain exhausted (class %s)",
                        name,
                        lname,
                        key,
                        kind.value if kind else "none",
                    )
            # Space each chain from the previously assigned due time, in order of
            # the lower bound, so one far-future retry_after does not delay the rest.
            slot = now + BACKFILL_STAGGER
            for due, key, last_run_id, kind in sorted(pending, key=lambda p: p[0]):
                at = max(due, slot)
                store.create(name, lname, key, next_attempt_at=at, last_run_id=last_run_id, now=now)
                slot = at + BACKFILL_STAGGER
                summary.pending += 1
                log.info(
                    "[fabrikant] Reconciliation %s/%s %s: chain pending (class %s)",
                    name,
                    lname,
                    key,
                    kind.value,
                )
    return summary


# ---------------------------------------------------------------- UI actions


def dismiss_chain(project: str, loop: str, trigger_key: str, actor: str = "unknown") -> RetryChain | None:
    """UI *discard* (from ``pending`` or ``exhausted``): chain ``dismissed``,
    ``next_attempt_at`` deleted. A running attempt runs to the end but
    plans nothing any more (ADR 0036, decision 4) — :meth:`RunEnd.belongs_to`
    recognizes it by ``retry_of``."""
    store = ChainStore()
    chain = store.get(project, loop, trigger_key)
    if chain is None or not chain.is_active:
        return None
    try:
        updated = store.set_state(project, loop, trigger_key, ChainState.DISMISSED, config.utcnow())
    except InvalidTransition:
        return store.get(project, loop, trigger_key)  # finished in parallel
    log.info("Retry chain %s dismissed (%s)", chain.key, actor)
    return updated


def retry_now(project: str, loop: str, trigger_key: str, actor: str | None = None) -> str | None:
    """UI *retry now* (only from ``exhausted``): run with ``attempt = 0``,
    ``retry_of = last_run_id``; chain ``pending`` again with full budget
    (ADR 0036, decision 4). If no slot is free, the run waits with
    priority (ADR 0015). The run holds the claim until it ends; if it cannot
    start, the chain is back to ``exhausted`` and the run id points to
    an ``error`` record with the reason. ``actor``: user name →
    ``started_by`` (audit, ADR 0030).

    Returns the run id; None if the chain is missing or not ``exhausted``.
    :class:`RetryBlocked` if the loop is disabled or the worker
    does not start."""
    store = ChainStore()
    chain = store.get(project, loop, trigger_key)
    if chain is None or chain.state is not ChainState.EXHAUSTED:
        return None
    reason = pause.manual_block_reason(project, loop)
    if reason:
        raise RetryBlocked(reason)
    run_id = config.new_run_id(loop)
    if not store.claim(project, loop, trigger_key, run_id, config.utcnow(), force=True):
        return None
    log.info("Retry chain %s: retrying now (%s, run %s)", chain.key, actor or "api", run_id)
    spec = load_projects().get(project) or {}
    attempt = _Attempt(
        chain,
        run_id,
        0,
        manual=True,
        accept_closed=pr_accepts_closed(spec, loop),
        accept_forks=pr_accepts_forks(spec, loop),
        actor=actor,
        github_env_file=spec.get(SPEC_ENV_FILE_KEY),
        spec=spec,
    )
    try:
        _spawn_manual(attempt)
    except RuntimeError as e:
        attempt.abort(f"{_t('engine.worker_start_failed')}: {e}")
        raise RetryBlocked(f"{_t('engine.worker_start_failed')}: {e}") from e
    return run_id
