"""Run slots (ADR 0028): max_parallel, dedup, parallel loops without a project lock."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

import pytest
from helpers import not_none, put_run, stored_run

from fabrikant import config, engine, runs

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


@pytest.fixture
def limit(monkeypatch):
    """max_parallel controllable per test (without spec files); own pool, independent of FABRIKANT_WORKERS."""
    box = {"n": 2}
    pool = engine._WorkerPool(8)
    monkeypatch.setattr(engine, "_run_pool", pool)
    monkeypatch.setattr(runs, "max_parallel_for", lambda _p: box["n"])
    yield box
    pool.shutdown()


def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Poll `predicate` until it holds or `timeout` elapses, so tests wait for state instead of a fixed time."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_claim_respects_limit(limit):
    a = runs.claim_run("slotp1", "a")
    b = runs.claim_run("slotp1", "b")
    assert a and b
    assert runs.claim_run("slotp1", "c") is None  # over the limit: dropped
    a.release()
    c = runs.claim_run("slotp1", "c")
    assert c is not None
    b.release()
    c.release()


def test_claim_release_idempotent(limit):
    limit["n"] = 1
    a = runs.claim_run("slotp2", "a")
    a.release()
    a.release()
    b = runs.claim_run("slotp2", "b")
    assert b is not None  # the double release did not skew the counter
    assert runs.claim_run("slotp2", "c") is None
    b.release()


def test_claim_limits_are_per_project(limit):
    limit["n"] = 1
    a = runs.claim_run("slotp3", "a")
    b = runs.claim_run("slotp3-other", "a")
    assert a and b
    a.release()
    b.release()


def test_dedup_same_loop_and_issue(limit):
    limit["n"] = 5
    a = runs.claim_run("slotp4", "develop", {"issue_number": 7})
    assert runs.claim_run("slotp4", "develop", {"issue_number": 7}) is None
    other_issue = runs.claim_run("slotp4", "develop", {"issue_number": 8})
    other_loop = runs.claim_run("slotp4", "refine", {"issue_number": 7})
    assert other_issue and other_loop
    a.release()
    again = runs.claim_run("slotp4", "develop", {"issue_number": 7})
    assert again is not None
    for c in (again, other_issue, other_loop):
        c.release()


def test_dedup_pr_and_plain_loop(limit):
    limit["n"] = 5
    a = runs.claim_run("slotp5", "review-pr", {"pr_number": 3})
    assert runs.claim_run("slotp5", "review-pr", {"pr_number": "3"}) is None  # int/str equal
    cron = runs.claim_run("slotp5", "cron-loop")
    assert runs.claim_run("slotp5", "cron-loop") is None  # without a reference: one run per loop
    a.release()
    cron.release()


def test_blocking_claim_waits_for_slot(limit):
    limit["n"] = 1
    a = runs.claim_run("slotp6", "a")
    got = []

    def waiter():
        got.append(runs.claim_run("slotp6", "b", blocking=True))

    t = threading.Thread(target=waiter)
    t.start()
    time.sleep(0.1)
    assert not got  # waiting
    a.release()
    t.join(5)
    assert got and got[0] is not None
    got[0].release()


def test_blocking_claim_waits_for_dedup_key(limit):
    a = runs.claim_run("slotp7", "a", {"issue_number": 1})
    got = []
    t = threading.Thread(target=lambda: got.append(runs.claim_run("slotp7", "a", {"issue_number": 1}, blocking=True)))
    t.start()
    time.sleep(0.1)
    assert not got  # waiting for the active run instead of being dropped
    a.release()
    t.join(5)
    assert got and got[0] is not None
    got[0].release()


def _write_spec(projects_dir, tmp_path, name, extra):
    root = tmp_path / f"r-{name}"
    root.mkdir()
    body = "loops:\n  l:\n    steps:\n      - {type: report, text: x}\n"
    (projects_dir / f"{name}.fabrikant.yaml").write_text(f"name: {name}\nroot: {root}\n{extra}{body}")


def test_max_parallel_for_default_and_spec(projects_dir, tmp_path):
    assert runs.max_parallel_for("unknown") == config.DEFAULT_MAX_PARALLEL
    _write_spec(projects_dir, tmp_path, "mp", "repo: {branch: main}\nmax_parallel: 5\n")
    assert runs.max_parallel_for("mp") == 5
    _write_spec(projects_dir, tmp_path, "mp_default", "repo: {branch: main}\n")
    assert runs.max_parallel_for("mp_default") == config.DEFAULT_MAX_PARALLEL


def test_repoless_spec_is_forced_to_one_parallel_run(projects_dir, tmp_path):
    """ADR 0028: without `repo:` no isolation → max_parallel fixed at 1, even with a higher spec value."""
    _write_spec(projects_dir, tmp_path, "norepo", "max_parallel: 5\n")
    assert runs.max_parallel_for("norepo") == 1
    first = runs.claim_run("norepo", "l", {"issue_number": 1})
    assert first is not None
    assert runs.claim_run("norepo", "l", {"issue_number": 2}) is None  # otherwise unrelated to dedup, but limit 1
    first.release()
    again = runs.claim_run("norepo", "l", {"issue_number": 2})
    assert again is not None
    again.release()


def test_max_parallel_spec_validation(tmp_path):
    from fabrikant.specs import _validate_spec

    spec = {"root": str(tmp_path), "loops": {"l": {"steps": [{"type": "report", "text": "x"}]}}}
    _validate_spec({**spec, "max_parallel": 2})
    for bad in (0, -1, "2", True, 1.5):
        with pytest.raises(ValueError, match="max_parallel"):
            _validate_spec({**spec, "max_parallel": bad})


def test_long_develop_does_not_block_other_loops(monkeypatch, limit):
    """AC: a running develop run does not block review-pr/pr-reply/refine."""
    limit["n"] = 4
    release_develop = threading.Event()
    started: dict[str, threading.Event] = {n: threading.Event() for n in ("develop", "review-pr", "pr-reply", "refine")}

    def fake_run_loop(project, loop, **k):
        started[loop].set()
        if loop == "develop":
            release_develop.wait(10)

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    engine._safe_run("parproj", "develop", "on_issue:#1", {"issue_number": 1})
    assert started["develop"].wait(5)
    engine._safe_run("parproj", "review-pr", "cron")
    engine._safe_run("parproj", "pr-reply", "cron")
    engine._safe_run("parproj", "refine", "on_issue:#2", {"issue_number": 2})
    for name in ("review-pr", "pr-reply", "refine"):
        assert started[name].wait(5), f"{name} was blocked by the develop run"
    release_develop.set()


def test_safe_run_drops_over_limit_and_releases(monkeypatch, limit):
    limit["n"] = 1
    gate = threading.Event()
    ran: list[str] = []

    def fake_run_loop(project, loop, **k):
        ran.append(loop)
        gate.wait(10)

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    engine._safe_run("dropproj", "a", "cron")
    deadline = time.monotonic() + 5
    while not ran and time.monotonic() < deadline:
        time.sleep(0.01)
    engine._safe_run("dropproj", "b", "cron")  # over the limit → dropped
    time.sleep(0.2)
    assert ran == ["a"]
    gate.set()
    # the slot becomes free (also after an exception)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        c = runs.claim_run("dropproj", "c")
        if c:
            c.release()
            return
        time.sleep(0.01)
    pytest.fail("slot not released after the run")


def test_safe_run_releases_slot_on_exception(monkeypatch, limit):
    limit["n"] = 1
    done = threading.Event()

    def boom(*a, **k):
        done.set()
        raise RuntimeError("broken")

    monkeypatch.setattr(engine, "run_loop", boom)
    engine._safe_run("boomproj", "a", "cron")
    assert done.wait(5)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        c = runs.claim_run("boomproj", "b")
        if c:
            c.release()
            return
        time.sleep(0.01)
    pytest.fail("slot not released after the failed run")


def test_safe_run_skips_if_record_exists(runs_dir, monkeypatch, limit):
    """AC: a trigger with an issue/PR reference is dropped when a run record for
    the same trigger is already on disk. The work may have sat in the pool queue
    for a long time while an earlier run for the same trigger already finished
    and wrote its record — poll-time dedup is then not enough (duplicate runs,
    issue #226, Oct 2026)."""
    limit["n"] = 4
    put_run(
        "dedupproj", {"id": "r1", "project": "dedupproj", "loop": "develop", "trigger": "on_issue:#1", "status": "pass"}
    )
    ran: list[str] = []

    def fake_run_loop(project, loop, **k):
        ran.append(loop)

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    engine._safe_run("dedupproj", "develop", "on_issue:#1", {"issue_number": 1})
    time.sleep(0.3)
    assert ran == [], "run started despite an existing record"


def test_safe_run_runs_if_no_record(runs_dir, monkeypatch, limit):
    """AC: without an existing record the trigger run is started."""
    limit["n"] = 4
    done = threading.Event()
    ran: list[str] = []

    def fake_run_loop(project, loop, **k):
        ran.append(loop)
        done.set()

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    engine._safe_run("dedupproj2", "develop", "on_issue:#1", {"issue_number": 1})
    assert done.wait(5)
    assert ran == ["develop"]


def _paused(project: str, loop: str, variables: dict, run_id: str = "r1", status: str = "needs_approval") -> None:
    put_run(project, {"id": run_id, "loop": loop, "status": status, "vars": variables})


def test_paused_run_blocks_second_claim(limit):
    _paused("pausep1", "approval", {"pr_number": 5})
    assert runs.claim_run("pausep1", "approval", {"pr_number": 5}) is None
    other = runs.claim_run("pausep1", "approval", {"pr_number": 6})  # other PR
    other_loop = runs.claim_run("pausep1", "review", {"pr_number": 5})  # other loop
    assert other and other_loop
    other.release()
    other_loop.release()


def test_paused_run_does_not_block_resume(limit):
    _paused("pausep2", "approval", {"pr_number": 5})
    held = runs.claim_run("pausep2", "approval", {"pr_number": 5}, blocking=True)
    assert held is not None
    held.release()


def test_a_release_during_the_paused_lookup_repeats_the_lookup(limit, monkeypatch):
    """The paused-run lookup runs outside the lock; a release in the meantime makes its answer stale, so the
    claim looks again instead of trusting it (deterministic: the release happens inside the first lookup)."""
    other = not_none(runs.claim_run("racep", "other"))
    lookups = []
    real = runs._ClaimRequest.paused_conflict

    def lookup(self):
        lookups.append(self.key)
        if len(lookups) == 1:
            other.release()
        return real(self)

    monkeypatch.setattr(runs._ClaimRequest, "paused_conflict", lookup)
    held = not_none(runs.claim_run("racep", "approval", {"pr_number": 5}, blocking=True))
    assert len(lookups) == 2
    held.release()


def test_a_queued_claim_arriving_during_the_lookup_makes_a_trigger_claim_yield(limit, monkeypatch):
    """A non-blocking claim checks again after the lookup outside the lock: a blocking claim of its scope that
    queued up meanwhile goes first, and the trigger claim is not granted (deterministic: it queues inside the
    lookup)."""

    def lookup(self):
        monkeypatch.setitem(runs._priority_waiters, self.scope, 1)
        return False

    monkeypatch.setattr(runs._ClaimRequest, "paused_conflict", lookup)
    assert runs.claim_run("yieldp", "approval", {"pr_number": 5}) is None


def test_paused_run_does_not_block_own_resume_claim(limit):
    """Non-blocking claim with `exclude_run_id` (CLI/chat resume): the own paused
    record does not block, a foreign one does."""
    _paused("pausep4", "approval", {"pr_number": 5}, run_id="r1")
    own = runs.claim_run("pausep4", "approval", {"pr_number": 5}, exclude_run_id="r1")
    assert own is not None
    own.release()
    _paused("pausep4", "approval", {"pr_number": 6}, run_id="r2")
    assert runs.claim_run("pausep4", "approval", {"pr_number": 6}, exclude_run_id="r1") is None


def test_finished_or_unreferenced_records_do_not_block(limit):
    _paused("pausep3", "approval", {"pr_number": 5}, status="pass")
    _paused("pausep3", "cron-loop", {}, run_id="r2")
    for loop, v in (("approval", {"pr_number": 5}), ("cron-loop", None)):
        c = runs.claim_run("pausep3", loop, v)
        assert c is not None
        c.release()


def test_safe_run_dedupes_queued_trigger(monkeypatch, limit):
    """Pool exhausted: a second poll for the same trigger does not queue again."""
    pool = engine._WorkerPool(1)
    monkeypatch.setattr(engine, "_run_pool", pool)
    gate = threading.Event()
    ran: list[str] = []
    monkeypatch.setattr(engine, "run_loop", lambda p, loop, **k: (ran.append(k["trigger"]), gate.wait(10)))
    try:
        engine._safe_run("qp", "blocker", "cron")
        deadline = time.monotonic() + 5
        while not ran and time.monotonic() < deadline:
            time.sleep(0.01)
        engine._safe_run("qp", "approval", "on_pr:#1", {"pr_number": 1})
        engine._safe_run("qp", "approval", "on_pr:#1", {"pr_number": 1})
        assert ("qp", "approval", "on_pr:#1") in engine._queued_triggers
        gate.set()
        deadline = time.monotonic() + 5
        while "on_pr:#1" not in ran and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.2)
        assert ran.count("on_pr:#1") == 1
        assert ("qp", "approval", "on_pr:#1") not in engine._queued_triggers  # free again after start
        engine._safe_run("qp", "approval", "on_pr:#1", {"pr_number": 1})  # can be queued again
        assert _wait_until(lambda: ran.count("on_pr:#1") == 2)
        assert ran.count("on_pr:#1") == 2
    finally:
        gate.set()
        pool.shutdown()


