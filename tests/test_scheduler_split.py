"""Scheduler split guard: facade identity, typed state and facade-resolved collaborators."""

import ast
from datetime import datetime

import pytest

from fabrikant import config, scheduler, scheduler_cron, scheduler_poll

CRON_NAMES = (
    "CRON_CATCHUP_DEFAULT",
    "CRON_CATCHUP_FACTOR",
    "START_GATE_MAX_S",
    "CronState",
    "_catchup_window",
    "_cron_chain_pending",
    "_is_start_cron",
    "due_cron_minute",
)
POLL_NAMES = (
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
    "PollState",
    "_PollJob",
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
)


@pytest.mark.parametrize(
    ("module", "name"),
    [(scheduler_cron, n) for n in CRON_NAMES] + [(scheduler_poll, n) for n in POLL_NAMES],
)
def test_moved_names_reexported_identically(module, name):
    assert getattr(scheduler, name) is getattr(module, name)


@pytest.mark.parametrize(
    "method",
    [
        "_check_file",
        "_poll_failed",
        "_credentials_missing",
        "_notify_outage",
        "_check_issue",
        "_check_slack",
        "_start_slack_run",
        "_check_datadog",
        "_start_datadog_run",
        "_check_pr",
        "_forget_datadog",
        "_check_cron",
        "_active_cron_run",
        "_start_gate_open",
        "_fire_onetimes",
        "_tick_crons",
    ],
)
def test_methods_live_on_extracted_mixins(method):
    raw = scheduler_poll.PollMixin.__dict__.get(method) or scheduler_cron.CronMixin.__dict__.get(method)
    target = raw.__func__ if isinstance(raw, staticmethod) else raw
    assert getattr(scheduler.Scheduler, method) is target


@pytest.mark.parametrize("module_name", ["scheduler_cron", "scheduler_poll"])
def test_extracted_modules_do_not_import_scheduler(module_name):
    source = (config.PACKAGE_DIR / f"{module_name}.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module == "scheduler":
            pytest.fail("module-level scheduler import creates a cycle")
        if isinstance(node, ast.Import) and any(a.name == "fabrikant.scheduler" for a in node.names):
            pytest.fail("module-level scheduler import creates a cycle")
    text = (config.PACKAGE_DIR / "scheduler.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    scheduler_class = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Scheduler")
    inline = {n.name for n in scheduler_class.body if isinstance(n, ast.FunctionDef)}
    assert not inline & {"_check_issue", "_check_pr", "_check_file", "_check_slack", "_check_datadog"}
    assert not inline & {"_check_cron", "_fire_onetimes", "_tick_crons", "_start_gate_open"}


def test_shared_state_aliasing():
    sched = scheduler.Scheduler()
    assert sched._seen_files is sched._poll_state.files
    assert sched._issue_state is sched._poll_state.issues
    assert sched._pr_state is sched._poll_state.prs
    assert sched._slack_ts is sched._poll_state.slack_ts
    assert sched._datadog_ts is sched._poll_state.datadog_ts
    assert sched._slack_pending is sched._poll_state.slack_pending
    assert sched._last_cron is sched._cron_state.last_fired
    assert sched._cron_evaluated is sched._cron_state.evaluated
    assert sched._started_cron is sched._cron_state.started
    assert sched._start_gates is sched._cron_state.gates


def test_typed_state_mapping_compat():
    file_state = scheduler_poll.FileWatchState(mtime=1.0, stable_since=2.0)
    assert file_state["mtime"] == 1.0
    file_state["fired"] = True
    assert file_state.fired is True
    assert file_state.get("missing", 3) == 3
    issue_state = scheduler_poll.IssueState()
    issue_state["ts"] = 5.0
    assert issue_state.ts == 5.0 and issue_state.get("missing", 0) == 0
    pr_state = scheduler_poll.PRState()
    pr_state["floor"] = 7
    assert pr_state.floor == 7 and pr_state.get("seen", "d") is None and pr_state.get("missing", 0) == 0


def test_cron_state_forget_loop():
    state = scheduler_poll.PollState()
    assert state.prs == {}
    cron_state = scheduler_cron.CronState()
    now = datetime(2026, 1, 1, 10, 0)
    cron_state.evaluated[("p", "l", "* * * * *")] = now
    cron_state.evaluated[("p", "other", "* * * * *")] = now
    cron_state.forget_loop("p", "l")
    assert ("p", "l", "* * * * *") not in cron_state.evaluated
    assert ("p", "other", "* * * * *") in cron_state.evaluated


def test_poll_collaborators_resolve_through_facade(monkeypatch, tmp_path):
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, lname, t, **kw: fired.append(t))
    f = tmp_path / "a.txt"
    f.write_text("v1")
    sched = scheduler.Scheduler()
    trig = {"glob": "*.txt", "debounce": 0.0}
    spec = {"root": str(tmp_path)}
    base = datetime(2026, 1, 1, 10, 0)
    sched._check_file("p", "l", spec, trig, base)
    sched._check_file("p", "l", spec, trig, base.replace(second=1))
    assert fired == ["on_file:*.txt"]


def test_cron_collaborators_resolve_through_facade(monkeypatch):
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, lname, t, **kw: fired.append(t))
    monkeypatch.setattr(scheduler, "_cron_chain_pending", lambda *a: False)
    monkeypatch.setattr(scheduler.schedule, "record_cron_fire", lambda *a: None)
    sched = scheduler.Scheduler()
    sched._check_cron("p", "l", {}, {"cron": "* * * * *"}, datetime(2026, 1, 1, 10, 0))
    assert fired == ["cron"]
