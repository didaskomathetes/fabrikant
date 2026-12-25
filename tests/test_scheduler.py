"""Scheduler: on_file debounce + cron matching + on_pr (reconcile)."""

import datetime as dt
import os

import pytest

import fabrikant
from fabrikant import gitops, retry_chains, trigger_health


# ---------------------------------------------------------------- debounce
class _FakeScheduler(fabrikant.Scheduler):
    """Real scheduler, thread never started: tests call _check_file directly."""

    def __init__(self):
        super().__init__()
        self.fired = []


def test_debounce_full_cycle(tmp_path, monkeypatch):
    sched = _FakeScheduler()
    fired = []
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda n, lname, t, **kw: fired.append(t))

    f = tmp_path / "a.txt"
    f.write_text("v1")
    # Set mtime explicitly: filesystem granularity (often 1 s) must not make
    # "file changed" detection depend on timing.
    t0 = 1_700_000_000.0
    os.utime(f, (t0, t0))
    spec = {"root": str(tmp_path)}
    trig = {"glob": "*.txt", "debounce": 1.0}
    base = dt.datetime(2024, 1, 1, tzinfo=dt.UTC)

    # poll 1: init, no fire
    sched._check_file("p", "l", spec, trig, base)
    assert fired == []
    # poll 2 (0.5s later, < debounce): no fire
    sched._check_file("p", "l", spec, trig, base + dt.timedelta(seconds=0.5))
    assert fired == []
    # poll 3 (2s after init, > debounce, mtime stable): fire once
    sched._check_file("p", "l", spec, trig, base + dt.timedelta(seconds=2))
    assert len(fired) == 1
    # poll 4 (3s, still stable): must NOT fire again (once per mtime)
    sched._check_file("p", "l", spec, trig, base + dt.timedelta(seconds=3))
    assert len(fired) == 1
    # modify file -> new (explicitly different) mtime -> window resets, no immediate fire
    f.write_text("v2")
    os.utime(f, (t0 + 5, t0 + 5))
    sched._check_file("p", "l", spec, trig, base + dt.timedelta(seconds=4))
    assert len(fired) == 1
    # after stable window again -> fire
    sched._check_file("p", "l", spec, trig, base + dt.timedelta(seconds=6))
    assert len(fired) == 2


def test_no_match_keeps_no_state(tmp_path):
    sched = _FakeScheduler()
    sched._check_file("p", "l", {"root": str(tmp_path)}, {"glob": "*.txt"}, dt.datetime(2024, 1, 1, tzinfo=dt.UTC))
    assert sched._seen_files == {}


def test_epoch_mtime_counts_as_match(tmp_path):
    """mtime 0.0 is a valid hit, not a "nothing found" (issue #210)."""
    sched = _FakeScheduler()
    f = tmp_path / "a.txt"
    f.write_text("v1")
    os.utime(f, (0, 0))
    sched._check_file("p", "l", {"root": str(tmp_path)}, {"glob": "*.txt"}, dt.datetime(2024, 1, 1, tzinfo=dt.UTC))
    assert sched._seen_files["p:l:*.txt"]["mtime"] == 0.0


# ---------------------------------------------------------------- cron
def test_cron_every_minute():
    d = dt.datetime(2024, 5, 15, 10, 30)
    assert fabrikant.cron_matches("* * * * *", d) is True


def test_cron_specific_time():
    d = dt.datetime(2024, 5, 15, 10, 30)
    assert fabrikant.cron_matches("30 10 * * *", d) is True
    assert fabrikant.cron_matches("31 10 * * *", d) is False


def test_cron_step_values():
    d = dt.datetime(2024, 5, 15, 10, 30)
    assert fabrikant.cron_matches("*/15 * * * *", d) is True
    assert fabrikant.cron_matches("*/20 * * * *", d) is False


def test_cron_range():
    d = dt.datetime(2024, 5, 15, 10, 30)
    assert fabrikant.cron_matches("30 9-12 * * *", d) is True
    assert fabrikant.cron_matches("30 11-12 * * *", d) is False


def test_cron_day_of_week():
    # 2024-05-15 is a Wednesday (weekday()=2 -> cron dow 3)
    d = dt.datetime(2024, 5, 15)
    assert fabrikant.cron_matches("0 0 * * 3", d) is True
    assert fabrikant.cron_matches("0 0 * * 4", d) is False


def test_cron_invalid_expression():
    d = dt.datetime(2024, 5, 15, 10, 30)
    assert fabrikant.cron_matches("* * * *", d) is False  # only 4 fields
    assert fabrikant.cron_matches("not a cron", d) is False