def test_safe_run_skips_when_paused_while_queued(monkeypatch, limit):
    """AC: a trigger run waiting in the pool queue no longer starts when the loop
    is meanwhile paused/disabled (ADR 0019) — the scheduler checks only when queueing."""
    pool = engine._WorkerPool(1)
    monkeypatch.setattr(engine, "_run_pool", pool)
    gate = threading.Event()
    ran: list[str] = []
    monkeypatch.setattr(engine, "run_loop", lambda p, loop, **k: (ran.append(loop), gate.wait(10)))
    try:
        engine._safe_run("pausedproj", "blocker", "cron")
        deadline = time.monotonic() + 5
        while not ran and time.monotonic() < deadline:
            time.sleep(0.01)
        # the loop is paused while the develop run waits in the pool queue
        monkeypatch.setattr(engine.pause, "effective_state", lambda _p, _l: "paused")
        engine._safe_run("pausedproj", "develop", "cron")
        gate.set()
        time.sleep(0.3)
        assert ran == ["blocker"], "trigger run started despite the pause"
    finally:
        gate.set()
        pool.shutdown()


def test_safe_run_sets_done_after_run_and_when_dropped(monkeypatch, limit):
    """`done` reports the end of a trigger run to the scheduler — also when it is dropped."""
    limit["n"] = 1
    started, gate = threading.Event(), threading.Event()

    def fake_run_loop(project, loop, **k):
        started.set()
        gate.wait(10)

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    ran = threading.Event()
    engine._safe_run("doneproj", "a", "cron", done=ran)
    assert started.wait(5)  # "a" holds the only slot …
    dropped = threading.Event()
    engine._safe_run("doneproj", "b", "cron", done=dropped)  # … so "b" is dropped
    assert dropped.wait(5)
    assert not ran.is_set()
    gate.set()
    assert ran.wait(5)


