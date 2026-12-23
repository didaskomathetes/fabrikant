"""Scheduler: cron + on_file (Debounce) + on_issue + on_pr (GitHub-Poll) + on_slack (Slack-Poll)
+ on_alert with `source: datadog` (Datadog-Poll)."""

from __future__ import annotations

import contextlib
import glob as globmod
import logging
import os
import re
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import (
    config,
    cron,
    datadog,
    metrics,
    pause,
    retry_chains,
    run_lease,
    schedule,
    sessionlog,
    slack,
    trigger_health,
)
from .decisions import spec_change, staleness
from .engine import _safe_run, inflight_trigger_event, restart_cron_gate, start_priority_run
from .gitops import project_github
from .hosting import (
    Issue,
    Provider,
    PullRequest,
    change_key,
    get_provider,
)
from .hosting.base import HostingRefused
from .hosting.compat import as_provider
from .i18n import t as _t
from .issue_context import _issue_commit_type, issue_vars  # noqa: F401  (re-exported)
from .observability_live import OrchestratorKillSwitch
from .runmodel import RunStatus
from .runs import loop_run_triggers
from .runstore import STORE, RunStoreError
from .specs import load_projects
from .steps import _notify, escalation
from .steps.notify import alert_summary

_logger = logging.getLogger(__name__)

#: Ticks (~2 s each) between two reconciles of the open `human_input` requests (ADR 0078 stage 2) and the stale check
#: of the other pending decision requests (#378).
HUMAN_INPUT_RECONCILE_TICKS = 60
#: Ticks (~2 s each, so ~every 2 min) between two sweeps of orphaned artifacts of finished runs (#141.4).
ARTIFACT_SWEEP_TICKS = 60

DEFAULT_POLL_S = 300  # Default poll interval for on_issue/on_pr
GH_PER_PAGE = 50  # GitHub page size for issue/PR polls
ACTIVE_RUN_STATUSES = ("running", "needs_approval")
_STARTED_RUN_STATUSES = tuple(s.value for s in RunStatus if s is not RunStatus.QUEUED)
RECONCILE_MAX_PAGES = 10  # Upper bound for pagination in reconcile mode (≤ 500 issues/poll)
PR_SEEN_MAX = 2 * RECONCILE_MAX_PAGES * GH_PER_PAGE  # Retention of the on_pr dedup history (2 poll windows)
# The project's other triggers wait at most this long for its `on_start` fires
# (e.g. if the run hangs in the queue behind busy workers).
START_GATE_MAX_S = 120
DEFAULT_MAX_PER_POLL = 2  # on_issue reconcile: max. new runs per poll and loop (ADR 0014)
#: A tick slower than this logs a warning with its slowest trigger (#389).
SLOW_TICK_S = 30
#: Cron catch-up (#389): a cron minute missed between two ticks still fires if it lies within this many times the
#: cron's shortest interval (`retry_chains.cron_min_interval`), else within ``CRON_CATCHUP_DEFAULT``.
CRON_CATCHUP_FACTOR = 2
CRON_CATCHUP_DEFAULT = timedelta(hours=1)
_MINUTE = timedelta(minutes=1)
#: Trigger types the poll phase of a tick handles (cron triggers run before them, #389).
POLL_TRIGGER_TYPES = ("on_file", "on_issue", "on_pr", "on_alert", "on_slack")


def _is_poll_trigger(trig: dict) -> bool:
    """Whether the poll phase handles this trigger: `on_alert` only with a polled (Datadog) source."""
    ttype = trig.get("type")
    if ttype not in POLL_TRIGGER_TYPES:
        return False
    return ttype != "on_alert" or datadog.is_datadog(trig)


def _iter_open_issues_oldest_first(repo: str, provider: Provider, labels: list[str]) -> Iterator[Issue]:
    """Open issues, oldest first, lazily over up to RECONCILE_MAX_PAGES pages.

    PRs that the
    issues API also returns are filtered out via ``is_pr`` (ADR 0062)."""
    for page in range(1, RECONCILE_MAX_PAGES + 1):
        issues = provider.list_issues(
            repo, state="open", labels=labels, sort="created", direction="asc", page=page, per_page=GH_PER_PAGE
        )
        yield from [it for it in issues if not it.is_pr]
        if len(issues) < GH_PER_PAGE:
            return


def _poll_provider(repo: str, spec: dict) -> Provider:
    """The provider of a trigger poll, always behind the port.

    ``get_provider`` already normalizes adapters, but a directly injected/plugin
    provider must not bypass that: wrapping here keeps a raw 401/403 from leaking
    into the trigger-health classification (ADR 0076/0077)."""
    return as_provider(get_provider(repo, spec=spec))


def _list_pulls(repo: str, provider: Provider, state: str, labels: list[str]) -> list[PullRequest]:
    """PRs of a state, paginated up to RECONCILE_MAX_PAGES pages (≤ 500 PRs).

    The server-side label filter
    has OR semantics (payload reduction only); the AND semantics (PR has ALL
    labels) is enforced client-side in `_check_pr`."""
    out: list[PullRequest] = []
    for page in range(1, RECONCILE_MAX_PAGES + 1):
        prs = provider.list_prs(repo, state=state, labels=labels, page=page, per_page=GH_PER_PAGE)
        out.extend(prs)
        if len(prs) < GH_PER_PAGE:
            break
    return out


_UPDATE_KEY_RE = re.compile(r"[^0-9TZ]")


def _pr_update_trigger(num: int, updated_at: str) -> str:
    """Trigger string for `reconcile: updated`: ``on_pr:#N@u<compact updated_at>``
    (e.g. ``@u20261113T142820Z``); without `updated_at` the PR key ``on_pr:#N``."""
    stamp = _UPDATE_KEY_RE.sub("", updated_at)
    return f"on_pr:#{num}@u{stamp}" if stamp else f"on_pr:#{num}"


def _pr_trigger(num: int, head_sha: str = "") -> str:
    """Trigger string of an on_pr run: ``on_pr:#N`` or ``on_pr:#N@<sha>`` (ADR 0023).

    Without SHA (missing in the API response) → PR key ``on_pr:#N``; the caller
    then additionally matches it against all ``on_pr:#N@…`` records."""
    return f"on_pr:#{num}@{head_sha}" if head_sha else f"on_pr:#{num}"


def _pr_run_trigger(num: int, head_sha: str, updated_at: str, *, per_head: bool, per_update: bool) -> str:
    """Trigger string of an on_pr run per reconcile mode: per change (`updated`), per head
    (`head`, ADR 0023) or per PR. `updated` without `updated_at` keys on the head."""
    if per_update and updated_at:
        return _pr_update_trigger(num, updated_at)
    return _pr_trigger(num, head_sha if per_head or per_update else "")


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


def pr_vars(pr: PullRequest) -> dict:
    """Trigger variables of an on_pr run from a pull/merge request (untrusted!)."""
    return {
        "pr_number": pr.number,
        "pr_title": pr.title,
        "pr_url": pr.url,
        "pr_author": pr.author or "",
        "pr_head_ref": pr.head_ref,
        "pr_head_sha": pr.head_sha,
        "pr_updated_at": pr.updated_at,
        "pr_body": pr.body,
    }