# ---------------------------------------------------------------- on_pr
class _FakePrScheduler(fabrikant.Scheduler):
    """Real scheduler, thread never started: tests call _check_pr directly."""


_REPO = {"full_name": "o/r"}
_BASE = {"ref": "main", "repo": _REPO}  # same repository as the head: not a fork


def _head(ref="feature/x", **extra):
    return {"ref": ref, "repo": _REPO, **extra}


def _pr(number, updated_at, title="t", head="feature/x"):
    return {"number": number, "updated_at": updated_at, "title": title, "head": _head(head), "base": _BASE}


def _mk_pr_test(monkeypatch, prs):
    sched = _FakePrScheduler()
    fired = []
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append((t, kw)))
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: list(prs))
    trig = {"repo": "o/r", "poll": 0}  # poll=0 → no interval wait
    return sched, fired, trig


def test_on_pr_first_poll_initializes_no_fire(monkeypatch):
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1")])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert fired == []  # initialize, do not fire
    assert sched._pr_state[("p", "l")]["seen"] == {1: ("open", "t1")}


def test_on_pr_new_pr_fires(monkeypatch):
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1")])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    pr2 = {**_pr(2, "t2"), "head": _head(sha="abc")}
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_pr(1, "t1"), pr2])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert len(fired) == 1
    assert fired[0][0] == "on_pr:#2"  # event mode: no @sha, even if head.sha is present
    assert fired[0][1]["initial_vars"]["pr_number"] == 2
    assert fired[0][1]["initial_vars"]["pr_head_ref"] == "feature/x"


def test_on_pr_vars_include_title_and_body(monkeypatch):
    """Payload → variables: pr_number, pr_title, pr_url, pr_head_ref, pr_head_sha, pr_body in the ctx."""
    pr = {
        "number": 7,
        "updated_at": "t1",
        "title": "My PR",
        "body": "PR body text",
        "html_url": "https://github.com/o/r/pull/7",
        "user": {"login": "alice"},
        "head": _head("feature/y", sha="abc123"),
        "base": _BASE,
    }
    sched, fired, trig = _mk_pr_test(monkeypatch, [pr])
    trig["reconcile"] = True  # first poll fires
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert len(fired) == 1
    vars_ = fired[0][1]["initial_vars"]
    assert vars_ == {
        "pr_number": 7,
        "pr_title": "My PR",
        "pr_url": "https://github.com/o/r/pull/7",
        "pr_author": "alice",
        "pr_head_ref": "feature/y",
        "pr_head_sha": "abc123",
        "pr_updated_at": "t1",
        "pr_body": "PR body text",
    }


def test_on_pr_body_and_author_default_to_empty(monkeypatch):
    """PR without body or author → pr_body/pr_author = empty string (no None and no invented login)."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1")])
    trig["reconcile"] = True
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert fired[0][1]["initial_vars"]["pr_body"] == ""
    assert fired[0][1]["initial_vars"]["pr_author"] == ""


def test_on_pr_updated_pr_fires(monkeypatch):
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1")])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_pr(1, "t2")])  # updated_at changed
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert len(fired) == 1
    assert fired[0][0] == "on_pr:#1"


def test_on_pr_window_dropout_and_return_unchanged_no_fire(monkeypatch):
    """PR drops out of the bounded window and returns unchanged → no fire."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1"), _pr(2, "t2")])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_pr(2, "t2")])  # PR 1 out of window
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_pr(1, "t1"), _pr(2, "t2")])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert fired == []


def test_on_pr_unchanged_no_fire(monkeypatch):
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1")])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # unchanged
    assert fired == []


def test_on_pr_respects_poll_interval(monkeypatch):
    sched = _FakePrScheduler()
    fired = []
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_pr(1, "t1")])
    trig = {"repo": "o/r", "poll": 9999}  # large interval
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # init (sets ts)
    api_calls = []
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: (api_calls.append(1), [_pr(2, "t2")])[1])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # within interval → no API call
    assert api_calls == []
    assert fired == []


def test_on_pr_no_repo_no_fire(monkeypatch):
    sched = _FakePrScheduler()
    fired = []
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    sched._check_pr("p", "l", {}, {"type": "on_pr"})  # no repo, no github
    assert fired == []