def test_safe_run_sets_done_when_already_queued(monkeypatch):
    """If the same trigger is already queued, there is nothing to wait for: `done` is set immediately."""
    monkeypatch.setitem(engine._queued_triggers, ("qproj", "l", "cron"), time.time())
    done = threading.Event()
    engine._safe_run("qproj", "l", "cron", done=done)
    assert done.is_set()


def _callbacks() -> tuple[dict[str, threading.Event], dict]:
    events = {"claimed": threading.Event(), "rejected": threading.Event()}
    return events, {"on_claimed": events["claimed"].set, "on_rejected": events["rejected"].set}


def test_safe_run_calls_on_claimed_before_run(monkeypatch, limit):
    events, cbs = _callbacks()
    order: list[str] = []

    def fake_run_loop(*a, **k):
        order.append("after-claimed" if events["claimed"].is_set() else "before-claimed")

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    engine._safe_run("cbproj", "a", "on_slack:C1:1.0", {}, **cbs)
    assert events["claimed"].wait(5)
    deadline = time.monotonic() + 5
    while not order and time.monotonic() < deadline:
        time.sleep(0.01)
    assert order == ["after-claimed"] and not events["rejected"].is_set()


def test_safe_run_calls_on_rejected_over_limit(monkeypatch, limit):
    limit["n"] = 0
    events, cbs = _callbacks()
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: pytest.fail("no run over the limit"))
    engine._safe_run("cbproj2", "a", "on_slack:C1:1.0", {}, **cbs)
    assert events["rejected"].wait(5) and not events["claimed"].is_set()


def test_safe_run_calls_on_rejected_when_paused(monkeypatch, limit):
    from fabrikant import pause

    events, cbs = _callbacks()
    monkeypatch.setattr(pause, "effective_state", lambda *_a: "paused")
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: pytest.fail("no run when paused"))
    engine._safe_run("cbproj3", "a", "on_slack:C1:1.0", {}, **cbs)
    assert events["rejected"].wait(5) and not events["claimed"].is_set()


def test_safe_run_skips_slack_trigger_with_record(runs_dir, monkeypatch, limit):
    """An on_slack trigger identifies a single message: an existing record → dropped."""
    trigger = "on_slack:C1:200.0"
    put_run("slackproj", {"id": "r1", "project": "slackproj", "loop": "triage", "trigger": trigger, "status": "pass"})
    events, cbs = _callbacks()
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: pytest.fail("duplicate run"))
    engine._safe_run("slackproj", "triage", trigger, {}, **cbs)
    assert events["rejected"].wait(5)


@pytest.mark.parametrize("trigger", ["on_pr:#7@abc123", "on_pr:#7@u20261113T142820Z"])
def test_safe_run_skips_pr_reconcile_trigger_with_record(runs_dir, monkeypatch, limit, trigger):
    """on_pr reconcile key (head/updated) with an existing record: a waiting copy → dropped."""
    put_run("prproj", {"id": "r1", "project": "prproj", "loop": "rev", "trigger": trigger, "status": "pass"})
    events, cbs = _callbacks()
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: pytest.fail("duplicate run"))
    engine._safe_run("prproj", "rev", trigger, {}, **cbs)
    assert events["rejected"].wait(5)


def test_safe_run_plain_pr_trigger_stays_repeatable(runs_dir, monkeypatch, limit):
    """Event mode `on_pr:#N` fires again on updates: an existing record does not drop it."""
    put_run("prproj2", {"id": "r1", "project": "prproj2", "loop": "rev", "trigger": "on_pr:#7", "status": "pass"})
    ran = threading.Event()
    events, cbs = _callbacks()
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: ran.set())
    engine._safe_run("prproj2", "rev", "on_pr:#7", {}, **cbs)
    assert ran.wait(5) and events["claimed"].is_set()


@pytest.mark.parametrize(
    ("project", "trigger", "rejected"),
    [("race1", "on_pr:#7@u20261113T142820Z", True), ("race2", "on_issue:#7", True), ("race3", "on_pr:#7", False)],
)
def test_claim_trigger_run_rechecks_record_after_claim(runs_dir, monkeypatch, limit, project, trigger, rejected):
    """Gap between check and claim: the earlier run ends (record written, claim free)
    exactly between the two. The one-off check runs with the claim held → dropped,
    claim released; `on_pr:#N` (event mode) stays repeatable."""
    real_claim = engine.claim_run

    def claim_after_first_run_finished(*a, **k):
        put_run(project, {"id": "r1", "project": project, "loop": "rev", "trigger": trigger, "status": "pass"})
        return real_claim(*a, **k)

    monkeypatch.setattr(engine, "claim_run", claim_after_first_run_finished)
    claim = engine._claim_trigger_run(project, "rev", trigger, {"pr_number": 7})
    assert (claim is None) is rejected
    if claim is not None:
        claim.release()
    again = real_claim(project, "rev", {"pr_number": 7})  # the claim did not get stuck
    assert again is not None
    again.release()