# Cron semantics central in `cron` (scheduler, retry validation, schedule view).
cron_matches = cron.matches


def _new_issues(st: dict, issues: list[Issue]) -> list[Issue]:
    """Event mode: issues that are new since the last poll (first poll: none)."""
    ids = {it.number for it in issues}
    if st["seen"] is None:
        st["seen"] = ids  # initialize, don't fire
        return []
    new = ids - st["seen"]
    # Union (not replace): an issue that falls out of the window of 50 and
    # later reappears (re-label, window shift) must not fire
    # again. Issue numbers are small ints — the set grows bounded.
    st["seen"] = st["seen"] | ids
    return [it for it in issues if it.number in new]


def _priority_rank(issue: Issue, priority_labels: list[str]) -> int:
    """Index of the first label from `priority_labels` that the issue carries.

    Without a hit `len(priority_labels)`: unprioritized issues come last.
    """
    return next((i for i, p in enumerate(priority_labels) if p in issue.labels), len(priority_labels))


def _by_priority(issues: list[Issue], priority_labels: list[str]) -> list[Issue]:
    """Sorted by priority label (ADR 0021), within a level oldest
    (smallest issue number) first — independent of the input order,
    since event mode reads newest first."""
    if not priority_labels:
        return issues
    return sorted(issues, key=lambda it: (_priority_rank(it, priority_labels), it.number))


# Close reasons with which a blocker counts as done; None = legacy issues without a reason.
RESOLVED_STATE_REASONS = (None, "completed")


def _unresolved_blockers(repo: str, provider: Provider, issue: Issue) -> list[str]:
    """Blockers of `issue` that are not done (native dependencies, ADR 0031):
    `["#9", "#12 (not_planned)"]`.

    Done = closed as `completed`. A blocker closed as `duplicate`/`not_planned`
    keeps blocking — the prerequisite work is still missing; a human
    (or the duplicate close with `duplicate_of`, which re-hangs the relation) must
    decide. GitHub's `issue_dependencies_summary` from the list response saves the call
    for issues without blockers; a host that sends no such summary is asked, so that one without
    dependencies raises instead of reporting "not blocked". API errors propagate (fail closed).

    Native dependencies are a GitHub feature; on GitLab the provider raises
    `HostingNotSupported` (documented gap, ADR 0062) — caught by the poll.
    """
    summary = issue.raw.get("issue_dependencies_summary")
    if not (summary or {}).get("total_blocked_by") and (summary is not None or provider.sends_dependency_summary):
        return []
    out = []
    for b in provider.issue_dependencies(repo, issue.number):
        if b.state == "open":
            out.append(f"#{b.number}")
        elif b.raw.get("state_reason") not in RESOLVED_STATE_REASONS:
            out.append(f"#{b.number} ({b.raw.get('state_reason')})")
    return out


def _without_excluded(issues: list[Issue], exclude: list[str]) -> list[Issue]:
    """Issues without any of the `exclude_labels` (e.g. `needs human`, ADR 0059)."""
    return [it for it in issues if not set(it.labels) & set(exclude)]


def _unprocessed_issues(
    repo: str,
    provider: Provider,
    labels: list[str],
    done: set[str],
    limit: int,
    priority_labels: list[str] | None = None,
    blocked: dict[int, list[str]] | None = None,
    exclude: list[str] | None = None,
) -> list[Issue]:
    """Reconcile mode: up to `limit` open issues whose trigger is not in `done`
    (trigger strings of previous runs, see `loop_run_triggers`) — highest
    priority first, within a level oldest first.

    Without `priority_labels` it paginates lazily (abort at the `limit`-th
    candidate). With priorities all pages (≤ RECONCILE_MAX_PAGES) must
    be read, otherwise an old p3 issue would hide a new p0 issue.

    `blocked` (dict, `skip_blocked`, ADR 0031): issues with unfinished blockers
    are skipped and entered there with their blockers. They occupy
    no `limit` quota and fire as soon as all blockers are done.

    `exclude` (`exclude_labels`): issues with one of these labels are skipped without
    occupying quota; they fire as soon as the label is removed.
    """
    todo: list[Issue] = []
    for it in _iter_open_issues_oldest_first(repo, provider, labels):
        if f"on_issue:#{it.number}" in done or not _without_excluded([it], exclude or []):
            continue
        if blocked is not None:
            blockers = _unresolved_blockers(repo, provider, it)
            if blockers:
                blocked[it.number] = blockers
                continue
        todo.append(it)
        if not priority_labels and len(todo) >= limit:
            break
    return _by_priority(todo, priority_labels or [])[:limit]


def _log_blocked(st: dict, repo: str, blocked: dict[int, list[str]] | None) -> None:
    """Logs blocked issues only on change (otherwise one line per poll and issue)."""
    if blocked is None:
        return
    prev = st.get("blocked") or {}
    for num, blockers in blocked.items():
        if prev.get(num) != blockers:
            _logger.info(
                _t("scheduler.fabrikant_issue_waiting_for_blocker", repo=repo, num=num, v3=", ".join(blockers))
            )
    st["blocked"] = blocked


def unknown_origin_message(provider: Provider, repo: str, num: int) -> str:
    """Why a PR is not processed although it may not be from a fork, and what to do about it."""
    return _t("scheduler.pr_origin_unknown", provider=provider.adapter_name, repo=repo, num=num)


def _log_skipped_prs(st: dict, repo: str, provider: Provider, skipped: list[PullRequest]) -> None:
    """Say once per PR why the trigger ignores it: it comes from a fork, or the provider does not say."""
    logged: set[int] = st.setdefault("forks_logged", set())
    for pr in sorted(skipped, key=lambda p: p.number):
        if pr.number in logged:
            continue
        logged.add(pr.number)
        if pr.from_fork is None:
            _logger.info(unknown_origin_message(provider, repo, pr.number))
        else:
            _logger.info(_t("scheduler.fork_pr_skipped", repo=repo, num=pr.number))


def _log_missing_updated_at(st: dict, provider: Provider, found: list[PullRequest]) -> None:
    """Say once per trigger that only new commits count as a change."""
    if not st.get("updated_at_logged") and any(not pr.updated_at for pr in found):
        st["updated_at_logged"] = True
        _logger.warning(_t("scheduler.pr_updated_at_missing", provider=provider.adapter_name))


def _bounded_seen(seen: dict, keep: set, limit: int = PR_SEEN_MAX) -> dict:
    """Trims the dedup history to `limit` entries; `keep` (currently polled PRs)
    is always kept, remaining entries count by PR number (newest first)."""
    if len(seen) <= limit:
        return seen
    room = max(limit - len(keep), 0)
    old = sorted((n for n in seen if n not in keep), reverse=True)[:room]
    return {n: seen[n] for n in sorted(keep | set(old))}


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
        if cron_matches(expr, minute):
            return minute
        minute -= _MINUTE
    return None


@dataclass(frozen=True, slots=True)
class _PollJob:
    """One polling trigger (file, issue, PR, alert, Slack) of an active loop in one tick."""

    project: str
    spec: dict
    loop: str
    index: int  # position in the loop's triggers
    trig: dict

    @property
    def key(self) -> tuple[str, str, int]:
        """Stable identity across ticks (where a budget-cut poll phase resumes)."""
        return (self.project, self.loop, self.index)

    @property
    def label(self) -> str:
        """For the slow-tick log line."""
        return f"{self.project}/{self.loop} {self.trig.get('type')}"