def test_on_pr_no_token_degrades(monkeypatch, logs):
    """No GitHub token → no API call, no fire — but loud: degraded state instead of
    a silent skip (#241, ADR 0077)."""
    sched = _FakePrScheduler()
    fired = []
    api_calls = []
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))

    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "")
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: api_calls.append(1) or [])
    sched._check_pr("p", "l", {"github": "o/r"}, {"repo": "o/r", "poll": 0})
    assert api_calls == []
    assert fired == []
    assert trigger_health.is_degraded("p")
    assert "failed" in logs()


def test_on_issue_no_token_degrades(monkeypatch, logs):
    """A missing token is as loud as a rejected one (#241): the poll is skipped,
    the trigger is recorded degraded, and the skip is visible in the log."""
    sched = _FakePrScheduler()
    api_calls = []
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "")
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: api_calls.append(1) or [])
    sched._check_issue("p", "l", {"github": "o/r"}, {"repo": "o/r", "poll": 0})
    assert api_calls == []
    assert trigger_health.is_degraded("p")
    assert trigger_health.entries("p")[0].status == 401
    assert "failed" in logs()


def test_on_pr_api_error_no_fire(monkeypatch):
    """GitHub API error → exception is swallowed (no fire, no crash)."""
    sched = _FakePrScheduler()
    fired = []
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "tok")

    def _boom(m, u, t, payload=None):
        raise RuntimeError("network down")

    monkeypatch.setattr(gitops, "_gh_api", _boom)
    sched._check_pr("p", "l", {"github": "o/r"}, {"repo": "o/r", "poll": 0})
    assert fired == []


# ---------------------------------------------------------------- on_pr states
def _state_of(url: str) -> str:
    """Extract PR state from the poll URL (?state=open|closed)."""
    for part in url.split("?")[1].split("&"):
        if part.startswith("state="):
            return part.split("=", 1)[1]
    return "open"


def _mk_pr_test_states(monkeypatch, prs_by_state: dict):
    """Like _mk_pr_test, but API response per state (e.g. {"open": [...], "closed": [...]})."""
    sched = _FakePrScheduler()
    fired = []
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append((t, kw)))
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: list(prs_by_state.get(_state_of(u), [])))
    trig = {"repo": "o/r", "poll": 0}
    return sched, fired, trig


def test_on_pr_states_default_open_only(monkeypatch):
    """Without `states` only state=open is polled (default, backward compatible)."""
    sched, fired, trig = _mk_pr_test_states(monkeypatch, {"open": [_pr(1, "t1")]})
    urls = []
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: (urls.append(u), [])[1])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert len(urls) == 1
    assert "state=open" in urls[0]


def test_on_pr_states_polls_each_state(monkeypatch):
    """states: [open, closed] → one API call per state per poll."""
    sched, fired, trig = _mk_pr_test_states(monkeypatch, {})
    urls = []
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: (urls.append(u), [])[1])
    trig["states"] = ["open", "closed"]
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert len(urls) == 2
    assert any("state=open" in u for u in urls)
    assert any("state=closed" in u for u in urls)


def test_on_pr_states_deduped_no_duplicate_runs(monkeypatch):
    """states: [open, open] → dedup: one API call per distinct state, new PR
    fires exactly once (regression: duplicate states → duplicate API calls + runs)."""
    sched, fired, trig = _mk_pr_test_states(monkeypatch, {})
    calls = {"n": 0}

    def _api(m, u, t, payload=None):
        calls["n"] += 1
        return [] if calls["n"] == 1 else [_pr(1, "u1")]

    monkeypatch.setattr(gitops, "_gh_api", _api)
    trig["states"] = ["open", "open"]
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # init: empty
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # PR #1 new
    assert calls["n"] == 2  # 2 polls × 1 distinct state (dedup)
    assert len(fired) == 1
    assert fired[0][0] == "on_pr:#1"


def test_on_pr_state_change_open_to_closed_fires(monkeypatch):
    """State change open→closed fires with states: [open, closed] (AC d)."""
    pr_open = {**_pr(1, "t1"), "state": "open"}
    pr_closed = {**_pr(1, "t2"), "state": "closed"}
    sched, fired, trig = _mk_pr_test_states(monkeypatch, {"open": [pr_open]})
    trig["states"] = ["open", "closed"]
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # init: PR open
    assert fired == []
    monkeypatch.setattr(
        gitops, "_gh_api", lambda m, u, t, payload=None: [pr_closed] if _state_of(u) == "closed" else []
    )
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # PR now closed
    assert len(fired) == 1
    assert fired[0][0] == "on_pr:#1"