def test_claim_trigger_run_releases_claim_on_record_read_error(monkeypatch, limit):
    def boom(*a, **k):
        raise PermissionError("simulated")

    monkeypatch.setattr(engine, "loop_run_triggers", boom)
    with pytest.raises(PermissionError):
        engine._claim_trigger_run("raceproj2", "rev", "on_issue:#1", {"issue_number": 1})
    again = runs.claim_run("raceproj2", "rev", {"issue_number": 1})
    assert again is not None
    again.release()


@pytest.mark.parametrize(
    ("trigger", "once"),
    [
        ("on_issue:#1", True),
        ("on_slack:C1:1.0", True),
        ("on_pr:#7@abc123", True),
        ("on_pr:#7@u20261113T142820Z", True),
        ("on_pr:#7", False),
        ("cron", False),
    ],
)
def test_is_once_trigger(trigger, once):
    assert engine._is_once_trigger(trigger) is once


def test_safe_run_callback_error_does_not_stop_run(monkeypatch, limit, logs):
    done = threading.Event()
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: done.set())

    def boom():
        raise RuntimeError("secret-cause")

    engine._safe_run("cbproj4", "a", "cron", on_claimed=boom)
    assert done.wait(5)
    out = logs()
    assert "RuntimeError" in out and "secret-cause" not in out


def test_paused_run_blocks_exclusive_group_mates(limit, monkeypatch):
    """An approval gate holds the issue/PR for the whole `exclusive_group`: a group-mate must not run on a
    head the paused run will change once approved. Other PRs, loops outside the group and the resume
    of the paused run itself still go through."""
    from fabrikant import specs

    spec = {
        "repo": {"url": "x"},
        "max_parallel": 5,
        "loops": {"review": {"exclusive_group": "pr"}, "reply": {"exclusive_group": "pr"}, "other": {}},
    }
    monkeypatch.setattr(specs, "load_projects", lambda: {"pausegrp": spec})
    limit["n"] = 5
    _paused("pausegrp", "reply", {"pr_number": 5}, run_id="r1")
    assert runs.claim_run("pausegrp", "review", {"pr_number": 5}) is None  # group-mate, same PR
    claims = [
        runs.claim_run("pausegrp", "review", {"pr_number": 6}),  # other PR
        runs.claim_run("pausegrp", "other", {"pr_number": 5}),  # loop without a group
        runs.claim_run("pausegrp", "reply", {"pr_number": 5}, exclude_run_id="r1"),  # its own resume
    ]
    assert all(claims)
    for c in claims:
        c.release()


def test_paused_and_resumed_run_keep_original_claim_key(limit, monkeypatch):
    _group_spec(monkeypatch, "originalkey")
    _paused("originalkey", "reply", {"pr_number": 5, "issue_number": 12}, run_id="r1")
    record = stored_run("r1", "originalkey")
    record["vars"][runs.CLAIM_KEY_VAR] = "pr_number=5"
    put_run("originalkey", record)
    assert runs.claim_run("originalkey", "review", {"pr_number": 5}) is None
    resumed = runs.claim_run("originalkey", "reply", record["vars"], exclude_run_id="r1")
    assert resumed is not None
    assert runs.claim_run("originalkey", "review", {"pr_number": 5}) is None
    resumed.release()


def test_priority_worker_queued_resume_excludes_own_record(limit, monkeypatch):
    _group_spec(monkeypatch, "queuedresume")
    limit["n"] = 1
    _paused("queuedresume", "reply", {"pr_number": 5}, run_id="r1")
    held = runs.claim_run("queuedresume", "other", {"pr_number": 9})
    assert held is not None
    started = threading.Event()
    queued = engine.spawn_priority_worker(
        "queuedresume", "reply", {"pr_number": 5}, exclude_run_id="r1", work=lambda claim: started.set()
    )
    assert queued and not started.is_set()
    held.release()
    assert started.wait(5)


def test_pause_lookup_and_claim_are_atomic(limit, monkeypatch):
    _group_spec(monkeypatch, "atomicgrp")
    entered = threading.Event()
    continue_read = threading.Event()
    results = []

    def paused(*args, **kwargs):
        entered.set()
        assert continue_read.wait(5)
        return set()

    monkeypatch.setattr(runs, "paused_dedupe_keys", paused)
    first = threading.Thread(target=lambda: results.append(runs.claim_run("atomicgrp", "review", {"pr_number": 5})))
    first.start()
    assert entered.wait(5)
    second = threading.Thread(target=lambda: results.append(runs.claim_run("atomicgrp", "reply", {"pr_number": 5})))
    second.start()
    continue_read.set()
    first.join(5)
    second.join(5)
    assert len(results) == 2 and sum(c is not None for c in results) == 1
    next(c for c in results if c is not None).release()


def _group_spec(monkeypatch, project: str) -> None:
    from fabrikant import specs

    spec = {
        "repo": {"url": "x"},
        "max_parallel": 5,
        "loops": {"review": {"exclusive_group": "pr"}, "reply": {"exclusive_group": "pr"}, "other": {}},
    }
    monkeypatch.setattr(specs, "load_projects", lambda: {project: spec})


def test_queued_run_waits_for_paused_group_mate(limit, monkeypatch):
    """Review point PR #20: a queued (blocking) run waited for the running group-mate, but started as soon
    as the mate released its claim to pause for approval. It must wait until the approval is decided."""
    _group_spec(monkeypatch, "pausegrq")
    monkeypatch.setattr(config, "PAUSED_GROUP_RECHECK_SECONDS", 0.05)
    limit["n"] = 5
    review = runs.claim_run("pausegrq", "review", {"pr_number": 5})
    assert review is not None
    got: list = []
    waiter = threading.Thread(
        target=lambda: got.append(runs.claim_run("pausegrq", "reply", {"pr_number": 5}, blocking=True))
    )
    scope = runs.lock_key("pausegrq", "reply")
    real_conflict = runs._ClaimRequest.paused_conflict
    lookups: list[bool] = []

    def record_conflict(self):
        result = real_conflict(self)
        if self.blocking and self.key[0] == "pausegrq" and self.key[1] == "reply":
            lookups.append(result)
        return result

    monkeypatch.setattr(runs._ClaimRequest, "paused_conflict", record_conflict)
    waiter.start()
    assert _wait_until(lambda: runs.has_priority_waiter(scope))  # waiting for the running review
    assert waiter.is_alive() and not got
    _paused("pausegrq", "review", {"pr_number": 5}, run_id="r1")  # review pauses for approval …
    review.release()  # … and releases its claim
    assert _wait_until(lambda: not runs.has_priority_waiter(scope))  # waiter saw the pause, now uncounted
    assert _wait_until(lambda: len(lookups) >= 3)  # several re-checks while the approval is still open
    assert waiter.is_alive() and not got  # the approval gate still holds the PR
    # While it waits on the approval, it must not hold back trigger runs of the project (ADR 0015).
    trigger = not_none(runs.claim_run("pausegrq", "other", {"pr_number": 9}))
    trigger.release()
    _paused("pausegrq", "review", {"pr_number": 5}, run_id="r1", status="rejected")  # decided
    waiter.join(5)
    assert not waiter.is_alive() and got[0] is not None
    got[0].release()