def _is_start_cron(trig: dict) -> bool:
    """Cron triggers with `on_start: true` (fire once after server start, before the other triggers)."""
    return trig.get("type") == "cron" and bool(trig.get("on_start"))


def _pr_fire_kind(
    prev: dict[int, tuple[str, str]] | None,
    state: str,
    updated_at: str,
    num: int,
    floor: int,
    reconcile: bool,
    per_head: bool,
    head_sha: str,
    done: set[str],
    per_update: bool = False,
) -> str | None:
    """Fire decision for a polled PR: kind of fire event or
    ``None`` (do not fire). Pure function without I/O — the only place with
    the reconcile-vs-event logic (ADR 0011) and `reconcile: head` (ADR 0023).

    `prev`: dedup history `{num: (state, change key)}` of the last poll;
    ``None`` = first poll. `floor`: watermark — PR numbers ≤ `floor` count as
    seen, even if they were displaced from `prev`. `done`: trigger strings
    of previous runs (relevant only in reconcile mode).

    - Reconcile mode: ``None`` if the trigger (with `per_head` incl.
      `head_sha`) is already in `done` — without `head_sha` every
      ``on_pr:#N@…`` record also counts as done (ADR 0023). Otherwise ``"new"`` (PR unknown
      and above `floor`) or ``"head <sha[:7]">`` (`per_head`) or
      ``"reconcile"`` (catch up a known PR).
    - `per_update` (`reconcile: updated`): like `per_head`, keyed per observed `updated_at`
      (``on_pr:#N@u<stamp>``, one run per snapshot, not per change); kind ``"update <updated_at>"``.
    - Event mode: ``None`` on the first poll, for an unchanged PR (state +
      change key equal) and for PRs displaced below `floor`. Otherwise
      ``"new"``, ``"state-change <old>→<new>"`` or ``"updated"``.
    """
    if reconcile:
        trigger = _pr_run_trigger(num, head_sha, updated_at, per_head=per_head, per_update=per_update)
        if trigger in done or (per_head and not head_sha and any(t.startswith(f"{trigger}@") for t in done)):
            return None
        if prev is None or (num not in prev and num > floor):
            return "new"
        if per_head and head_sha:
            return f"head {head_sha[:7]}"
        return f"update {updated_at}" if per_update and updated_at else "reconcile"
    if prev is None:
        return None  # first poll: initialize, don't fire
    old = prev.get(num)
    if old == (state, change_key(updated_at, head_sha)):
        return None  # unchanged
    if old is None and num <= floor:
        return None  # displaced, already seen PR (watermark)
    if old is None:
        return "new"
    if old[0] != state:
        return f"state-change {old[0]}→{state}"
    return "updated"


def _stale_reason(orphaned: bool, limit_h: float) -> str:
    """Reaper reason text for an orphaned (expired lease) or stale (> limit) run."""
    if orphaned:
        return _t("runs.orphaned_error")
    return _t("runs.stale_error", hours=f"{limit_h:.0f}")


def _book_canceled_request(r: dict) -> None:
    """Book a stale run that has a cancel request as ``canceled`` (never retried, #627)."""
    try:
        booked = STORE.book_canceled(r["project"], r["id"])
    except (RunStoreError, OSError):
        return
    run_lease.forget(r["project"], r["id"])
    _logger.info("run %s had a cancel request — booked canceled", booked["id"])


def _notify_reaped_run(
    r: dict, orphaned: bool, age_h: float, projects: dict[str, dict] | None
) -> dict[str, dict] | None:
    """Record metrics, log, retry-chain end and alert of a reaped stale run; return the loaded projects."""
    metrics.FABRIKANT_REAPED_RUNS_TOTAL.inc(reason="orphaned" if orphaned else "stale")
    if orphaned:
        _logger.warning("orphaned run %s (%.1fh) → error", r["id"], age_h)
    else:
        _logger.warning("STALE RUN %s (%.1fh) → error", r["id"], age_h)
    if projects is None:
        projects = load_projects()
    spec = projects.get(r["project"], {})
    chain_info = retry_chains.on_run_finished_safe(spec, r["project"], r.get("loop", ""), r)
    sent = _notify(spec, r, retry_state=chain_info.get("state"))
    if sent:
        _logger.info("%s", alert_summary(sent))
    return projects