def test_on_pr_closed_pr_ignored_with_default_states(monkeypatch):
    """Default states=[open]: a PR that disappears (closed) does not fire."""
    sched, fired, trig = _mk_pr_test_states(monkeypatch, {"open": [_pr(1, "t1")]})
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # init
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [])  # PR closed
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert fired == []


def test_on_pr_states_unchanged_no_fire(monkeypatch):
    """states: [open, closed] → unchanged PRs (same state + updated_at) do not fire."""
    pr_open = {**_pr(1, "t1"), "state": "open"}
    pr_closed = {**_pr(2, "t9"), "state": "closed"}
    sched, fired, trig = _mk_pr_test_states(monkeypatch, {"open": [pr_open], "closed": [pr_closed]})
    trig["states"] = ["open", "closed"]
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # init
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # unchanged
    assert fired == []


# ---------------------------------------------------------------- on_pr reconcile (ADR 0011)
def test_on_pr_reconcile_first_poll_fires_on_existing(monkeypatch):
    """reconcile: true → first poll fires on existing PRs (no swallow)."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1")])
    trig["reconcile"] = True
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert len(fired) == 1
    assert fired[0][0] == "on_pr:#1"
    assert fired[0][1]["initial_vars"]["pr_number"] == 1


def test_on_pr_reconcile_skips_prs_with_any_prior_run(monkeypatch):
    """reconcile: true → PR with a previous run (any status) is skipped."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1"), _pr(2, "t2")])
    trig["reconcile"] = True
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: {"on_pr:#1"})
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert [f[0] for f in fired] == ["on_pr:#2"]


def test_on_pr_reconcile_lifecycle_no_refire_after_finish(monkeypatch):
    """reconcile: lifecycle running → pass → next poll does not restart the same PR."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1")])
    trig["reconcile"] = True
    runs: set[str] = set()
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: set(runs))
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # 1st poll: fires
    assert len(fired) == 1
    runs.add("on_pr:#1")  # run exists now (running, later pass/error)
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_pr(1, "t2")])  # PR updated
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert len(fired) == 1  # no double run


def _pr_sha(number, updated_at, sha):
    return {**_pr(number, updated_at), "head": _head(sha=sha)}


def test_on_pr_reconcile_head_fires_per_head_sha(monkeypatch):
    """reconcile: head (ADR 0023) → key incl. head SHA; new push fires again, same one does not."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr_sha(1, "t1", "aaa")])
    trig["reconcile"] = "head"
    runs: set[str] = set()
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: set(runs))
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # first poll fires
    assert [f[0] for f in fired] == ["on_pr:#1@aaa"]
    assert fired[0][1]["initial_vars"]["pr_head_sha"] == "aaa"
    runs.add("on_pr:#1@aaa")
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_pr_sha(1, "t2", "aaa")])  # comment, no push
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert len(fired) == 1
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_pr_sha(1, "t3", "bbb")])  # new push
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert [f[0] for f in fired] == ["on_pr:#1@aaa", "on_pr:#1@bbb"]


def test_on_pr_reconcile_head_retries_dropped_trigger(monkeypatch):
    """reconcile: head → a dropped trigger (lock busy, no run record) fires again on the next poll."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr_sha(1, "t1", "aaa")])
    trig["reconcile"] = "head"
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: set())  # never a record
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert [f[0] for f in fired] == ["on_pr:#1@aaa", "on_pr:#1@aaa"]


def test_on_pr_reconcile_head_without_sha_falls_back_to_pr_key(monkeypatch):
    """head.sha missing in the API response → PR key `on_pr:#N` (like reconcile: true)."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1")])
    trig["reconcile"] = "head"
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: {"on_pr:#1"})
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert fired == []


def test_on_pr_reconcile_head_without_sha_matches_sha_records(monkeypatch):
    """head.sha missing, but there is an `on_pr:#N@<sha>` record → no double run."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1")])
    trig["reconcile"] = "head"
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: {"on_pr:#1@aaa", "on_pr:#12"})
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert fired == []


def test_on_pr_reconcile_true_ignores_head_sha(monkeypatch):
    """reconcile: true stays PR-specific (ADR 0011): a new head does not fire again."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr_sha(1, "t1", "bbb")])
    trig["reconcile"] = True
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: {"on_pr:#1"})
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert fired == []