def test_queued_resume_is_not_blocked_by_its_own_record(limit, monkeypatch):
    """Blocking claim with `exclude_run_id`: the run being resumed does not hold up its own claim; a
    different paused group-mate still would."""
    _group_spec(monkeypatch, "pausegrr")
    limit["n"] = 5
    _paused("pausegrr", "review", {"pr_number": 5}, run_id="r1")
    own = runs.claim_run("pausegrr", "reply", {"pr_number": 5}, blocking=True, exclude_run_id="r1")
    assert own is not None
    own.release()
    # Same loop: a manual run is not held by its own loop's paused run (ADR 0043, unchanged).
    same = runs.claim_run("pausegrr", "review", {"pr_number": 5}, blocking=True)
    assert same is not None
    same.release()


def _waiter(project: str, loop: str, variables: dict, got: list, **kwargs) -> threading.Thread:
    thread = threading.Thread(
        target=lambda: got.append(runs.claim_run(project, loop, variables, blocking=True, **kwargs)), daemon=True
    )
    thread.start()
    return thread


def test_paused_waiter_does_not_hold_back_trigger_while_rechecking(limit, monkeypatch):
    """Issue #63: a blocking waiter re-checking a known pause stays out of the priority count, so a trigger
    claim issued during the re-check (inside `paused_conflict`) is granted instead of dropped."""
    _group_spec(monkeypatch, "recheck63")
    monkeypatch.setattr(config, "PAUSED_GROUP_RECHECK_SECONDS", 0.02)
    limit["n"] = 5
    _paused("recheck63", "review", {"pr_number": 5}, run_id="r1")
    real = runs._ClaimRequest.paused_conflict
    rechecked = threading.Event()
    trigger: list[runs.RunClaim | None] = []
    calls = 0

    def lookup(self):
        nonlocal calls
        if self.blocking and self.key[1] == "reply":
            calls += 1
            if calls == 2:
                trigger.append(runs.claim_run("recheck63", "other", {"pr_number": 9}))
                rechecked.set()
        return real(self)

    monkeypatch.setattr(runs._ClaimRequest, "paused_conflict", lookup)
    got: list = []
    waiter = _waiter("recheck63", "reply", {"pr_number": 5}, got)
    assert rechecked.wait(5)
    assert len(trigger) == 1 and trigger[0] is not None
    trigger[0].release()
    _paused("recheck63", "review", {"pr_number": 5}, run_id="r1", status="rejected")
    waiter.join(5)
    assert not waiter.is_alive() and got and got[0] is not None
    got[0].release()


def test_trigger_granted_right_after_pause_wait(limit, monkeypatch):
    """Issue #63/#1043: after the wait on a known pause the queued run stays uncounted until its next
    lookup, so a trigger claim that gets the lock right after the wait ends is granted."""
    _group_spec(monkeypatch, "waitwindow")
    monkeypatch.setattr(config, "PAUSED_GROUP_RECHECK_SECONDS", 0.02)
    limit["n"] = 5
    _paused("waitwindow", "review", {"pr_number": 5}, run_id="r1")
    real_prepare = runs._prepare_lookup
    trigger: list[runs.RunClaim | None] = []
    prepares = 0

    def prepare(request, uncounted, known_pause):
        nonlocal prepares
        if request.blocking and request.key[1] == "reply":
            prepares += 1
            if prepares == 2:
                trigger.append(runs.claim_run("waitwindow", "other", {"pr_number": 9}))
        return real_prepare(request, uncounted, known_pause)

    monkeypatch.setattr(runs, "_prepare_lookup", prepare)
    got: list = []
    waiter = _waiter("waitwindow", "reply", {"pr_number": 5}, got)
    deadline = time.monotonic() + 5
    while not trigger and time.monotonic() < deadline:
        time.sleep(0.005)
    assert len(trigger) == 1 and trigger[0] is not None
    trigger[0].release()
    _paused("waitwindow", "review", {"pr_number": 5}, run_id="r1", status="rejected")
    waiter.join(5)
    assert not waiter.is_alive() and got and got[0] is not None
    got[0].release()


def test_paused_waiter_waiting_for_full_project_stays_counted(limit, monkeypatch):
    """Issue #1043: a waiter that found a pause earlier and then meets a full project is counted while
    waiting for the slot, so a trigger run arriving after the slot became free yields to it."""
    _group_spec(monkeypatch, "fullafterpause")
    monkeypatch.setattr(config, "PAUSED_GROUP_RECHECK_SECONDS", 0.02)
    limit["n"] = 1
    _paused("fullafterpause", "review", {"pr_number": 5}, run_id="r1")
    scope = runs.lock_key("fullafterpause", "reply")
    real_lookup = runs.paused_dedupe_keys
    looked = threading.Event()

    def lookup(*args, **kwargs):
        if args[:2] == ("fullafterpause", "review"):
            looked.set()
        return real_lookup(*args, **kwargs)

    monkeypatch.setattr(runs, "paused_dedupe_keys", lookup)
    got: list = []
    waiter = _waiter("fullafterpause", "reply", {"pr_number": 5}, got)
    assert looked.wait(5)
    deadline = time.monotonic() + 5
    while runs.has_priority_waiter(scope) and time.monotonic() < deadline:
        time.sleep(0.005)
    assert not runs.has_priority_waiter(scope)  # waiting on the pause is uncounted
    holder = not_none(runs.claim_run("fullafterpause", "other", {"pr_number": 9}))
    deadline = time.monotonic() + 5
    while not runs.has_priority_waiter(scope) and time.monotonic() < deadline:
        time.sleep(0.005)
    assert runs.has_priority_waiter(scope)  # waiting for the full project is counted
    with runs._slots_cond:
        holder.release()  # the slot is free, but the waiter cannot run while the lock is held
        trigger = runs.claim_run("fullafterpause", "other", {"pr_number": 10})
    if trigger is not None:
        trigger.release()
    assert trigger is None  # the trigger arriving later yields to the queued waiter
    _paused("fullafterpause", "review", {"pr_number": 5}, run_id="r1", status="rejected")
    waiter.join(5)
    assert not waiter.is_alive() and got and got[0] is not None
    got[0].release()


def test_store_error_without_known_pause_keeps_priority_during_retry_read(limit, monkeypatch):
    """Issue #1043: after a store error without a known pause only the backoff is uncounted; a trigger
    run arriving during the retry read yields to the queued run."""
    _group_spec(monkeypatch, "retrypriority")
    monkeypatch.setattr(config, "PAUSED_GROUP_RECHECK_SECONDS", 0.01)
    monkeypatch.setattr(config, "CLAIM_STORE_RETRY_SECONDS", 0.001)
    monkeypatch.setattr(config, "CLAIM_STORE_MAX_ATTEMPTS", 5)
    limit["n"] = 5
    real = runs._ClaimRequest.paused_conflict
    trigger: list[runs.RunClaim | None] = []
    calls = 0

    def lookup(self):
        nonlocal calls
        if self.blocking:
            calls += 1
            if calls == 1:
                raise OSError("store down")
            if calls == 2:
                trigger.append(runs.claim_run("retrypriority", "other", {"pr_number": 9}))
        return real(self)

    monkeypatch.setattr(runs._ClaimRequest, "paused_conflict", lookup)
    got: list = []
    waiter = _waiter("retrypriority", "reply", {"pr_number": 5}, got)
    waiter.join(5)
    if trigger and trigger[0] is not None:
        trigger[0].release()
    assert not waiter.is_alive() and got and got[0] is not None
    assert len(trigger) == 1 and trigger[0] is None  # yielded during the retry read
    got[0].release()


