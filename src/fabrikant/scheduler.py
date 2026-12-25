"""Scheduler: cron + on_file (Debounce) + on_issue + on_pr (GitHub-Poll) + on_slack (Slack-Poll)
+ on_alert with `source: datadog` (Datadog-Poll)."""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections.abc import Iterator
from datetime import datetime

from . import (
    config,
    cron,
    datadog,
    metrics,
    pause,
    retry_chains,
    run_lease,
    sessionlog,
)
from . import schedule as schedule  # noqa: F401
from . import slack as slack  # noqa: F401
from . import trigger_health as trigger_health  # noqa: F401
from .decisions import spec_change, staleness
from .engine import _safe_run, inflight_trigger_event, restart_cron_gate, start_priority_run  # noqa: F401
from .gitops import project_github
from .hosting import (  # noqa: F401
    Issue,
    Provider,
    PullRequest,
    change_key,
    get_provider,
)
from .hosting.base import HostingRefused  # noqa: F401
from .hosting.compat import as_provider  # noqa: F401
from .i18n import t as _t
from .issue_context import _issue_commit_type, issue_vars  # noqa: F401  (re-exported)
from .observability_live import OrchestratorKillSwitch
from .retry_triggers import _pr_run_trigger  # noqa: F401
from .retry_triggers import _pr_trigger as _pr_trigger
from .retry_triggers import _pr_update_trigger as _pr_update_trigger
from .runmodel import RunStatus
from .runs import loop_run_triggers  # noqa: F401
from .runstore import STORE, RunStoreError

# Extracted slices (see their module docstrings); re-exported identically so existing
# imports and monkeypatch targets through `fabrikant.scheduler` keep resolving.
from .scheduler_cron import (  # noqa: F401
    _MINUTE,
    CRON_CATCHUP_DEFAULT,
    CRON_CATCHUP_FACTOR,
    START_GATE_MAX_S,
    CronMixin,
    CronState,
    _catchup_window,
    _cron_chain_pending,
    _is_start_cron,
    due_cron_minute,
)
from .scheduler_poll import (  # noqa: F401
    _STARTED_RUN_STATUSES,
    ACTIVE_RUN_STATUSES,
    DEFAULT_MAX_PER_POLL,
    DEFAULT_POLL_S,
    GH_PER_PAGE,
    POLL_TRIGGER_TYPES,
    PR_SEEN_MAX,
    RECONCILE_MAX_PAGES,
    RESOLVED_STATE_REASONS,
    FileWatchState,
    IssueState,
    PollMixin,
    PollState,
    PRState,
    _bounded_seen,
    _by_priority,
    _is_poll_trigger,
    _iter_open_issues_oldest_first,
    _list_pulls,
    _log_blocked,
    _log_missing_updated_at,
    _log_skipped_prs,
    _new_issues,
    _poll_provider,
    _PollJob,
    _pr_fire_kind,
    _priority_rank,
    _unprocessed_issues,
    _unresolved_blockers,
    _without_excluded,
    pr_vars,
    unknown_origin_message,
)
from .specs import load_projects
from .steps import _notify, escalation
from .steps.notify import alert_summary

_logger = logging.getLogger(__name__)

#: Ticks (~2 s each) between two reconciles of the open `human_input` requests (ADR 0078 stage 2) and the stale check
#: of the other pending decision requests (#378).
HUMAN_INPUT_RECONCILE_TICKS = 60
#: Ticks (~2 s each, so ~every 2 min) between two sweeps of orphaned artifacts of finished runs (#141.4).
ARTIFACT_SWEEP_TICKS = 60
#: A tick slower than this logs a warning with its slowest trigger (#389).
SLOW_TICK_S = 30

# Cron semantics central in `cron` (scheduler, retry validation, schedule view).
cron_matches = cron.matches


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


class Scheduler(PollMixin, CronMixin, threading.Thread):
    """Ticks every 2 s; fires cron and on_file triggers."""

    def __init__(self, kill_switch: OrchestratorKillSwitch | None = None):
        super().__init__(daemon=True, name="fabrikant-scheduler")
        self._kill_switch = kill_switch  # ADR 0091 decision 5: while tripped, the tick starts no runs
        self._poll_resume: tuple | None = None  # _PollJob.key the next poll phase starts at (budget cut)
        self._slowest: tuple[float, str] = (0.0, "")  # slowest trigger of the current tick (s, label)
        self._first_tick = True
        self._tick_n = 0
        self._cron_state = CronState()
        self._poll_state = PollState()
        # Compatibility aliases to the typed state fields (existing tests/callers read them):
        self._last_cron = self._cron_state.last_fired
        self._cron_evaluated = self._cron_state.evaluated
        self._started_cron = self._cron_state.started
        self._start_gates = self._cron_state.gates
        self._seen_files = self._poll_state.files
        self._issue_state = self._poll_state.issues
        self._pr_state = self._poll_state.prs
        self._slack_ts = self._poll_state.slack_ts
        self._datadog_ts = self._poll_state.datadog_ts
        self._slack_pending = self._poll_state.slack_pending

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
        needed while it waits at a gate); step-declared artifacts are promoted to their push branch (like at run
        end) and checkpoints of non-failed terminal runs are cleaned as well. A failed/error run's checkpoint
        stays: a retry resumes from it (ADR 0082)."""
        from . import pauseartifacts, pushtarget, runartifacts
        from .engine_checkpoint import _drop_step_artifacts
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
                branch = str(record.get(pushtarget.PUSH_BRANCH_FIELD) or "")
                started = str(record.get("started") or "")
                _drop_step_artifacts(project, run_id, _logger.info, branch=branch, started=started)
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

    def _active_loops(self, name: str, spec: dict) -> list[tuple[str, list[dict]]]:
        """The project's loops whose triggers run: paused/disabled loops get no trigger and no poll (ADR 0019).

        A blocked loop forgets where its crons were last evaluated, so the first tick after a resume fires only a
        cron due in that minute (plus `on_start`), never the minutes it was paused (#389). Likewise for Datadog
        alerts: a paused loop drops its poll state, so the resume starts no runs for what triggered meanwhile."""
        loops = []
        for lname, ldef in spec.get("loops", {}).items():
            if pause.trigger_blocked(name, lname):
                self._cron_state.forget_loop(name, lname)
                self._forget_datadog(name, lname, ldef.get("triggers") or [])
                continue
            loops.append((lname, ldef.get("triggers") or []))
        return loops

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