def test_on_pr_paginates(monkeypatch):
    """More than GH_PER_PAGE PRs → further pages are read (event mode)."""
    per = fabrikant.scheduler.GH_PER_PAGE
    page1 = [_pr(n, "t") for n in range(1, per + 1)]
    page2 = [_pr(per + 1, "t")]
    sched, fired, trig = _mk_pr_test(monkeypatch, [])
    urls = []

    def fake(m, u, t, payload=None):
        urls.append(u)
        return page1 if "page=1" in u else page2

    monkeypatch.setattr(gitops, "_gh_api", fake)
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert len(urls) == 2
    assert len(sched._pr_state[("p", "l")]["seen"]) == per + 1


def test_on_pr_pagination_capped(monkeypatch):
    """Pagination ends at RECONCILE_MAX_PAGES at the latest."""
    full = [_pr(n, "t") for n in range(fabrikant.scheduler.GH_PER_PAGE)]
    sched, fired, trig = _mk_pr_test(monkeypatch, [])
    urls = []
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: (urls.append(u), full)[1])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert len(urls) == fabrikant.scheduler.RECONCILE_MAX_PAGES


def test_on_pr_labels_filter_in_url(monkeypatch):
    """on_pr with labels → API URL contains the label filter (quoted for spaces)."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [])
    urls = []
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: (urls.append(u), [])[1])
    trig["labels"] = ["needs approval"]
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert any("labels=needs%20approval" in u for u in urls)


def test_on_pr_labels_and_semantics(monkeypatch):
    """labels: [a, b] → AND semantics: PR needs ALL labels (GitHub API is OR only)."""
    prs = [
        {**_pr(1, "t1"), "labels": [{"name": "fabrikant"}, {"name": "needs approval"}]},  # both → match
        {**_pr(2, "t2"), "labels": [{"name": "needs approval"}]},  # only one → no match
        {**_pr(3, "t3"), "labels": [{"name": "fabrikant"}]},  # only one → no match
        {**_pr(4, "t4"), "labels": []},  # none → no match
    ]
    sched, fired, trig = _mk_pr_test(monkeypatch, prs)
    trig["labels"] = ["fabrikant", "needs approval"]
    trig["reconcile"] = True  # first poll fires on existing PRs
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert [f[0] for f in fired] == ["on_pr:#1"]  # only the PR with ALL labels


def test_bounded_seen_below_limit_unchanged():
    seen = {1: ("open", "a"), 2: ("open", "b")}
    assert fabrikant.scheduler._bounded_seen(seen, keep={2}, limit=5) == seen


def test_bounded_seen_retention_keeps_current_and_newest_history():
    seen = {n: ("open", str(n)) for n in range(1, 11)}
    out = fabrikant.scheduler._bounded_seen(seen, keep={1, 2}, limit=5)
    assert set(out) == {1, 2, 8, 9, 10}  # current + newest history


def test_bounded_seen_keeps_all_current_even_over_limit():
    seen = dict.fromkeys(range(1, 8), ("open", "x"))
    assert set(fabrikant.scheduler._bounded_seen(seen, keep=set(seen), limit=3)) == set(seen)


_real_bounded = fabrikant.scheduler._bounded_seen


def test_on_pr_evicted_pr_returning_does_not_refire(monkeypatch):
    """Old PR evicted from `seen`, disappeared from the poll, returns unchanged → no fire."""
    monkeypatch.setattr(fabrikant.scheduler, "_bounded_seen", lambda s, keep: _real_bounded(s, keep, limit=3))
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1")])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    for n in range(2, 7):  # PR 1 disappears, history runs over the limit
        monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None, n=n: [_pr(n, f"t{n}")])
        sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert 1 not in sched._pr_state[("p", "l")]["seen"]
    fired.clear()
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_pr(1, "t1"), _pr(6, "t6")])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert fired == []
    assert sched._pr_state[("p", "l")]["seen"][1] == ("open", "t1")  # still re-learned


def test_on_pr_new_pr_above_floor_still_fires(monkeypatch):
    monkeypatch.setattr(fabrikant.scheduler, "_bounded_seen", lambda s, keep: _real_bounded(s, keep, limit=2))
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1"), _pr(2, "t2"), _pr(3, "t3")])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_pr(3, "t3"), _pr(4, "t4")])
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert [f[0] for f in fired] == ["on_pr:#4"]


# ---------------------------------------------------------------- on_pr fire decision (pure helper)
def _fk(**overrides):
    """Call _pr_fire_kind with default context (event mode, PR #1 as an
    unchanged seen PR with new updated_at "t2"); override via kwargs."""
    base = {
        "prev": {1: ("open", "t1")},
        "state": "open",
        "updated_at": "t2",
        "num": 1,
        "floor": 0,
        "reconcile": False,
        "per_head": False,
        "head_sha": "",
        "done": set(),
    }
    base.update(overrides)
    return fabrikant.scheduler._pr_fire_kind(**base)


def test_fire_kind_event_first_poll_none():
    """Event: first poll (prev=None) → initialize, do not fire."""
    assert _fk(prev=None) is None


def test_fire_kind_event_unchanged_none():
    """Event: state + updated_at unchanged → no fire (dedup)."""
    assert _fk(updated_at="t1") is None


def test_fire_kind_event_updated():
    """Event: same state, new updated_at → 'updated'."""
    assert _fk() == "updated"


def test_fire_kind_event_state_change():
    """Event: state change open→closed → 'state-change open→closed' (also with new updated_at)."""
    assert _fk(state="closed") == "state-change open→closed"


def test_fire_kind_event_new_pr():
    """Event: unknown PR number above the watermark → 'new'."""
    assert _fk(num=2) == "new"


def test_fire_kind_event_new_pr_below_floor_none():
    """Event: unknown PR below the watermark → evicted, already-seen PR."""
    assert _fk(num=2, floor=5) is None


def test_fire_kind_event_new_pr_at_floor_none():
    """Event: unknown PR exactly at the watermark (≤) → likewise no fire."""
    assert _fk(num=3, floor=3) is None


def test_fire_kind_reconcile_first_poll_fires_neu():
    """Reconcile: first poll fires TOO (prev=None) — existing PR is picked up."""
    assert _fk(reconcile=True, prev=None) == "new"


def test_fire_kind_reconcile_known_pr():
    """Reconcile: known PR without a previous run → 'reconcile' (catch up)."""
    assert _fk(reconcile=True) == "reconcile"


def test_fire_kind_reconcile_new_above_floor():
    """Reconcile: unknown PR above the watermark → 'new'."""
    assert _fk(reconcile=True, num=2) == "new"


def test_fire_kind_reconcile_unknown_at_floor():
    """Reconcile: unknown PR at the watermark → not 'new' but 'reconcile'
    (number ≤ floor counts as a seen, evicted PR — original behaviour)."""
    assert _fk(reconcile=True, num=2, floor=2) == "reconcile"


def test_fire_kind_reconcile_done_none():
    """Reconcile: trigger is in `done` (any status) → no fire."""
    assert _fk(reconcile=True, done={"on_pr:#1"}) is None


def test_fire_kind_head_fires_per_head_sha():
    """reconcile: head → known PR, head SHA without record → 'head <sha[:7]>'."""
    assert _fk(reconcile=True, per_head=True, head_sha="abc123def456") == "head abc123d"


def test_fire_kind_head_first_poll_fires_neu():
    """reconcile: head → first poll fires as 'new' (even with head SHA)."""
    assert _fk(reconcile=True, per_head=True, prev=None, head_sha="abc123def") == "new"


def test_fire_kind_head_sha_record_done_none():
    """reconcile: head → `on_pr:#N@<sha>` record exists → no fire."""
    assert _fk(reconcile=True, per_head=True, head_sha="abc123def456", done={"on_pr:#1@abc123def456"}) is None


def test_fire_kind_head_without_sha_pr_record_done_none():
    """reconcile: head without head.sha → PR key `on_pr:#N` in `done` → no fire."""
    assert _fk(reconcile=True, per_head=True, done={"on_pr:#1"}) is None


def test_fire_kind_head_without_sha_sha_record_done_none():
    """reconcile: head without head.sha → any `on_pr:#N@…` record counts as
    done (ADR 0023); unrelated PRs (`on_pr:#12`, `on_pr:#2`) do not interfere."""
    assert _fk(reconcile=True, per_head=True, done={"on_pr:#1@aaa", "on_pr:#12", "on_pr:#2"}) is None


def test_fire_kind_head_without_sha_unrelated_records_fires():
    """reconcile: head without head.sha, but only unrelated records → PR fires anyway."""
    assert _fk(reconcile=True, per_head=True, done={"on_pr:#2@bbb", "on_pr:#12"}) == "reconcile"


def test_on_pr_reconcile_updated_fires_per_update_and_survives_restart(monkeypatch):
    """reconcile: updated → every PR change (also a comment without a push) fires exactly once; a new
    scheduler (restart) fires only changes without a run record — nothing is lost during the pause."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr_sha(1, "2026-11-13T14:28:20Z", "aaa")])
    trig["reconcile"] = "updated"
    runs: set[str] = set()
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: set(runs))
    sched._check_pr("p", "l", {"github": "o/r"}, trig)  # first poll fires
    assert [f[0] for f in fired] == ["on_pr:#1@u20261113T142820Z"]
    runs.add(fired[0][0])
    sched._pr_state.clear()  # reset the poll interval
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert len(fired) == 1  # unchanged → no double run
    # comment (same head) during a restart: fresh scheduler, the record set stays
    sched2, fired2, _ = _mk_pr_test(monkeypatch, [_pr_sha(1, "2026-11-13T15:00:00Z", "aaa")])
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: set(runs))
    sched2._check_pr("p", "l", {"github": "o/r"}, trig)
    assert [f[0] for f in fired2] == ["on_pr:#1@u20261113T150000Z"]