def test_non_blocking_store_error_does_not_leak_priority(limit, monkeypatch):
    """Issue #1043: a non-blocking claim is never in the priority count; a store error from its pause
    lookup propagates without leaking a priority waiter that would block later trigger runs."""
    _group_spec(monkeypatch, "nonblockerr")
    limit["n"] = 5
    real = runs._ClaimRequest.paused_conflict
    scope = runs.lock_key("nonblockerr", "reply")

    def broken(_self):
        raise OSError("store down")

    monkeypatch.setattr(runs._ClaimRequest, "paused_conflict", broken)
    with pytest.raises(OSError, match="store down"):
        runs.claim_run("nonblockerr", "reply", {"pr_number": 5})
    assert not runs.has_priority_waiter(scope)
    monkeypatch.setattr(runs._ClaimRequest, "paused_conflict", real)
    trigger = runs.claim_run("nonblockerr", "other", {"pr_number": 9})
    assert trigger is not None
    trigger.release()


def test_backoff_while_known_pause_keeps_claim_uncounted(limit, monkeypatch):
    """Issue #1043: the backoff after a store error while re-reading a known pause leaves the claim
    uncounted, so a trigger claim that gets the lock right after the backoff is granted."""
    _group_spec(monkeypatch, "backoffpause")
    monkeypatch.setattr(config, "PAUSED_GROUP_RECHECK_SECONDS", 0.02)
    monkeypatch.setattr(config, "CLAIM_STORE_RETRY_SECONDS", 0.001)
    monkeypatch.setattr(config, "CLAIM_STORE_MAX_ATTEMPTS", 5)
    limit["n"] = 5
    _paused("backoffpause", "review", {"pr_number": 5}, run_id="r1")
    real_lookup = runs._ClaimRequest.paused_conflict
    real_prepare = runs._prepare_lookup
    trigger: list[runs.RunClaim | None] = []
    trigger_done = threading.Event()
    lookups = 0
    prepares = 0

    def lookup(self):
        nonlocal lookups
        if self.blocking and self.key[1] == "reply":
            lookups += 1
            if lookups == 2:
                raise OSError("store down")
        return real_lookup(self)

    def prepare(request, uncounted, known_pause):
        nonlocal prepares
        if request.blocking and request.key[1] == "reply":
            prepares += 1
            if prepares == 3:
                trigger.append(runs.claim_run("backoffpause", "other", {"pr_number": 9}))
                trigger_done.set()
        return real_prepare(request, uncounted, known_pause)

    monkeypatch.setattr(runs._ClaimRequest, "paused_conflict", lookup)
    monkeypatch.setattr(runs, "_prepare_lookup", prepare)
    got: list = []
    waiter = _waiter("backoffpause", "reply", {"pr_number": 5}, got)
    assert trigger_done.wait(5)
    assert len(trigger) == 1 and trigger[0] is not None
    trigger[0].release()
    _paused("backoffpause", "review", {"pr_number": 5}, run_id="r1", status="rejected")
    waiter.join(5)
    assert not waiter.is_alive() and got and got[0] is not None
    got[0].release()


