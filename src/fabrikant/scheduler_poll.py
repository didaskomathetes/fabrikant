"""Polling trigger families: file, issue, PR, Slack and Datadog alerts.

Holds trigger-key construction, dedup/reconcile decisions, priority and blocker
filtering, seen-history retention and the small typed per-trigger state objects.
Extracted from :mod:`fabrikant.scheduler`; names are re-exported there and
collaborators are resolved through the scheduler facade so monkeypatches keep
reaching the live implementation.
"""

from __future__ import annotations

import contextlib
import glob as globmod
import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config, datadog, pause, slack, trigger_health
from .hosting import Issue, Provider, PullRequest
from .hosting.compat import as_provider
from .i18n import t as _t
from .runmodel import RunStatus

_logger = logging.getLogger(__name__)

DEFAULT_POLL_S = 300  # Default poll interval for on_issue/on_pr
GH_PER_PAGE = 50  # GitHub page size for issue/PR polls
ACTIVE_RUN_STATUSES = ("running", "needs_approval")
_STARTED_RUN_STATUSES = tuple(s.value for s in RunStatus if s is not RunStatus.QUEUED)
RECONCILE_MAX_PAGES = 10  # Upper bound for pagination in reconcile mode (≤ 500 issues/poll)
PR_SEEN_MAX = 2 * RECONCILE_MAX_PAGES * GH_PER_PAGE  # Retention of the on_pr dedup history (2 poll windows)
DEFAULT_MAX_PER_POLL = 2  # on_issue reconcile: max. new runs per poll and loop (ADR 0014)
#: Trigger types the poll phase of a tick handles (cron triggers run before them, #389).
POLL_TRIGGER_TYPES = ("on_file", "on_issue", "on_pr", "on_alert", "on_slack")
# Close reasons with which a blocker counts as done; None = legacy issues without a reason.
RESOLVED_STATE_REASONS = (None, "completed")


def _sched() -> Any:
    """The scheduler facade module, resolved lazily (it imports this module)."""
    from . import scheduler

    return scheduler


@dataclass
class FileWatchState:
    """Debounce state of one ``on_file`` trigger (proj:loop:glob)."""

    mtime: float
    stable_since: float
    fired: bool = False

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def __setitem__(self, key: str, value: Any) -> None:
        setattr(self, key, value)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass
class IssueState:
    """Poll/dedup/blocker state of one ``on_issue`` trigger."""

    ts: float = 0.0
    seen: set[int] | None = None
    blocked: dict[int, list[str]] = field(default_factory=dict)

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def __setitem__(self, key: str, value: Any) -> None:
        setattr(self, key, value)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass
class PRState:
    """Poll/dedup state of one ``on_pr`` trigger."""

    ts: float = 0.0
    seen: dict[int, tuple[str, str]] | None = None
    floor: int = 0
    forks_logged: set[int] = field(default_factory=set)
    updated_at_logged: bool = False

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def __setitem__(self, key: str, value: Any) -> None:
        setattr(self, key, value)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass
class PollState:
    """All in-memory polling state of one Scheduler instance."""

    files: dict[str, FileWatchState] = field(default_factory=dict)
    issues: dict[tuple[str, str], IssueState] = field(default_factory=dict)
    prs: dict[tuple[str, str], PRState] = field(default_factory=dict)
    slack_ts: dict[tuple[str, str], float] = field(default_factory=dict)
    datadog_ts: dict[tuple[str, str], float] = field(default_factory=dict)
    slack_pending: set[tuple[str, str, str]] = field(default_factory=set)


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
    return as_provider(_sched().get_provider(repo, spec=spec))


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