class Scheduler(threading.Thread):
    """Ticks every 2 s; fires cron and on_file triggers."""

    def __init__(self, kill_switch: OrchestratorKillSwitch | None = None):
        super().__init__(daemon=True, name="fabrikant-scheduler")
        self._kill_switch = kill_switch  # ADR 0091 decision 5: while tripped, the tick starts no runs
        self._last_cron: dict[tuple, datetime] = {}  # (proj, loop) -> cron minute that last fired
        self._cron_evaluated: dict[tuple, datetime] = {}  # (proj, loop, cron) -> local minute last evaluated
        self._poll_resume: tuple | None = None  # _PollJob.key the next poll phase starts at (budget cut)
        self._slowest: tuple[float, str] = (0.0, "")  # slowest trigger of the current tick (s, label)
        self._seen_files: dict[str, dict] = {}  # "proj:loop:glob" -> {mtime, stable_since, fired}
        self._issue_state: dict[tuple, dict] = {}  # (proj, loop) -> {"ts": float, "seen": set}
        self._pr_state: dict[tuple, dict] = {}  # (proj, loop) -> {"ts": float, "seen": {num: (state, change key)}}
        self._slack_ts: dict[tuple, float] = {}  # (proj, loop) -> last poll
        self._datadog_ts: dict[tuple, float] = {}  # (proj, loop) -> last poll
        self._slack_pending: set[tuple[str, str, str]] = set()
        self._first_tick = True
        self._tick_n = 0
        self._started_cron: set[tuple] = set()  # (proj, loop) whose `on_start` fire is done
        # proj -> running `on_start` fires (event set = done, deadline = monotonic)
        self._start_gates: dict[str, list[tuple[threading.Event, float]]] = {}

    def run(self):
        self._log_paused_loops()  # once at start, so a skipped loop is not a mystery (ADR 0019)
        while True:
            try:
                self.tick()
            except Exception:
                _logger.exception("scheduler tick failed")  # redacted, and an error event of the alert tail
            time.sleep(2)

    def _log_paused_loops(self) -> None:
        """Logs each paused/disabled loop once at start — its triggers are skipped (ADR 0019).

        Best effort: a failure anywhere in the scan (spec loading, malformed state or a
        broken spec entry) is reported, not raised, so the scheduler thread survives and
        subsequent ticks keep running."""
        try:
            if config.triggers_paused():
                _logger.info(_t("scheduler.triggers_paused"))
                return
            self._scan_paused_loops()
        except Exception as e:
            _logger.warning(_t("scheduler.loop_trigger_scan_failed", e=e))

    def _scan_paused_loops(self) -> None:
        """Logs paused/disabled loops; a per-loop state error does not stop the scan."""
        for name, spec in load_projects().items():
            if spec.get("_error"):
                continue
            for lname in spec.get("loops") or {}:
                try:
                    if not pause.trigger_blocked(name, lname):
                        continue
                    det = pause.effective_state_detail(name, lname)
                    until = f" (until {det['until']})" if det.get("until") else ""
                    _logger.info(
                        _t("scheduler.loop_trigger_skipped", name=name, lname=lname, state=det["state"], until=until)
                    )
                except Exception as e:
                    _logger.warning(_t("scheduler.loop_trigger_scan_failed", e=e))

    @staticmethod
    def _requeue_approved() -> None:
        """Wake runs whose decision was recorded elsewhere (e.g. ``fabrikant approve`` in a CLI process that then
        exited, ADR 0099): approved runs waiting for a worker and runs waiting on a decided request, as at server
        start (:func:`fabrikant.chat.requeue_approved_runs`). Best effort."""
        from .chat import requeue_approved_runs

        try:
            requeue_approved_runs()
        except Exception as e:  # noqa: BLE001 — the scheduler goes on; the next sweep or a restart wakes them
            _logger.warning(_t("scheduler.wake_decided_failed", key="approved runs", e=e))

    @staticmethod
    def _sweep_orphan_artifacts() -> None:
        """Delete stored artifacts left behind by finished runs (#141.4 / ADR 0075); best effort, never stops a tick.

        A paused run's workspace bundle and agent state are orphans once the run is terminal (they are only
        needed while it waits at a gate); step-declared artifacts and checkpoints of non-failed terminal runs
        are cleaned as well. A failed/error run's checkpoint stays: a retry resumes from it (ADR 0082)."""
        from . import pauseartifacts, runartifacts
        from .runmodel import FAILED_RUN_STATUSES, TERMINAL_RUN_STATUSES

        try:
            store = runartifacts.configured_store()
            records = STORE.load_records()
        except Exception as e:  # noqa: BLE001 - the scheduler goes on; the next sweep retries
            _logger.warning(_t("scheduler.artifact_sweep_failed", e=e))
            return
        cleaned = 0
        for record in records:
            if record.get("status") not in TERMINAL_RUN_STATUSES:
                continue
            project, run_id = str(record.get("project") or ""), str(record.get("id") or "")
            pause_fields = dict.fromkeys(pauseartifacts.ARTIFACT_FIELDS, "")
            had_pause_fields = any(record.get(field) for field in pause_fields)
            try:
                recorded = str(record.get(pauseartifacts.STORE_FIELD) or "")
                pause_store = runartifacts.store_for(recorded) if recorded else store
                pauseartifacts.delete_pause_artifacts(project, run_id, pause_store)
                store.delete_prefix(project, run_id, runartifacts.STEP_KIND_PREFIX)
                if record.get("status") not in FAILED_RUN_STATUSES:
                    store.delete(project, run_id, runartifacts.ArtifactKind.CHECKPOINT)
                if had_pause_fields:
                    STORE.update_fields(project, run_id, pause_fields)
                    cleaned += 1
            except Exception as e:  # noqa: BLE001 - best effort cleanup; the next sweep retries
                _logger.warning(_t("scheduler.artifact_sweep_failed_run", run_id=run_id, e=e))
        if cleaned:
            _logger.info(_t("scheduler.artifact_sweep_removed", count=cleaned))

    @staticmethod
    def _wake_decided(key: str) -> None:
        """Wake the runs of ``key`` (``project`` or ``project/loop``) that wait on a decided request (best effort)."""
        from .chat import wake_decided_runs

        project, _, loop = key.partition("/")
        try:
            wake_decided_runs(project, loop or None)
        except Exception as e:  # noqa: BLE001 — the scheduler goes on; "Resume" or a restart wakes them
            _logger.warning(_t("scheduler.wake_decided_failed", key=key, e=e))

    def tick(self):
        """One scheduler pass: one-time runs, then the cron triggers of all projects, then the (slow) polls.

        Crons go first so that a slow code-host poll cannot make them miss their minute (#389); the polls stop at
        ``config.POLL_BUDGET_S`` and continue in the next tick. A tick slower than ``SLOW_TICK_S`` logs a warning."""
        started = time.monotonic()
        self._slowest = (0.0, "")
        self._tick_n += 1
        if self._tick_n % 60 == 0:  # ~every 2 min
            self._check_stale_runs()
        if self._tick_n % ARTIFACT_SWEEP_TICKS == 0:  # ~every 2 min
            self._sweep_orphan_artifacts()
        if self._kill_switch is not None:
            self._kill_switch.tick()
            if self._kill_switch.blocked:
                return  # the consequence: no run starts (crons, polls, one-time, retries, wakes) this tick
        if self._tick_n % 60 == 0:  # ~every 2 min; only after the kill-switch check: no resume while tripped
            self._requeue_approved()
        for key in pause.resume_expired():  # a pause or disable ran out: wake runs whose decision found it disabled
            self._wake_decided(key)
        local = datetime.now()
        # The one-time store (schedule view) must not block cron/file/issue/PR.
        try:
            self._fire_onetimes(local)
        except (OSError, ValueError, TypeError, KeyError) as e:
            _logger.warning(_t("scheduler.fabrikant_one_time_runs_not", e=e))
        projects = load_projects()
        jobs: list[_PollJob] = []
        for name, spec in projects.items():
            if spec.get("_error"):
                continue
            loops = self._active_loops(name, spec)
            with project_github(spec):  # Runs and polls with the project's tokens
                gate_open = self._tick_crons(name, spec, loops, local)
            if gate_open:
                jobs += [
                    _PollJob(name, spec, lname, i, trig)
                    for lname, triggers in loops
                    for i, trig in enumerate(triggers)
                    if _is_poll_trigger(trig)
                ]
        self._tick_polls(jobs, local, started)
        if self._tick_n % HUMAN_INPUT_RECONCILE_TICKS == HUMAN_INPUT_RECONCILE_TICKS // 2:  # ~every 2 min
            with self._timed("decision reconcile"):
                with staleness.host_lookups():  # one host lookup per item and branch for the whole poll
                    self._reconcile_human_input(projects)
                    self._reconcile_stale_requests()
                self._mirror_spec_changes(projects)
        # Start due retry attempts (ADR 0036, decision 5) — also after
        # restart; exactly one starter per chain (atomic claim).
        try:
            retry_chains.start_due_attempts(projects)
        except (OSError, ValueError) as e:  # e.g. a broken chain store: triggers keep running
            _logger.warning(_t("scheduler.fabrikant_retry_attempts_not_started", e=e))
        self._first_tick = False
        self._warn_slow_tick(time.monotonic() - started)

    @contextlib.contextmanager
    def _timed(self, label: str) -> Iterator[None]:
        """Measure a block of the tick; the slowest one goes into the slow-tick warning."""
        t0 = time.monotonic()
        try:
            yield
        finally:
            took = time.monotonic() - t0
            if took > self._slowest[0]:
                self._slowest = (took, label)

    def _warn_slow_tick(self, took: float) -> None:
        """Warn when a tick took longer than ``SLOW_TICK_S`` (#389): crons are late, polls delayed."""
        if took > SLOW_TICK_S:
            slowest_s, slowest = self._slowest
            _logger.warning(
                _t("scheduler.slow_tick", took=round(took), slowest=slowest or "-", slowest_s=round(slowest_s))
            )

    def _reconcile_human_input(self, projects: dict) -> None:
        """fabrikant's open escalations (ADR 0078 stage 2): a label a human removed withdraws the request, a closed
        item makes it stale. Never stops the tick."""
        try:
            escalation.reconcile_open_requests(projects)
        except Exception as e:  # noqa: BLE001 — the triggers keep running
            _logger.warning(_t("scheduler.human_input_reconcile_failed", e=e))

    @staticmethod
    def _reconcile_stale_requests() -> None:
        """Pending decision requests whose subject no longer applies become ``stale`` and their runs end (ADR 0078,
        #378): a moved ``git_push`` branch, a merged PR or a new head of a ``step_run`` gate, a changed spec file.
        A host error leaves a request pending. Never stops the tick."""
        from .chat import wake_waiting_run

        try:
            staleness.reconcile_pending(wake=wake_waiting_run)
        except Exception as e:  # noqa: BLE001 — the triggers keep running
            _logger.warning(_t("scheduler.stale_reconcile_failed", e=e))

    def _mirror_spec_changes(self, projects: dict) -> None:
        """Target-repository ``spec_change`` requests (ADR 0078 stage 3): a merged pull request applies the request,
        a closed one rejects it. Never stops the tick."""
        try:
            spec_change.mirror_pull_requests(projects)
        except Exception as e:  # noqa: BLE001 — the triggers keep running
            _logger.warning(_t("scheduler.spec_change_mirror_failed", e=e))

    def _check_cron(self, name: str, lname: str, spec: dict, trig: dict, local: datetime) -> None:
        """Cron trigger: at most one fire per tick and cron minute, with catch-up (#389).

        A matching minute that passed since the last evaluation (a slow tick jumped over it) still fires, once and
        late (:func:`due_cron_minute`). `on_start: true` additionally fires once per server process as soon as the
        trigger is active (first tick or first tick after resume) — for loops whose result may already be
        missing at start, e.g. an expired 1h token after a server pause (token-refresh)."""
        key = (name, lname)
        expr = str(trig.get("cron", ""))
        cur = local.replace(second=0, microsecond=0)
        due = due_cron_minute(expr, self._cron_evaluated.get((name, lname, expr)), local)
        self._cron_evaluated[(name, lname, expr)] = cur
        if due is not None and self._last_cron.get(key) == due:
            due = None  # another cron trigger of the loop already fired for this minute
        on_start = bool(trig.get("on_start")) and key not in self._started_cron
        if not (on_start or due):
            return
        self._started_cron.add(key)
        self._last_cron[key] = due or cur
        # Pending retry chain: skip the tick — the chain
        # plans the next attempt (ADR 0036, decision 2).
        if _cron_chain_pending(name, lname, spec):
            _logger.info(_t("scheduler.fabrikant_cron_tick_skipped_retry", name=name, lname=lname))
            return
        fire = schedule.CronFire(at=local, due=due or cur)
        if fire.late_s >= _MINUTE.total_seconds():
            _logger.warning(
                _t("scheduler.cron_fired_late", name=name, lname=lname, late=fire.late_s, due=f"{fire.due:%H:%M}")
            )
        schedule.record_cron_fire(name, lname, fire)
        if not on_start:
            _safe_run(name, lname, "cron")
            return
        # Restart: a cron run requeued at server start from its persisted `queued`
        # record covers this start fire — gate on its completion instead of firing
        # a second on_start run (or releasing the gate via the in-memory dedup).
        done = restart_cron_gate(name, lname)
        if done is None and self._active_cron_run(name, lname):
            done = inflight_trigger_event(name, lname, "cron") or threading.Event()
        fire_start = done is None
        if fire_start:
            done = threading.Event()
        self._start_gates.setdefault(name, []).append((done, time.monotonic() + START_GATE_MAX_S))
        if fire_start:
            _safe_run(name, lname, "cron", done=done)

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
        for done, deadline in self._start_gates.get(name, []):
            if done.is_set():
                continue
            if now >= deadline:
                _logger.warning(_t("scheduler.fabrikant_on_start_run_not", name=name, v2=START_GATE_MAX_S))
                continue
            pending.append((done, deadline))
        self._start_gates[name] = pending
        return not pending

    def _fire_onetimes(self, local: datetime) -> None:
        """One-time overrides (schedule view): due entries fire like manual runs.

        Discard on `disabled` (manual runs are forbidden there, ADR 0019); `paused`
        allows them. The server-wide trigger switch holds them too. `pop_due` has
        already removed due entries; a start error reschedules the entry with
        backoff (`schedule.requeue_failed`, limited attempts, an entry meanwhile
        newly scheduled wins)."""
        if config.triggers_paused():
            return
        for entry in schedule.pop_due(local):
            name, lname = entry["project"], entry["loop"]
            if pause.effective_state(name, lname) == pause.DISABLED:
                _logger.warning("One-time %s/%s discarded: disabled", name, lname)
                continue
            run_id = config.now_id() + "-" + lname
            try:
                start_priority_run(
                    name,
                    lname,
                    "once",
                    run_id=run_id,
                    note=f"one-time (scheduled {entry['at']})" + (f": {entry['note']}" if entry.get("note") else ""),
                    actor="scheduler",
                )
                _logger.info(_t("scheduler.fabrikant_one_time_started", name=name, lname=lname, run_id=run_id))
            except Exception as e:
                retry = schedule.requeue_failed(entry, local)
                outcome = f"new attempt {retry['at']}" if retry else "discarded"
                _logger.warning(
                    _t("scheduler.fabrikant_one_time_not_started", name=name, lname=lname, outcome=outcome, e=e)
                )

    def _active_loops(self, name: str, spec: dict) -> list[tuple[str, list[dict]]]:
        """The project's loops whose triggers run: paused/disabled loops get no trigger and no poll (ADR 0019).

        A blocked loop forgets where its crons were last evaluated, so the first tick after a resume fires only a
        cron due in that minute (plus `on_start`), never the minutes it was paused (#389). Likewise for Datadog
        alerts: a paused loop drops its poll state, so the resume starts no runs for what triggered meanwhile."""
        loops = []
        for lname, ldef in spec.get("loops", {}).items():
            if pause.trigger_blocked(name, lname):
                for key in [k for k in self._cron_evaluated if k[:2] == (name, lname)]:
                    del self._cron_evaluated[key]
                self._forget_datadog(name, lname, ldef.get("triggers") or [])
                continue
            loops.append((lname, ldef.get("triggers") or []))
        return loops

    @staticmethod
    def _forget_datadog(name: str, lname: str, triggers: list[dict]) -> None:
        """Drop the Datadog poll state of a paused or disabled loop.

        Not for the process-wide `FABRIKANT_TRIGGERS=paused`: that is downtime of this process, and another process
        may be polling with the same state directory."""
        if not any(datadog.is_datadog(trig) for trig in triggers) or pause.effective_state(name, lname) == pause.ACTIVE:
            return
        try:
            datadog.forget(datadog.state_path(name, lname))
        except OSError as e:
            _logger.warning("on_alert datadog state %s/%s not reset: %s", name, lname, type(e).__name__)

    def _tick_crons(self, name: str, spec: dict, loops: list[tuple[str, list[dict]]], local: datetime) -> bool:
        """Check the cron triggers of a project's active loops; True if its other triggers may run (start gate).

        Cron triggers with `on_start` first. As long as their start fire is running (e.g. token-refresh after
        a server pause), all other triggers of the project wait — otherwise they would still read
        the expired token (401) in the same tick. A deferred cron fires in a later tick (catch-up, #389)."""
        for lname, triggers in loops:
            for trig in triggers:
                if _is_start_cron(trig):
                    with self._timed(f"{name}/{lname} cron"):
                        self._check_cron(name, lname, spec, trig, local)
        if not self._start_gate_open(name):
            return False
        for lname, triggers in loops:
            for trig in triggers:
                if trig.get("type") == "cron" and not _is_start_cron(trig):  # Start crons: already checked above
                    with self._timed(f"{name}/{lname} cron"):
                        self._check_cron(name, lname, spec, trig, local)
        return True

    def _tick_polls(self, jobs: list[_PollJob], local: datetime, started: float) -> None:
        """Run the polling triggers after the crons, within ``config.POLL_BUDGET_S`` of the tick start (#389).

        Polls the budget cuts off run first in the next tick (rotation), so a slow repository delays the others by
        at most one tick and never starves them; their own poll intervals still apply."""
        first = next((i for i, job in enumerate(jobs) if job.key == self._poll_resume), 0)
        self._poll_resume = None
        ordered = jobs[first:] + jobs[:first]
        for i, job in enumerate(ordered):
            if time.monotonic() - started >= config.POLL_BUDGET_S:
                self._poll_resume = job.key
                _logger.warning(_t("scheduler.poll_budget_exceeded", n=len(ordered) - i, budget=config.POLL_BUDGET_S))
                return
            with project_github(job.spec), self._timed(job.label):  # Polls with the project's tokens
                self._poll(job, local)

    def _poll(self, job: _PollJob, local: datetime) -> None:
        """Dispatch one polling trigger to its check."""
        name, lname, spec, trig = job.project, job.loop, job.spec, job.trig
        ttype = trig.get("type")
        if ttype == "on_file":
            self._check_file(name, lname, spec, trig, local)
        elif ttype == "on_issue":
            self._check_issue(name, lname, spec, trig)
        elif ttype == "on_pr":
            self._check_pr(name, lname, spec, trig)
        elif ttype == "on_slack":
            self._check_slack(name, lname, trig)
        elif datadog.is_datadog(trig):
            self._check_datadog(name, lname, spec, trig)

    def _check_file(self, name: str, lname: str, spec: dict, trig: dict, local: datetime):
        pattern = str(trig.get("glob", "*"))
        base = Path(spec["root"])
        debounce = float(trig.get("debounce", 60))
        key = f"{name}:{lname}:{pattern}"
        newest: float | None = None  # None = no (readable) match
        for path in globmod.glob(str(base / pattern), recursive=True):
            with contextlib.suppress(OSError):
                mtime = Path(path).stat().st_mtime
                newest = mtime if newest is None else max(newest, mtime)
        if newest is None:
            return
        now = local.timestamp()
        state = self._seen_files.get(key)
        if state is None:
            # Initialize first (remember newest mtime + timestamp), don't fire.
            self._seen_files[key] = {"mtime": newest, "stable_since": now, "fired": False}
            return
        if newest != state["mtime"]:
            # File changed → restart the debounce window, not fired yet.
            self._seen_files[key] = {"mtime": newest, "stable_since": now, "fired": False}
            return
        # mtime unchanged: fire exactly once when it has been stable for `debounce`
        # seconds (not repeatedly on every poll).
        if not state["fired"] and (now - state["stable_since"]) > debounce:
            self._seen_files[key] = {"mtime": newest, "stable_since": now, "fired": True}
            _safe_run(name, lname, f"on_file:{pattern}")

    def _poll_failed(self, name: str, lname: str, trigger: str, repo: str, spec: dict, error: Exception) -> None:
        """Report a failed trigger poll; 401/403 additionally marks the project degraded.

        The poll interval already throttles this to once per interval. The state
        change and its alert happen only when the outage is new (`record_failure`
        returns ``False`` on every further failed poll)."""
        status = trigger_health.auth_status(error)
        if status is None:
            _logger.warning("%s poll %s failed: %s", trigger, repo, error)
            return
        new_outage = trigger_health.record_failure(name, lname, trigger, repo, status)
        _logger.warning("%s poll %s failed: HTTP %s", trigger, repo, status)
        if new_outage:
            _logger.warning("%s degraded: %s rejected %s with HTTP %s", name, trigger, repo, status)
            self._notify_outage(spec, name, lname, trigger, repo, status)

    def _credentials_missing(self, name: str, lname: str, trigger: str, repo: str, spec: dict) -> None:
        """The provider has no credentials: as silent as a rejected token (the dead
        token-refresh job of #241) — record and alert the same way (ADR 0077)."""
        self._poll_failed(name, lname, trigger, repo, spec, HostingRefused(401, "credentials missing"))

    def _notify_outage(self, spec: dict, name: str, lname: str, trigger: str, repo: str, status: int) -> None:
        """Send one alert per outage through the project's configured notify channels.

        Sends the dedicated ``trigger_degraded`` event (not a synthetic run record:
        webhook/Slack/GitHub-issue receivers can filter outages out, and no fake run
        id is fabricated). Notification errors must never stop polling."""
        if not spec.get("notify"):
            return
        record = {
            "id": "",
            "project": name,
            "loop": lname,
            "status": RunStatus.FAIL.value,
            "trigger": trigger,
            "failure_kind": "environment",
            "error": f"{trigger} poll of {repo} failed: HTTP {status} — credentials rejected",
            "repo": repo,
            "http_status": status,
            "event": "trigger_degraded",
        }
        try:
            sent = _notify(spec, record)
        except Exception as e:  # an alert must not kill the scheduler thread
            _logger.warning("trigger outage alert for %s failed: %s", name, e)
            return
        if sent:
            _logger.info("%s", alert_summary(sent))

    def _check_issue(self, name: str, lname: str, spec: dict, trig: dict):
        """Polls GitHub issues (optionally label-filtered, AND); new issue → loop start.

        Without `reconcile` event-based: the first poll only initializes the
        in-memory `seen` set; afterwards newly appeared issues fire.

        `reconcile: true` (ADR 0014): fires for every matching open issue
        for which the loop has NEVER had a run (status irrelevant, no auto-retry)
        — checked via the run records, so it survives restarts and works off the
        backlog. At most `max_per_poll` (default DEFAULT_MAX_PER_POLL)
        runs per poll, oldest issues first.

        `priority_labels` (ADR 0021, e.g. `[p0, p1, p2, p3]`): candidates
        are sorted in both modes by the first matching label of this list;
        issues without a priority label come last.

        `skip_blocked: true` (ADR 0031, only with `reconcile`): issues with unfinished
        "blocked by" dependencies do not start; they stay without a run record and
        fire on the first poll after their last blocker has been closed as `completed`.

        `exclude_labels` (ADR 0059, e.g. `[needs human]`): issues with one of these labels
        do not start. In reconcile mode they fire as soon as the label is gone; in event mode
        they count as seen.
        """
        repo = trig.get("repo") or spec.get("github")
        if not repo:
            return
        poll = float(trig.get("poll", DEFAULT_POLL_S))
        key = (name, lname)
        st = self._issue_state.setdefault(key, {"ts": 0.0, "seen": None, "blocked": {}})
        if time.time() - st["ts"] < poll:
            return
        st["ts"] = time.time()
        labels = [str(x) for x in (trig.get("labels") or [])]
        priority_labels = [str(x) for x in (trig.get("priority_labels") or [])]
        exclude = [str(x) for x in (trig.get("exclude_labels") or [])]
        try:
            provider = _poll_provider(repo, spec)
            if not provider.has_credentials():
                self._credentials_missing(name, lname, "on_issue", repo, spec)
                return
            if trig.get("reconcile"):
                max_per_poll = max(1, int(trig.get("max_per_poll", DEFAULT_MAX_PER_POLL)))
                blocked: dict[int, list[str]] | None = {} if trig.get("skip_blocked") else None
                done = loop_run_triggers(name, lname)
                todo = _unprocessed_issues(
                    repo, provider, labels, done, max_per_poll, priority_labels, blocked, exclude
                )
                _log_blocked(st, repo, blocked)
            else:
                issues = provider.list_issues(
                    repo, state="open", labels=labels, sort="created", direction="desc", per_page=GH_PER_PAGE
                )
                new = _new_issues(st, [it for it in issues if not it.is_pr])
                todo = _by_priority(_without_excluded(new, exclude), priority_labels)
            trigger_health.record_success(name, lname, "on_issue")
        except Exception as e:
            self._poll_failed(name, lname, "on_issue", repo, spec, e)
            return
        for it in todo:
            _logger.info("new issue %s#%s: %s", repo, it.number, it.title)
            # Issue content as variable (untrusted! — only marked in LLM prompts,
            # triage → deterministic mapping, no free LLM action)
            _safe_run(name, lname, f"on_issue:#{it.number}", initial_vars=issue_vars(it))

    def _check_slack(self, name: str, lname: str, trig: dict, client: slack.SlackClient | None = None):
        """Polls whitelist channels for alerts (ADR 0040); every new hit → exactly one run.

        Start via `_safe_run` with `alert_text/alert_channel/alert_ts` — the same
        path as `on_issue`. Without a token in `token_env` nothing happens. An alert
        stays `pending` (state file) until its run is claimed; while a
        start attempt is running, it is not queued again."""
        key = (name, lname)
        if time.time() - self._slack_ts.get(key, 0.0) < float(trig.get("poll", slack.DEFAULT_POLL_S)):
            return
        self._slack_ts[key] = time.time()
        if client is None:
            token = slack.token_from_env(trig)
            if not token:
                return
            client = slack.WebApiClient(token)
        path = slack.state_path(name, lname)
        try:
            alerts = slack.poll(client, trig, path, f"{time.time():.6f}", include_pending=True, defer_seen=True)
        except Exception as e:
            _logger.warning("on_slack poll %s/%s failed: %s", name, lname, type(e).__name__)
            return
        for alert in alerts:
            self._start_slack_run(name, lname, path, alert)

    def _start_slack_run(self, name: str, lname: str, path: Path, alert: slack.Alert) -> None:
        """Enqueue an alert run; `_slack_pending` prevents double-enqueueing until claim/discard."""
        pending_key = (name, lname, alert.trigger)
        if pending_key in self._slack_pending:
            return
        _logger.info("new Slack alert %s@%s", alert.channel, alert.ts)
        self._slack_pending.add(pending_key)

        def claimed() -> None:
            try:
                slack.mark_started(path, alert)
            finally:
                self._slack_pending.discard(pending_key)

        _safe_run(
            name,
            lname,
            alert.trigger,
            initial_vars=alert.variables(),
            on_claimed=claimed,
            on_rejected=lambda: self._slack_pending.discard(pending_key),
        )

    def _check_datadog(
        self, name: str, lname: str, spec: dict, trig: dict, client: datadog.MonitorClient | None = None
    ) -> None:
        """Polls the allowlisted Datadog monitors (ADR 0045); every new trigger of a group → exactly one run.

        A transition stays pending in the state file until its run is claimed, so a rejected start is repeated on
        the next poll. A missing or rejected token degrades the trigger's health like a code host's 401/403."""
        key = (name, lname)
        if time.time() - self._datadog_ts.get(key, 0.0) < float(trig.get("poll", datadog.DEFAULT_POLL_S)):
            return
        self._datadog_ts[key] = time.time()
        account = f"{datadog.site_of(trig)} ({trig.get('token_env')})"
        if client is None:
            token = datadog.token_from_env(trig)
            if not token:
                self._credentials_missing(name, lname, "on_alert", account, spec)
                return
            client = datadog.ApiClient(token, datadog.site_of(trig))
        path = datadog.state_path(name, lname)
        try:
            result = datadog.poll(client, trig, path, time.time())
            # Placeholders of rejected starts lose their trigger; a queued one only counts where the queue is the
            # dispatcher's, which never hands it back.
            statuses = None if config.execution_is_dispatcher() else _STARTED_RUN_STATUSES
            started = loop_run_triggers(name, lname, statuses) if result.transitions else set()
        except Exception as e:
            _logger.warning("on_alert datadog poll %s/%s failed: %s", name, lname, type(e).__name__)
            return
        if result.refused is not None:
            self._poll_failed(name, lname, "on_alert", account, spec, HostingRefused(result.refused))
        elif result.succeeded:
            trigger_health.record_success(name, lname, "on_alert")
        for transition in result.transitions:
            self._start_datadog_run(name, lname, path, transition, started)

    @staticmethod
    def _start_datadog_run(name: str, lname: str, path: Path, item: datadog.Transition, started: set[str]) -> None:
        """Start the run of a transition unless it is queued or running, or already has one (`started`: a crash or
        restart came before it was marked)."""
        if inflight_trigger_event(name, lname, item.trigger) is not None:
            return
        if item.trigger in started:
            datadog.mark_started(path, item)
            return
        _logger.info("new Datadog alert: monitor %s at %s", item.monitor_id, item.triggered_at)
        _safe_run(
            name,
            lname,
            item.trigger,
            initial_vars=item.variables,
            on_claimed=lambda: datadog.mark_started(path, item),
        )

    def _check_pr(self, name: str, lname: str, spec: dict, trig: dict):
        """Polls GitHub PRs (states from `states`, default: `open`); new OR
        updated PR (updated_at change) OR state change (e.g.
        open→closed with `states: [open, closed]`) → loop start.

        `updated_at` changes on new commits, title/body edits, label and
        review changes — i.e. 'create/update' in the sense of the trigger. The first
        poll only initializes (does not fire), so existing PRs are not
        all scanned immediately. Dedup: a PR fires only on change
        (state + updated_at) — polling the same PR again does not trigger a
        second run.

        `reconcile: true` turns the trigger into a reconciling controller:
        the first poll ALSO fires on existing PRs, and every poll fires only
        on PRs for which the loop has NEVER had a run (status irrelevant, from
        the run records — survives restarts) — so a PR has exactly one
        approval run (ADR 0011). Without `reconcile` the event behavior stays
        (first poll initializes, fires on new/updated/state change).

        `reconcile: head` (ADR 0023) reconciles per head SHA instead of per PR
        (trigger `on_pr:#N@<sha>`): every new push fires exactly once,
        comments/labels without a push do not; a discarded trigger (lock busy,
        no run record) is caught up on the next poll. If `head.sha` is missing,
        the PR counts as done as soon as any run exists for it.

        The fire decision per PR is computed by the pure helper `_pr_fire_kind`
        (without I/O); only polling/throttling, label filter,
        dedup state (`seen`/`floor`) and run starting via `_safe_run` remain here.

        `reconcile: updated` like `head`, but per observed PR state (`updated_at` at poll
        time, trigger `on_pr:#N@u<stamp>`): comments, reviews and labels fire too — one run
        per observed snapshot, restart-proof (e.g. a reply loop: a comment during a restart is
        not lost). Several changes between two polls collapse into the latest `updated_at`
        and fire one run, not one per change — the loop must read the current PR state.

        `exclude_labels` (ADR 0059, e.g. `[needs human]`): PRs with one of these labels do not
        fire; removing the label is itself a change and fires again afterwards.

        PRs from forks do not fire unless the trigger sets `forks: true`: their title, body and
        diff are written by outsiders and reach agents that may hold credentials.
        """
        repo = trig.get("repo") or spec.get("github")
        if not repo:
            return
        poll = float(trig.get("poll", DEFAULT_POLL_S))
        key = (name, lname)
        st = self._pr_state.setdefault(key, {"ts": 0.0, "seen": None})
        if time.time() - st["ts"] < poll:
            return
        st["ts"] = time.time()
        reconcile = bool(trig.get("reconcile"))
        per_head = trig.get("reconcile") == config.RECONCILE_PER_HEAD
        per_update = trig.get("reconcile") == config.RECONCILE_PER_UPDATE
        required_labels = [str(x) for x in (trig.get("labels") or [])]
        # Dedup (order kept): `states: [open, open]` would otherwise call the API
        # twice and add the same PRs twice to `prs` → duplicate runs.
        states = list(dict.fromkeys(str(s) for s in (trig.get("states") or ["open"])))
        found: list[PullRequest] = []
        try:
            provider = _poll_provider(repo, spec)
            if not provider.has_credentials():
                self._credentials_missing(name, lname, "on_pr", repo, spec)
                return
            for state in states:
                found.extend(_list_pulls(repo, provider, state, required_labels))
            trigger_health.record_success(name, lname, "on_pr")
        except Exception as e:
            self._poll_failed(name, lname, "on_pr", repo, spec, e)
            return
        _log_missing_updated_at(st, provider, found)
        if trig.get("forks") is not True:
            _log_skipped_prs(st, repo, provider, [pr for pr in found if not pr.same_repository])
            found = [pr for pr in found if pr.same_repository]
        # AND semantics: the PR must have ALL required labels — the GitHub API
        # filters only OR. Without this e.g. 'needs approval' would also hit
        # non-fabrikant PRs (ADR 0011).
        if required_labels:
            found = [pr for pr in found if set(required_labels) <= set(pr.labels)]
        excluded = {str(x) for x in (trig.get("exclude_labels") or [])}
        prs = [pr for pr in found if not excluded & set(pr.labels)]
        # Track state + change key per PR: a state change (e.g. open→closed)
        # is its own fire event, an update (same state, new
        # updated_at) likewise; unchanged → no fire (dedup).

        cur = {pr.number: (pr.state or "open", pr.change_key) for pr in prs}
        prev = st["seen"]
        # Merge (not replace): a PR that falls out of the paginated window and
        # returns unchanged must not fire again. Retention: limited to
        # PR_SEEN_MAX entries (current PRs + highest/newest numbers of the
        # history). Displaced numbers move into the watermark `floor`: PR numbers
        # grow monotonically, so an unknown number ≤ floor is never new but
        # a displaced, already seen PR → no re-fire (state is silently
        # relearned; a change during the absence is lost in the process).
        merged = {**(prev or {}), **cur}
        st["seen"] = _bounded_seen(merged, keep=set(cur))
        evicted = merged.keys() - st["seen"].keys()
        floor = max([st.get("floor", 0), *evicted])
        st["floor"] = floor
        done = loop_run_triggers(name, lname) if reconcile else set()
        for pr in prs:
            num, upd, head_sha = pr.number, pr.updated_at, pr.head_sha
            state = pr.state or "open"
            kind = _pr_fire_kind(prev, state, upd, num, floor, reconcile, per_head, head_sha, done, per_update)
            if kind is None:
                continue
            _logger.info("PR %s#%s (%s): %s", repo, num, kind, pr.title)
            trigger = _pr_run_trigger(num, head_sha, upd, per_head=per_head, per_update=per_update)
            _safe_run(name, lname, trigger, initial_vars=pr_vars(pr))

    def _check_stale_runs(self):
        """Dead-man's switch: runs in 'running' older than X h → error + alert; likewise a young run whose shared
        store lease row exists and has expired (its owner process is gone — e.g. a CLI resume that died with the
        CLI, #605): it is ``interrupted`` at once instead of after X h, so retry/reconcile can pick the work up.
        Age counts from the latest ``run_start`` event (the last start or resume), so time paused at a gate or
        queued never counts; without an event it falls back to the record's ``started`` (#711).
        A run with no store lease row is never assumed orphaned (file-lease-only mode / a foreign process on
        another host may still run it); it waits for the stale-age limit. A run a human asked to cancel
        (``cancel_requested_at``) is booked ``canceled``, never retried (#627)."""
        limit_h = float(os.environ.get("FABRIKANT_STALE_HOURS", "6"))
        now_ts = time.time()
        projects: dict[str, dict] | None = None  # load once, only when the run is cleaned up
        for r in STORE.load_records(status=RunStatus.RUNNING):
            try:
                last_start = sessionlog.last_run_start(r["id"]) or r["started"]
                age_h = (now_ts - datetime.fromisoformat(last_start).timestamp()) / 3600
            except Exception:  # nosec B112 # malformed timestamp: skip the record
                continue
            orphaned = (
                age_h < limit_h
                and run_lease.store_lease_expired(r["project"], r["id"], now_ts)
                and not run_lease.is_held(r["project"], r["id"], now_ts)
            )
            if age_h < limit_h and not orphaned:
                continue
            if r.get("cancel_requested_at"):
                _book_canceled_request(r)
                continue
            reason = _stale_reason(orphaned, limit_h)
            error = sessionlog.interrupted_error(reason, r["id"])
            # Via the store: precondition `running` — a run the engine has meanwhile
            # ended is not overwritten (PreconditionError → skip).
            try:
                r = STORE.reap(r["project"], r["id"], error=error)
            except (RunStoreError, OSError):
                continue
            run_lease.forget(r["project"], r["id"])
            projects = _notify_reaped_run(r, orphaned, age_h, projects)