def test_on_pr_reconcile_updated_retries_dropped_trigger(monkeypatch):
    """reconcile: updated → a dropped trigger (claim refused, no run record) fires again on the next poll."""
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr_sha(1, "2026-11-13T14:28:20Z", "aaa")])
    trig["reconcile"] = "updated"
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: set())  # never a record
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert [f[0] for f in fired] == ["on_pr:#1@u20261113T142820Z"] * 2


def test_fire_kind_reconcile_updated():
    known = {1: ("open", "2026-11-13T14:28:20Z")}
    assert _fk(reconcile=True, per_update=True, prev=known, updated_at="2026-11-13T15:00:00Z") == (
        "update 2026-11-13T15:00:00Z"
    )
    done = {"on_pr:#1@u20261113T150000Z"}
    assert _fk(reconcile=True, per_update=True, prev=known, updated_at="2026-11-13T15:00:00Z", done=done) is None
    # without updated_at the PR key applies (like reconcile: true)
    assert _fk(reconcile=True, per_update=True, prev=known, updated_at="", done={"on_pr:#1"}) is None


def test_pr_update_trigger_compacts_timestamp():
    assert fabrikant.scheduler._pr_update_trigger(7, "2026-11-13T14:28:20Z") == "on_pr:#7@u20261113T142820Z"
    assert fabrikant.scheduler._pr_update_trigger(7, "") == "on_pr:#7"