def _new_issues(st: IssueState, issues: list[Issue]) -> list[Issue]:
    """Event mode: issues that are new since the last poll (first poll: none)."""
    ids = {it.number for it in issues}
    if st.seen is None:
        st.seen = ids  # initialize, don't fire
        return []
    new = ids - st.seen
    # Union (not replace): an issue that falls out of the window of 50 and
    # later reappears (re-label, window shift) must not fire
    # again. Issue numbers are small ints — the set grows bounded.
    st.seen = st.seen | ids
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
    sched = _sched()
    todo: list[Issue] = []
    for it in sched._iter_open_issues_oldest_first(repo, provider, labels):
        if f"on_issue:#{it.number}" in done or not sched._without_excluded([it], exclude or []):
            continue
        if blocked is not None:
            blockers = sched._unresolved_blockers(repo, provider, it)
            if blockers:
                blocked[it.number] = blockers
                continue
        todo.append(it)
        if not priority_labels and len(todo) >= limit:
            break
    return sched._by_priority(todo, priority_labels or [])[:limit]


def _log_blocked(st: IssueState, repo: str, blocked: dict[int, list[str]] | None) -> None:
    """Logs blocked issues only on change (otherwise one line per poll and issue)."""
    if blocked is None:
        return
    prev = st.blocked or {}
    for num, blockers in blocked.items():
        if prev.get(num) != blockers:
            _logger.info(
                _t("scheduler.fabrikant_issue_waiting_for_blocker", repo=repo, num=num, v3=", ".join(blockers))
            )
    st.blocked = blocked


def unknown_origin_message(provider: Provider, repo: str, num: int) -> str:
    """Why a PR is not processed although it may not be from a fork, and what to do about it."""
    return _t("scheduler.pr_origin_unknown", provider=provider.adapter_name, repo=repo, num=num)


def _log_skipped_prs(st: PRState, repo: str, provider: Provider, skipped: list[PullRequest]) -> None:
    """Say once per PR why the trigger ignores it: it comes from a fork, or the provider does not say."""
    logged: set[int] = st.forks_logged
    for pr in sorted(skipped, key=lambda p: p.number):
        if pr.number in logged:
            continue
        logged.add(pr.number)
        if pr.from_fork is None:
            _logger.info(unknown_origin_message(provider, repo, pr.number))
        else:
            _logger.info(_t("scheduler.fork_pr_skipped", repo=repo, num=pr.number))


def _log_missing_updated_at(st: PRState, provider: Provider, found: list[PullRequest]) -> None:
    """Say once per trigger that only new commits count as a change."""
    if not st.updated_at_logged and any(not pr.updated_at for pr in found):
        st.updated_at_logged = True
        _logger.warning(_t("scheduler.pr_updated_at_missing", provider=provider.adapter_name))