def test_store_error_backoff_is_uncounted(limit, monkeypatch):
    """Issue #1043: without a known pause the run is uncounted during the backoff sleep after a store
    error, so a trigger run arriving then is still granted."""
    _group_spec(monkeypatch, "backofffree")
    monkeypatch.setattr(config, "CLAIM_STORE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(config, "CLAIM_STORE_MAX_ATTEMPTS", 5)
    limit["n"] = 5
    real = runs._ClaimRequest.paused_conflict
    real_sleep = runs.time.sleep
    trigger: list[runs.RunClaim | None] = []
    slept = threading.Event()

    def sleep(_seconds):
        slept.set()
        trigger.append(runs.claim_run("backofffree", "other", {"pr_number": 9}))
        real_sleep(0)

    def lookup(self):
        if self.blocking and not slept.is_set():
            raise OSError("store down")
        return real(self)

    monkeypatch.setattr(runs, "time", type("FakeTime", (), {"sleep": staticmethod(sleep)}))
    monkeypatch.setattr(runs._ClaimRequest, "paused_conflict", lookup)
    got: list = []
    waiter = _waiter("backofffree", "reply", {"pr_number": 5}, got)
    waiter.join(5)
    assert slept.is_set() and trigger and trigger[0] is not None
    trigger[0].release()
    assert not waiter.is_alive() and got and got[0] is not None
    got[0].release()


@pytest.mark.parametrize("baseline", [0, 1])
def test_exception_while_waiting_on_pause_restores_priority_count(limit, monkeypatch, baseline):
    """Issue #1043: an exception during the uncounted pause wait leaves the priority count as it was."""
    project = f"waitfail{baseline}"
    _group_spec(monkeypatch, project)
    _paused(project, "review", {"pr_number": 5}, run_id="r1")
    scope = runs.lock_key(project, "reply")
    if baseline:
        runs.mark_priority_waiter(scope, +1)
    try:

        def broken_wait(_timeout=None):
            raise RuntimeError("wait interrupted")

        monkeypatch.setattr(runs._slots_cond, "wait", broken_wait)
        with pytest.raises(RuntimeError, match="wait interrupted"):
            runs.claim_run(project, "reply", {"pr_number": 5}, blocking=True)
        assert runs.has_priority_waiter(scope) is bool(baseline)
    finally:
        if baseline:
            runs.mark_priority_waiter(scope, -1)
    assert not runs.has_priority_waiter(scope)


def test_two_paused_group_waiters_do_not_wake_each_other(limit, monkeypatch):
    _group_spec(monkeypatch, "nospin")
    monkeypatch.setattr(config, "PAUSED_GROUP_RECHECK_SECONDS", 0.2)
    limit["n"] = 5
    reads = []
    original = runs.paused_dedupe_keys
    monkeypatch.setattr(runs, "paused_dedupe_keys", lambda *a, **k: reads.append(1) or original(*a, **k))
    _paused("nospin", "review", {"pr_number": 5}, run_id="r1")
    _paused("nospin", "review", {"pr_number": 6}, run_id="r2")
    got: list = []
    waiters = [_waiter("nospin", "reply", {"pr_number": n}, got) for n in (5, 6)]
    waiters[0].join(0.5)
    assert len(reads) < 12  # a few periodic rechecks, not a busy loop
    _paused("nospin", "review", {"pr_number": 5}, run_id="r1", status="rejected")
    _paused("nospin", "review", {"pr_number": 6}, run_id="r2", status="rejected")
    for w in waiters:
        w.join(5)
    assert len(got) == 2
    for claim in got:
        claim.release()


def test_two_paused_group_mates_resume_oldest_first(limit, monkeypatch):
    _group_spec(monkeypatch, "twopaused")
    limit["n"] = 5
    _paused("twopaused", "review", {"pr_number": 5}, run_id="r1")
    _paused("twopaused", "reply", {"pr_number": 5}, run_id="r2")
    assert runs.claim_run("twopaused", "reply", {"pr_number": 5}, exclude_run_id="r2") is None
    older = runs.claim_run("twopaused", "review", {"pr_number": 5}, exclude_run_id="r1")
    assert older is not None
    older.release()


@pytest.mark.parametrize("failing", ["get_record", "load_records"])
def test_blocking_claim_survives_store_errors(limit, monkeypatch, failing):
    _group_spec(monkeypatch, "storeerr")
    monkeypatch.setattr(config, "PAUSED_GROUP_RECHECK_SECONDS", 0.01)
    monkeypatch.setattr(config, "CLAIM_STORE_RETRY_SECONDS", 0.01)
    store = runs.STORE
    calls = []

    class FlakyStore:
        """Wraps the shared store; patching its attributes would leak into later tests."""

        def __getattr__(self, name):
            original = getattr(store, name)
            if name != failing:
                return original

            def flaky(*args, **kwargs):
                calls.append(1)
                if len(calls) == 1:
                    raise OSError("store down")
                return original(*args, **kwargs)

            return flaky

    monkeypatch.setattr(runs, "STORE", FlakyStore())
    got: list = []
    _waiter("storeerr", "reply", {"pr_number": 5}, got, exclude_run_id="r9").join(5)
    assert len(calls) >= 2 and got and got[0] is not None
    got[0].release()


def test_reference_set_after_start_still_holds_the_pr(limit, monkeypatch):
    _group_spec(monkeypatch, "latekey")
    _paused("latekey", "reply", {runs.CLAIM_KEY_VAR: "", "pr_number": 5}, run_id="r1")
    assert runs.claim_run("latekey", "review", {"pr_number": 5}) is None


def test_queued_worker_gives_up_on_a_permanently_broken_store(limit, monkeypatch):
    _group_spec(monkeypatch, "deadstore")
    monkeypatch.setattr(config, "CLAIM_STORE_RETRY_SECONDS", 0.001)
    monkeypatch.setattr(config, "CLAIM_STORE_MAX_ATTEMPTS", 3)
    calls, gave_up = [], threading.Event()

    def broken(*_args, **_kwargs):
        calls.append(1)
        raise OSError("store gone")

    held = runs.claim_run("deadstore", "reply", {"pr_number": 5})
    assert held is not None
    monkeypatch.setattr(runs, "paused_dedupe_keys", broken)
    got: list = []

    def wait_for_claim() -> None:
        try:
            runs.claim_run("deadstore", "review", {"pr_number": 6}, blocking=True)
        except OSError as e:
            got.append(e)
            gave_up.set()

    threading.Thread(target=wait_for_claim, daemon=True).start()
    assert gave_up.wait(5)
    assert len(calls) == 3 and got and not runs.has_priority_waiter(runs.lock_key("deadstore", "review"))
    held.release()


def test_store_is_read_outside_the_claim_lock(limit, monkeypatch):
    """A slow store must not stall releases and claims of other items."""
    _group_spec(monkeypatch, "slowstore")
    limit["n"] = 5
    entered, finish = threading.Event(), threading.Event()

    def slow(*_args, **_kwargs):
        if not entered.is_set():  # only the first lookup hangs
            entered.set()
            assert finish.wait(5)
        return set()

    monkeypatch.setattr(runs, "paused_dedupe_keys", slow)
    got: list = []
    first = threading.Thread(target=lambda: got.append(runs.claim_run("slowstore", "review", {"pr_number": 5})))
    first.start()
    assert entered.wait(5)
    other = runs.claim_run("slowstore", "other", {"pr_number": 9})  # granted while the first lookup still hangs
    assert other is not None
    other.release()
    finish.set()
    first.join(5)
    assert got and got[0] is not None
    got[0].release()


def test_priority_worker_reports_a_claim_that_gave_up(limit, monkeypatch):
    failed = threading.Event()
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)  # the worker re-raises
    real = engine.claim_run

    def claim(*args, **kwargs):
        if kwargs.get("blocking"):
            raise OSError("store gone")
        return real(*args, **kwargs)

    monkeypatch.setattr(engine, "claim_run", claim)
    limit["n"] = 1
    held = real("gaveup", "other", {"pr_number": 9})
    assert held is not None
    assert engine.spawn_priority_worker(
        "gaveup", "develop", {"pr_number": 5}, work=lambda _c: None, on_start_error=failed.set
    )
    assert failed.wait(5)
    runs.mark_priority_waiter(runs.lock_key("gaveup", "develop"), -1)  # the stubbed claim never took it back
    held.release()


# ---------------------------------------------------------------- loop max_parallel (ADR 0028, amendment 2026-12-08)
def _loop_limit_spec(monkeypatch, project: str, project_limit: int = 5) -> None:
    """`compose` may run once at a time across all PRs (host-wide resource), `other` has no loop limit."""
    from fabrikant import specs

    spec = {
        "repo": {"url": "x"},
        "max_parallel": project_limit,
        "loops": {"compose": {"max_parallel": 1}, "other": {}},
    }
    monkeypatch.setattr(specs, "load_projects", lambda: {project: spec})


def test_loop_limits_reads_loop_option():
    spec = {"loops": {"a": {"max_parallel": 2}, "b": {}, "c": {"max_parallel": True}, "d": "broken"}}
    assert runs.loop_limits("x", spec) == {"a": 2}
    assert runs.loop_limits("x", {"loops": {}}) == {}