def _fork_pr(number, updated_at, repo=None):
    """PR whose head is another repository; ``repo=None`` is a deleted fork."""
    head_repo = {"full_name": repo} if repo else None
    return {**_pr(number, updated_at), "head": {"ref": "main", "repo": head_repo}}


@pytest.mark.parametrize("source", ["someone/r", None])
def test_on_pr_skips_forks_and_logs_each_once(monkeypatch, logs, source):
    sched, fired, trig = _mk_pr_test(monkeypatch, [_pr(1, "t1"), _fork_pr(2, "t2", source)])
    trig["reconcile"] = True
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert {t for t, _ in fired} == {"on_pr:#1"}
    assert logs().count("o/r#2") == 1


def test_on_pr_forks_opt_in_fires(monkeypatch):
    sched, fired, trig = _mk_pr_test(monkeypatch, [_fork_pr(2, "t2", "someone/r")])
    trig |= {"reconcile": True, "forks": True}
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert [t for t, _ in fired] == ["on_pr:#2"]


def test_on_pr_same_repository_ignores_case(monkeypatch):
    pr = {**_pr(1, "t1"), "head": {"ref": "x", "repo": {"full_name": "O/R"}}}
    sched, fired, trig = _mk_pr_test(monkeypatch, [pr])
    trig["reconcile"] = True
    sched._check_pr("p", "l", {"github": "o/r"}, trig)
    assert len(fired) == 1


@pytest.mark.parametrize(
    ("ttype", "forks", "valid"), [("on_pr", True, True), ("on_pr", "yes", False), ("on_issue", True, False)]
)
def test_forks_key_is_validated(ttype, forks, valid):
    from fabrikant.specs import _validate_trigger

    errors = _validate_trigger("l", 0, {"type": ttype, "forks": forks}, {"github": "o/r"})
    assert (not any("forks" in e for e in errors)) is valid


def _mr(iid, **extra):
    """Merge request as the GitLab REST API returns it."""
    return {
        "iid": iid,
        "title": "MR title",
        "description": "MR body",
        "state": "opened",
        "labels": ["fabrikant"],
        "web_url": f"https://gitlab.example/o/r/-/merge_requests/{iid}",
        "source_branch": "feature/x",
        "target_branch": "main",
        "sha": "abc123",
        "updated_at": "t1",
        "author": {"username": "gl-author"},
        "source_project_id": 1,
        "target_project_id": 1,
        **extra,
    }