def _bounded_seen(seen: dict, keep: set, limit: int = PR_SEEN_MAX) -> dict:
    """Trims the dedup history to `limit` entries; `keep` (currently polled PRs)
    is always kept, remaining entries count by PR number (newest first)."""
    if len(seen) <= limit:
        return seen
    room = max(limit - len(keep), 0)
    old = sorted((n for n in seen if n not in keep), reverse=True)[:room]
    return {n: seen[n] for n in sorted(keep | set(old))}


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
      and above `floor`) or ``"head <sha[:7]>"` (`per_head`) or
      ``"reconcile"`` (catch up a known PR).
    - `per_update` (`reconcile: updated`): like `per_head`, keyed per observed `updated_at`
      (``on_pr:#N@u<stamp>``, one run per snapshot, not per change); kind ``"update <updated_at>"``.
    - Event mode: ``None`` on the first poll, for an unchanged PR (state +
      change key equal) and for PRs displaced below `floor`. Otherwise
      ``"new"``, ``"state-change <old>→<new>"`` or ``"updated"``.
    """
    if reconcile:
        sched = _sched()
        trigger = sched._pr_run_trigger(num, head_sha, updated_at, per_head=per_head, per_update=per_update)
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
    if old == (state, _sched().change_key(updated_at, head_sha)):
        return None  # unchanged
    if old is None and num <= floor:
        return None  # displaced, already seen PR (watermark)
    if old is None:
        return "new"
    if old[0] != state:
        return f"state-change {old[0]}→{state}"
    return "updated"


class PollMixin:
    """Scheduler methods for the polling trigger families."""

    _poll_state: PollState

    def _check_file(self, name: str, lname: str, spec: dict, trig: dict, local: datetime):
        sched = _sched()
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
        state = self._poll_state.files.get(key)
        if state is None:
            # Initialize first (remember newest mtime + timestamp), don't fire.
            self._poll_state.files[key] = FileWatchState(mtime=newest, stable_since=now, fired=False)
            return
        if newest != state.mtime:
            # File changed → restart the debounce window, not fired yet.
            self._poll_state.files[key] = FileWatchState(mtime=newest, stable_since=now, fired=False)
            return
        # mtime unchanged: fire exactly once when it has been stable for `debounce`
        # seconds (not repeatedly on every poll).
        if not state.fired and (now - state.stable_since) > debounce:
            self._poll_state.files[key] = FileWatchState(mtime=newest, stable_since=now, fired=True)
            sched._safe_run(name, lname, f"on_file:{pattern}")

    def _poll_failed(self, name: str, lname: str, trigger: str, repo: str, spec: dict, error: Exception) -> None:
        """Report a failed trigger poll; 401/403 additionally marks the project degraded.

        The poll interval already throttles this to once per interval. The state
        change and its alert happen only when the outage is new (or when the opt-in
        `trigger_degraded_reminder` interval is due; `record_failure` returns
        ``False`` on every other failed poll)."""
        status = trigger_health.auth_status(error)
        if status is None:
            _logger.warning("%s poll %s failed: %s", trigger, repo, error)
            return
        reminder = trigger_health.parse_reminder(spec.get(trigger_health.REMINDER_SETTING))
        alert_due = trigger_health.record_failure(name, lname, trigger, repo, status, reminder=reminder)
        _logger.warning("%s poll %s failed: HTTP %s", trigger, repo, status)
        if alert_due:
            _logger.warning("%s degraded: %s rejected %s with HTTP %s", name, trigger, repo, status)
            self._notify_outage(spec, name, lname, trigger, repo, status)

    def _credentials_missing(self, name: str, lname: str, trigger: str, repo: str, spec: dict) -> None:
        """The provider has no credentials: as silent as a rejected token (the dead
        token-refresh job of #241) — record and alert the same way (ADR 0077)."""
        sched = _sched()
        self._poll_failed(name, lname, trigger, repo, spec, sched.HostingRefused(401, "credentials missing"))

    def _notify_outage(self, spec: dict, name: str, lname: str, trigger: str, repo: str, status: int) -> None:
        """Send one alert per outage through the project's configured notify channels.

        Sends the dedicated ``trigger_degraded`` event (not a synthetic run record:
        webhook/Slack/GitHub-issue receivers can filter outages out, and no fake run
        id is fabricated). Notification errors must never stop polling."""
        sched = _sched()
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
            sent = sched._notify(spec, record)
        except Exception as e:  # an alert must not kill the scheduler thread
            _logger.warning("trigger outage alert for %s failed: %s", name, e)
            return
        if sent:
            _logger.info("%s", sched.alert_summary(sent))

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
        sched = _sched()
        repo = trig.get("repo") or spec.get("github")
        if not repo:
            return
        poll = float(trig.get("poll", DEFAULT_POLL_S))
        key = (name, lname)
        st = self._poll_state.issues.setdefault(key, IssueState())
        if time.time() - st.ts < poll:
            return
        st.ts = time.time()
        labels = [str(x) for x in (trig.get("labels") or [])]
        priority_labels = [str(x) for x in (trig.get("priority_labels") or [])]
        exclude = [str(x) for x in (trig.get("exclude_labels") or [])]
        try:
            provider = sched._poll_provider(repo, spec)
            if not provider.has_credentials():
                self._credentials_missing(name, lname, "on_issue", repo, spec)
                return
            if trig.get("reconcile"):
                max_per_poll = max(1, int(trig.get("max_per_poll", DEFAULT_MAX_PER_POLL)))
                blocked: dict[int, list[str]] | None = {} if trig.get("skip_blocked") else None
                done = sched.loop_run_triggers(name, lname)
                todo = sched._unprocessed_issues(
                    repo, provider, labels, done, max_per_poll, priority_labels, blocked, exclude
                )
                sched._log_blocked(st, repo, blocked)
            else:
                issues = provider.list_issues(
                    repo, state="open", labels=labels, sort="created", direction="desc", per_page=GH_PER_PAGE
                )
                new = sched._new_issues(st, [it for it in issues if not it.is_pr])
                todo = sched._by_priority(sched._without_excluded(new, exclude), priority_labels)
            trigger_health.record_success(name, lname, "on_issue")
        except Exception as e:
            self._poll_failed(name, lname, "on_issue", repo, spec, e)
            return
        for it in todo:
            _logger.info("new issue %s#%s: %s", repo, it.number, it.title)
            # Issue content as variable (untrusted! — only marked in LLM prompts,
            # triage → deterministic mapping, no free LLM action)
            sched._safe_run(name, lname, f"on_issue:#{it.number}", initial_vars=sched.issue_vars(it))

    def _check_slack(self, name: str, lname: str, trig: dict, client: slack.SlackClient | None = None):
        """Polls whitelist channels for alerts (ADR 0040); every new hit → exactly one run.

        Start via `_safe_run` with `alert_text/alert_channel/alert_ts` — the same
        path as `on_issue`. Without a token in `token_env` nothing happens. An alert
        stays `pending` (state file) until its run is claimed; while a
        start attempt is running, it is not queued again."""
        key = (name, lname)
        if time.time() - self._poll_state.slack_ts.get(key, 0.0) < float(trig.get("poll", slack.DEFAULT_POLL_S)):
            return
        self._poll_state.slack_ts[key] = time.time()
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
        sched = _sched()
        pending_key = (name, lname, alert.trigger)
        pending = self._poll_state.slack_pending
        if pending_key in pending:
            return
        _logger.info("new Slack alert %s@%s", alert.channel, alert.ts)
        pending.add(pending_key)

        def claimed() -> None:
            try:
                slack.mark_started(path, alert)
            finally:
                pending.discard(pending_key)

        sched._safe_run(
            name,
            lname,
            alert.trigger,
            initial_vars=alert.variables(),
            on_claimed=claimed,
            on_rejected=lambda: pending.discard(pending_key),
        )

    def _check_datadog(
        self, name: str, lname: str, spec: dict, trig: dict, client: datadog.MonitorClient | None = None
    ) -> None:
        """Polls the allowlisted Datadog monitors (ADR 0045); every new trigger of a group → exactly one run.

        A transition stays pending in the state file until its run is claimed, so a rejected start is repeated on
        the next poll. A missing or rejected token degrades the trigger's health like a code host's 401/403."""
        sched = _sched()
        key = (name, lname)
        if time.time() - self._poll_state.datadog_ts.get(key, 0.0) < float(trig.get("poll", datadog.DEFAULT_POLL_S)):
            return
        self._poll_state.datadog_ts[key] = time.time()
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
            started = sched.loop_run_triggers(name, lname, statuses) if result.transitions else set()
        except Exception as e:
            _logger.warning("on_alert datadog poll %s/%s failed: %s", name, lname, type(e).__name__)
            return
        if result.refused is not None:
            self._poll_failed(name, lname, "on_alert", account, spec, sched.HostingRefused(result.refused))
        elif result.succeeded:
            trigger_health.record_success(name, lname, "on_alert")
        for transition in result.transitions:
            self._start_datadog_run(name, lname, path, transition, started)

    @staticmethod
    def _start_datadog_run(name: str, lname: str, path: Path, item: datadog.Transition, started: set[str]) -> None:
        """Start the run of a transition unless it is queued or running, or already has one (`started`: a crash or
        restart came before it was marked)."""
        sched = _sched()
        if sched.inflight_trigger_event(name, lname, item.trigger) is not None:
            return
        if item.trigger in started:
            datadog.mark_started(path, item)
            return
        _logger.info("new Datadog alert: monitor %s at %s", item.monitor_id, item.triggered_at)
        sched._safe_run(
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
        sched = _sched()
        repo = trig.get("repo") or spec.get("github")
        if not repo:
            return
        poll = float(trig.get("poll", DEFAULT_POLL_S))
        key = (name, lname)
        st = self._poll_state.prs.setdefault(key, PRState())
        if time.time() - st.ts < poll:
            return
        st.ts = time.time()
        reconcile = bool(trig.get("reconcile"))
        per_head = trig.get("reconcile") == config.RECONCILE_PER_HEAD
        per_update = trig.get("reconcile") == config.RECONCILE_PER_UPDATE
        required_labels = [str(x) for x in (trig.get("labels") or [])]
        # Dedup (order kept): `states: [open, open]` would otherwise call the API
        # twice and add the same PRs twice to `prs` → duplicate runs.
        states = list(dict.fromkeys(str(s) for s in (trig.get("states") or ["open"])))
        found: list[PullRequest] = []
        try:
            provider = sched._poll_provider(repo, spec)
            if not provider.has_credentials():
                self._credentials_missing(name, lname, "on_pr", repo, spec)
                return
            for state in states:
                found.extend(sched._list_pulls(repo, provider, state, required_labels))
            trigger_health.record_success(name, lname, "on_pr")
        except Exception as e:
            self._poll_failed(name, lname, "on_pr", repo, spec, e)
            return
        sched._log_missing_updated_at(st, provider, found)
        if trig.get("forks") is not True:
            sched._log_skipped_prs(st, repo, provider, [pr for pr in found if not pr.same_repository])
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
        prev = st.seen
        # Merge (not replace): a PR that falls out of the paginated window and
        # returns unchanged must not fire again. Retention: limited to
        # PR_SEEN_MAX entries (current PRs + highest/newest numbers of the
        # history). Displaced numbers move into the watermark `floor`: PR numbers
        # grow monotonically, so an unknown number ≤ floor is never new but
        # a displaced, already seen PR → no re-fire (state is silently
        # relearned; a change during the absence is lost in the process).
        merged = {**(prev or {}), **cur}
        seen = sched._bounded_seen(merged, keep=set(cur))
        st.seen = seen
        evicted = merged.keys() - seen.keys()
        floor = max([st.floor, *evicted])
        st.floor = floor
        done = sched.loop_run_triggers(name, lname) if reconcile else set()
        for pr in prs:
            num, upd, head_sha = pr.number, pr.updated_at, pr.head_sha
            state = pr.state or "open"
            kind = sched._pr_fire_kind(prev, state, upd, num, floor, reconcile, per_head, head_sha, done, per_update)
            if kind is None:
                continue
            _logger.info("PR %s#%s (%s): %s", repo, num, kind, pr.title)
            trigger = sched._pr_run_trigger(num, head_sha, upd, per_head=per_head, per_update=per_update)
            sched._safe_run(name, lname, trigger, initial_vars=sched.pr_vars(pr))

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


__all__ = [
    "ACTIVE_RUN_STATUSES",
    "DEFAULT_MAX_PER_POLL",
    "DEFAULT_POLL_S",
    "GH_PER_PAGE",
    "POLL_TRIGGER_TYPES",
    "PR_SEEN_MAX",
    "RECONCILE_MAX_PAGES",
    "RESOLVED_STATE_REASONS",
    "FileWatchState",
    "IssueState",
    "PRState",
    "PollMixin",
    "PollState",
    "_PollJob",
    "_STARTED_RUN_STATUSES",
    "_bounded_seen",
    "_by_priority",
    "_is_poll_trigger",
    "_iter_open_issues_oldest_first",
    "_list_pulls",
    "_log_blocked",
    "_log_missing_updated_at",
    "_log_skipped_prs",
    "_new_issues",
    "_poll_provider",
    "_pr_fire_kind",
    "_priority_rank",
    "_unprocessed_issues",
    "_unresolved_blockers",
    "_without_excluded",
    "pr_vars",
    "unknown_origin_message",
]