def test_approved_resumes_of_a_limited_loop_run_one_after_another(limit, monkeypatch):
    """Issue #387: two approved runs of a `max_parallel: 1` loop for different PRs. The second waits for the
    first to end, on its own thread (no pool worker), and resumes the paused run instead of asking again."""
    from fabrikant import chat

    _loop_limit_spec(monkeypatch, "looplim1")
    limit["n"] = 5
    _paused("looplim1", "compose", {"pr_number": 1}, run_id="r1")
    _paused("looplim1", "compose", {"pr_number": 2}, run_id="r2")
    started = {rid: threading.Event() for rid in ("r1", "r2")}
    finish = {rid: threading.Event() for rid in ("r1", "r2")}
    calls: list[tuple[str, str | None]] = []

    def fake_run_loop(project, loop, trigger="manual", resume_id=None, **kwargs):
        calls.append((trigger, resume_id))
        assert resume_id is not None
        started[resume_id].set()
        assert finish[resume_id].wait(10)

    monkeypatch.setattr(chat, "run_loop", fake_run_loop)
    original_claim = engine.claim_run
    entered_wait = threading.Event()
    claim_errors: list[str] = []

    def observing_claim(project, loop, variables=None, *, blocking=False, registered=False, exclude_run_id=None):
        is_resume_wait = blocking and exclude_run_id == "r2"
        if is_resume_wait:
            entered_wait.set()
        claim = original_claim(
            project, loop, variables, blocking=blocking, registered=registered, exclude_run_id=exclude_run_id
        )
        if is_resume_wait and (claim is None or not finish["r1"].is_set()):
            claim_errors.append("r2 claimed the loop slot while r1 was still running")
        return claim

    monkeypatch.setattr(engine, "claim_run", observing_claim)
    assert chat._start_resume_worker("looplim1", stored_run("r1", "looplim1"))
    assert started["r1"].wait(5)
    assert chat._start_resume_worker("looplim1", stored_run("r2", "looplim1"))
    assert entered_wait.wait(5)  # r2's worker reached its blocking claim for the loop slot
    deadline = time.monotonic() + 5
    while runs.has_priority_waiter("looplim1") and time.monotonic() < deadline:
        time.sleep(0.01)  # yield once the loop-slot-only wait stopped holding back other loops
    assert not runs.has_priority_waiter("looplim1")
    assert not started["r2"].is_set()  # the loop slot is taken by r1
    assert engine.pool_status()["busy"] == 0  # the waiting resume holds no worker
    queued = stored_run("r2", "looplim1")
    assert queued["status"] == "needs_approval" and queued.get("approval_queued")  # approval kept, queued
    # Other loops of the project are not held back while the resume waits for its loop slot.
    other = runs.claim_run("looplim1", "other", {"pr_number": 2})
    assert other is not None
    other.release()
    finish["r1"].set()
    assert started["r2"].wait(5)
    assert claim_errors == []
    finish["r2"].set()
    assert calls == [("approve", "r1"), ("approve", "r2")]  # resumed, no new run asking for approval


def test_paused_run_holds_no_loop_slot(limit, monkeypatch):
    _loop_limit_spec(monkeypatch, "looplim2")
    _paused("looplim2", "compose", {"pr_number": 1}, run_id="r1")
    running = runs.claim_run("looplim2", "compose", {"pr_number": 2})  # the paused run does not count
    assert running is not None
    assert runs.claim_run("looplim2", "compose", {"pr_number": 3}) is None  # the running one does
    running.release()
    again = runs.claim_run("looplim2", "compose", {"pr_number": 3})
    assert again is not None
    again.release()


def test_trigger_run_over_loop_limit_is_dropped_and_fires_again(runs_dir, limit, monkeypatch):
    """Over the loop limit a trigger run is dropped without a run record, so the reconcile poll fires it again;
    once the slot is free, the same trigger runs."""
    _loop_limit_spec(monkeypatch, "looplim3")
    ran: list[str] = []
    monkeypatch.setattr(engine, "run_loop", lambda project, loop, trigger="", **k: ran.append(trigger))
    held = runs.claim_run("looplim3", "compose", {"pr_number": 1})
    assert held is not None
    events, cbs = _callbacks()
    engine._safe_run("looplim3", "compose", "on_pr:#2@abc", {"pr_number": 2}, **cbs)
    assert events["rejected"].wait(5) and not events["claimed"].is_set()
    assert ran == [] and "on_pr:#2@abc" not in runs.loop_run_triggers("looplim3", "compose")
    held.release()
    events, cbs = _callbacks()
    engine._safe_run("looplim3", "compose", "on_pr:#2@abc", {"pr_number": 2}, **cbs)  # next poll
    assert events["claimed"].wait(5)
    deadline = time.monotonic() + 5
    while not ran and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ran == ["on_pr:#2@abc"]


def test_loop_limit_leaves_other_loops_alone_and_project_limit_applies(limit, monkeypatch):
    _loop_limit_spec(monkeypatch, "looplim4")
    limit["n"] = 3
    compose = runs.claim_run("looplim4", "compose", {"pr_number": 1})
    assert compose is not None
    assert runs.claim_run("looplim4", "compose", {"pr_number": 2}) is None  # loop limit
    others = [runs.claim_run("looplim4", "other", {"pr_number": n}) for n in (1, 2)]
    assert all(others)  # other loops are unaffected
    assert runs.claim_run("looplim4", "other", {"pr_number": 3}) is None  # the project limit still applies
    for c in [compose, *others]:
        c.release()


def test_queued_run_waiting_for_loop_slot_does_not_hold_back_other_loops(limit, monkeypatch):
    """A queued run that waits only for its loop slot is no priority waiter for the project: trigger runs of
    other loops go ahead, trigger runs of the same loop yield to it."""
    _loop_limit_spec(monkeypatch, "looplim5")
    compose = runs.claim_run("looplim5", "compose", {"pr_number": 1})
    assert compose is not None
    got: list = []
    waiter = _waiter("looplim5", "compose", {"pr_number": 2}, got)
    scope = runs.lock_key("looplim5", "compose")
    assert _wait_until(
        lambda: runs.slot_snapshot()["loop_waiters"] == {"looplim5::compose": 1} and not runs.has_priority_waiter(scope)
    )  # waiter reached its loop-slot-only wait and is uncounted
    assert waiter.is_alive() and not got
    assert runs.slot_snapshot()["loop_waiters"] == {"looplim5::compose": 1}
    other = runs.claim_run("looplim5", "other", {"pr_number": 9})
    assert other is not None
    other.release()
    compose.release()
    waiter.join(5)
    assert got and got[0] is not None
    assert runs.claim_run("looplim5", "compose", {"pr_number": 3}) is None  # the waiter got the slot
    got[0].release()
    assert "looplim5::compose" not in runs.slot_snapshot()["loop_waiters"]


def test_loop_limit_applies_to_worktree_free_loops(limit, monkeypatch):
    from fabrikant import specs

    spec = {"repo": {"url": "x"}, "loops": {"sys": {"worktree": False, "lane": "system", "max_parallel": 1}}}
    monkeypatch.setattr(specs, "load_projects", lambda: {"looplim6": spec})
    first = runs.claim_run("looplim6", "sys", {"pr_number": 1})
    assert first is not None and not first.uses_slot
    assert runs.claim_run("looplim6", "sys", {"pr_number": 2}) is None
    first.release()


def test_loop_max_parallel_spec_validation(tmp_path):
    from fabrikant.specs import _validate_spec

    def spec(value):
        return {
            "root": str(tmp_path),
            "loops": {"l": {"max_parallel": value, "steps": [{"type": "report", "text": "x"}]}},
        }

    _validate_spec(spec(1))
    for bad in (0, -1, "1", True, 1.5):
        with pytest.raises(ValueError, match="max_parallel"):
            _validate_spec(spec(bad))