def test_on_pr_with_gitlab_merge_requests(monkeypatch):
    """Labels, head SHA, variables and the fork filter work on GitLab payloads."""
    from fabrikant.hosting.gitlab import GitLabProvider

    mrs = [_mr(1), _mr(2, source_project_id=2), _mr(3, labels=["fabrikant", "needs human"]), _mr(4, labels=[])]
    monkeypatch.setattr(GitLabProvider, "has_credentials", lambda self: True)
    monkeypatch.setattr(GitLabProvider, "_request", lambda self, method, path, payload=None, **kw: mrs)
    monkeypatch.setattr(fabrikant.scheduler, "get_provider", lambda repo, spec=None, role="dev": GitLabProvider())
    fired = []
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append((t, kw["initial_vars"])))
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: set())
    trig = {"repo": "o/r", "poll": 0, "labels": ["fabrikant"], "exclude_labels": ["needs human"], "reconcile": "head"}

    fabrikant.Scheduler()._check_pr("p", "l", {}, trig)

    assert [t for t, _ in fired] == ["on_pr:#1@abc123"]
    assert fired[0][1] == {
        "pr_number": 1,
        "pr_title": "MR title",
        "pr_url": "https://gitlab.example/o/r/-/merge_requests/1",
        "pr_author": "gl-author",
        "pr_head_ref": "feature/x",
        "pr_head_sha": "abc123",
        "pr_updated_at": "t1",
        "pr_body": "MR body",
    }


def _gitlab(monkeypatch, responses):
    """Real GitLab provider whose HTTP calls return ``responses(path)``."""
    from fabrikant.hosting.gitlab import GitLabProvider

    monkeypatch.setattr(GitLabProvider, "has_credentials", lambda self: True)
    monkeypatch.setattr(GitLabProvider, "_request", lambda self, method, path, payload=None, **kw: responses(path))
    provider = GitLabProvider()
    monkeypatch.setattr(fabrikant.scheduler, "get_provider", lambda repo, spec=None, role="dev": provider)
    monkeypatch.setattr(retry_chains, "get_provider", lambda repo, spec=None, role="dev": provider)
    fired = []
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append((t, kw["initial_vars"])))
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: set())
    return fired


def _gl_issue(iid, labels, **extra):
    """Issue as the GitLab REST API returns it."""
    return {"iid": iid, "title": "Bug", "description": "broken", "state": "opened", "labels": labels, **extra}


def test_on_issue_with_gitlab_issues(monkeypatch):
    issues = [_gl_issue(1, ["fabrikant", "bug"]), _gl_issue(2, ["fabrikant", "needs human"]), _gl_issue(3, ["p0"])]
    fired = _gitlab(monkeypatch, lambda path: issues)
    trig = {"repo": "o/r", "poll": 0, "reconcile": True, "exclude_labels": ["needs human"], "priority_labels": ["p0"]}

    fabrikant.Scheduler()._check_issue("p", "l", {}, trig)

    assert [t for t, _ in fired] == ["on_issue:#3", "on_issue:#1"]
    assert fired[1][1] == {
        "issue_number": 1,
        "issue_title": "Bug",
        "issue_body": "broken",
        "issue_commit_type": "fix",
    }


def test_on_issue_skip_blocked_on_gitlab_starts_nothing(monkeypatch, logs):
    """GitLab has no native dependencies: better no run than a run for a blocked issue."""
    fired = _gitlab(monkeypatch, lambda path: [_gl_issue(1, [])])

    fabrikant.Scheduler()._check_issue(
        "p", "l", {}, {"repo": "o/r", "poll": 0, "reconcile": True, "skip_blocked": True}
    )

    assert fired == []
    assert "issue" in logs()


@pytest.mark.parametrize(
    ("state", "accept_closed", "expected"),
    [("opened", False, True), ("closed", False, False), ("merged", False, False), ("merged", True, True)],
)
def test_retry_reloads_gitlab_merge_request(monkeypatch, state, accept_closed, expected):
    paths = []
    _gitlab(monkeypatch, lambda path: paths.append(path) or _mr(7, state=state))

    result = retry_chains._attempt_vars("pr:o/r#7", accept_closed=accept_closed)

    assert (result.vars is not None) is expected
    assert result.dismissed is (not expected)
    if result.vars is not None:
        assert result.reason == ""
        assert result.vars["pr_author"] == "gl-author"
    else:
        assert result.reason == retry_chains._t("retry_chains.trigger_no_longer_exists")
    assert paths == ["/projects/o%2Fr/merge_requests/7"]
