"""runs: claim_run, priority waiter, runs_dir_for, list_runs, last_run_per_loop, parse_runs,
select_pending_approvals, get_run, get_run_log, _valid_run_id."""

from __future__ import annotations

import json
from typing import Any

from helpers import put_run

from fabrikant import runs

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


def _write(runs_dir, project, rid, status="pass", loop="l", log=None):
    d = runs_dir / project
    d.mkdir(parents=True, exist_ok=True)
    rec: dict[str, Any] = {
        "id": rid,
        "project": project,
        "loop": loop,
        "status": status,
        "started": "2024-01-01T00:00:00Z",
    }
    put_run(project, rec)
    if log is not None:
        (d / f"{rid}.log").write_text(log)
    return rec


# ---------------------------------------------------------------- _valid_run_id
def test_valid_run_id():
    assert runs._valid_run_id("20240101T000000Z-abc-l") is True
    assert runs._valid_run_id("") is False
    assert runs._valid_run_id("a/b") is False
    assert runs._valid_run_id("a\\b") is False
    assert runs._valid_run_id("..") is False


# ---------------------------------------------------------------- runs_dir_for


def test_claim_run_yields_to_priority_waiter(runs_dir):
    """A waiting release has priority: a new claim does not get the FREE slot (ADR 0015)."""
    runs.mark_priority_waiter("acq_pending", +1)
    try:
        assert runs.has_priority_waiter("acq_pending")
        assert runs.claim_run("acq_pending", "l") is None
        other = runs.claim_run("acq_other", "l")
        assert other is not None, "other projects unaffected"
        other.release()
    finally:
        runs.mark_priority_waiter("acq_pending", -1)
    claim = runs.claim_run("acq_pending", "l")
    assert claim is not None
    claim.release()


def test_mark_priority_waiter_counts_and_cleans_up():
    runs.mark_priority_waiter("cnt", +1)
    runs.mark_priority_waiter("cnt", +1)
    runs.mark_priority_waiter("cnt", -1)
    assert runs.has_priority_waiter("cnt")
    runs.mark_priority_waiter("cnt", -1)
    assert not runs.has_priority_waiter("cnt")
    runs.mark_priority_waiter("cnt", -1)  # underflow → no negative counter
    assert not runs.has_priority_waiter("cnt")


def test_runs_dir_for(runs_dir):
    d = runs.runs_dir_for("p")
    assert d.is_dir()
    assert d == runs_dir / "p"


# ---------------------------------------------------------------- list_runs
def test_list_runs_all(runs_dir):
    _write(runs_dir, "p", "r1")
    _write(runs_dir, "q", "r2")
    out = runs.list_runs()
    assert {r["id"] for r in out} == {"r1", "r2"}


def test_list_runs_filter_project(runs_dir):
    _write(runs_dir, "p", "r1")
    _write(runs_dir, "q", "r2")
    out = runs.list_runs("p")
    assert [r["id"] for r in out] == ["r1"]


def test_list_runs_limit(runs_dir):
    for i in range(5):
        _write(runs_dir, "p", f"r{i}")
    out = runs.list_runs("p", limit=3)
    assert len(out) == 3


def test_last_run_per_loop_sees_runs_beyond_recent_window(runs_dir):
    """A rare loop stays visible even when many newer runs of other
    loops follow (previously: only the 20 newest → "never run")."""
    old = _write(runs_dir, "p", "r-old", status="fail", loop="rare")
    old["finished"] = "2024-01-01T00:01:00Z"
    put_run("p", old)
    for i in range(30):
        rec = _write(runs_dir, "p", f"r-{i:02d}", loop="busy")
        rec["started"] = f"2024-02-01T00:00:{i:02d}Z"
        put_run("p", rec)
    last = runs.last_run_per_loop(runs.load_runs("p"))
    assert last["rare"] == {
        "status": "fail",
        "finished": "2024-01-01T00:01:00Z",
        "id": "r-old",
        "failure_kind": "unknown",  # legacy data without the field (ADR 0035)
        "approval_queued": "",
    }
    assert last["busy"]["id"] == "r-29"


def test_last_run_per_loop_skips_records_without_loop(runs_dir):
    rec = _write(runs_dir, "p", "r-noloop")
    del rec["loop"]
    put_run("p", rec)
    assert runs.last_run_per_loop(runs.load_runs("p")) == {}


def test_last_run_per_loop_picks_newest_regardless_of_order():
    recs = [
        {"id": "a", "loop": "l", "status": "pass", "started": "2024-01-02"},
        {"id": "b", "loop": "l", "status": "fail", "started": "2024-01-03"},
        {"id": "c", "loop": "l", "status": "pass", "started": "2024-01-01"},
        {"id": "d", "loop": "l", "status": "pass", "started": None},
    ]
    assert runs.last_run_per_loop(runs.parse_runs(recs, "p"))["l"]["id"] == "b"


def test_parse_runs_skips_unloadable_records():
    recs = [{"id": "a", "status": "pass"}, {"id": "", "status": "pass"}, {"id": "b", "status": 5}]
    assert [r.id for r in runs.parse_runs(recs, "p")] == ["a"]


def test_select_pending_approvals_filters_and_sorts():
    recs = [
        {"id": "a", "status": "needs_approval", "started": "2024-01-01"},
        {"id": "b", "status": "pass", "started": "2024-01-05"},
        {"id": "c", "status": "needs_approval", "started": "2024-01-03"},
        {"id": "", "status": "needs_approval", "started": "2024-01-09"},
    ]
    assert [r["id"] for r in runs.select_pending_approvals(recs)] == ["c", "a"]


def test_list_runs_sorted_by_started(runs_dir):
    put_run("p", {"id": "old", "status": "pass", "started": "2020-01-01"})
    put_run("p", {"id": "new", "status": "pass", "started": "2024-01-01"})
    out = runs.list_runs("p")
    assert [r["id"] for r in out] == ["new", "old"]


# ---------------------------------------------------------------- pending_approvals
def test_pending_approvals_filters_needs_approval(runs_dir):
    _write(runs_dir, "p", "r1", status="pass")
    _write(runs_dir, "p", "r2", status="needs_approval")
    _write(runs_dir, "p", "r3", status="running")
    out = runs.pending_approvals("p")
    assert [r["id"] for r in out] == ["r2"]


def test_pending_approvals_all_projects(runs_dir):
    _write(runs_dir, "p", "r1", status="needs_approval")
    _write(runs_dir, "q", "r2", status="needs_approval")
    _write(runs_dir, "q", "r3", status="pass")
    out = runs.pending_approvals()
    assert {r["id"] for r in out} == {"r1", "r2"}


def test_pending_approvals_sorted_newest_first(runs_dir):
    put_run("p", {"id": "old", "status": "needs_approval", "started": "2020-01-01"})
    put_run("p", {"id": "new", "status": "needs_approval", "started": "2024-01-01"})
    out = runs.pending_approvals("p")
    assert [r["id"] for r in out] == ["new", "old"]


def test_pending_approvals_empty(runs_dir):
    _write(runs_dir, "p", "r1", status="pass")
    assert runs.pending_approvals("p") == []
    assert runs.pending_approvals("none") == []


# ---------------------------------------------------------------- get_run
def test_get_run_by_project(runs_dir):
    _write(runs_dir, "p", "r1")
    assert runs.get_run("r1", "p")["id"] == "r1"
    assert runs.get_run("r1")["id"] == "r1"  # without project → search


def test_get_run_missing(runs_dir):
    assert runs.get_run("nope") is None


def test_get_run_invalid_id(runs_dir):
    assert runs.get_run("../etc") is None


# ---------------------------------------------------------------- get_run_log
def test_get_run_log(runs_dir):
    _write(runs_dir, "p", "r1", log="line1\nline2")
    assert runs.get_run_log("r1", "p") == "line1\nline2"
    assert runs.get_run_log("r1") == "line1\nline2"


def test_get_run_log_missing(runs_dir):
    _write(runs_dir, "p", "r1")  # no .log
    assert runs.get_run_log("r1", "p") is None
    assert runs.get_run_log("nope") is None


def test_get_run_log_invalid_id(runs_dir):
    assert runs.get_run_log("..") is None


# ---------------------------------------------------------------- List/Get ignore .tmp leftovers


def test_claim_run_registered_waiter_is_consumed(runs_dir):
    """registered=True: the synchronously registered priority waiter is removed after the claim."""
    runs.mark_priority_waiter("reg", +1)
    claim = runs.claim_run("reg", "l", blocking=True, registered=True)
    assert claim is not None
    assert not runs.has_priority_waiter("reg")
    claim.release()


# ---------------------------------------------------------------- Project traversal
def test_valid_project():
    assert runs._valid_project("p") is True
    for bad in ("", ".", "..", "../x", "a/b", "a\\b", "/etc"):
        assert runs._valid_project(bad) is False


def test_project_traversal_rejected(runs_dir):
    _write(runs_dir, "p", "r1", log="x")
    outside = runs_dir.parent / "secret"
    outside.mkdir(exist_ok=True)
    (outside / "r1.json").write_text(json.dumps({"id": "r1"}))
    (outside / "r1.log").write_text("secret")
    for bad in ("../secret", str(outside), "..", "a/b"):
        assert runs.get_run("r1", bad) is None
        assert runs.get_run_log("r1", bad) is None
        assert runs.list_runs(bad) == []


# ---------------------------------------------------------------- exclusive_group
_PR_CYCLE = {"loops": {"review-pr": {"exclusive_group": "pr"}, "pr-reply": {"exclusive_group": "pr"}, "other": {}}}


def test_exclusive_groups_reads_loop_option():
    assert runs.exclusive_groups("x", _PR_CYCLE) == {"review-pr": "pr", "pr-reply": "pr"}
    assert runs.exclusive_groups("x", {"loops": {}}) == {}


def test_exclusive_groups_unloadable_spec_is_empty(monkeypatch):
    from fabrikant import specs

    def boom():
        raise ValueError("broken spec")

    monkeypatch.setattr(specs, "load_projects", boom)
    assert runs.exclusive_groups("x") == {}


def test_claim_run_exclusive_group_blocks_same_item_only(runs_dir, monkeypatch):
    """review-pr and pr-reply ran in parallel on one PR — the review judged an outdated head."""
    from fabrikant import specs

    spec = {**_PR_CYCLE, "repo": {"url": "x"}, "max_parallel": 5}
    monkeypatch.setattr(specs, "load_projects", lambda: {"excl": spec})
    review = runs.claim_run("excl", "review-pr", {"pr_number": 7})
    assert review is not None
    try:
        assert runs.claim_run("excl", "pr-reply", {"pr_number": 7}) is None  # same group, same PR
        other_pr = runs.claim_run("excl", "pr-reply", {"pr_number": 8})
        unrelated = runs.claim_run("excl", "other", {"pr_number": 7})  # loop without a group
        assert other_pr is not None and unrelated is not None
        other_pr.release()
        unrelated.release()
    finally:
        review.release()
    after = runs.claim_run("excl", "pr-reply", {"pr_number": 7})
    assert after is not None
    after.release()


def test_blocking_claim_waits_for_exclusive_group(runs_dir, monkeypatch):
    """A queued (blocking) run waits until the other loop of its group is done with the same PR."""
    import threading

    from fabrikant import specs

    spec = {**_PR_CYCLE, "repo": {"url": "x"}, "max_parallel": 5}
    monkeypatch.setattr(specs, "load_projects", lambda: {"excl": spec})
    review = runs.claim_run("excl", "review-pr", {"pr_number": 7})
    assert review is not None
    got: list = []
    waiter = threading.Thread(
        target=lambda: got.append(runs.claim_run("excl", "pr-reply", {"pr_number": 7}, blocking=True))
    )
    waiter.start()
    waiter.join(0.3)
    assert waiter.is_alive() and not got  # still waiting for review-pr
    review.release()
    waiter.join(5)
    assert not waiter.is_alive() and got[0] is not None
    got[0].release()


def test_show_run_legacy_failed_gate_with_passing_retry_shows_final_state():
    """A stored record whose base gate row still says fail but whose retry passed (#767) shows no ✖."""
    rec = {
        "id": "20261218T201602Z-abc",
        "project": "p",
        "loop": "l",
        "status": "pass",
        "started": "2026-12-18T20:16:02Z",
        "steps": [
            {
                "name": "test",
                "type": "shell",
                "status": "fail",
                "failure_kind": "outcome",
                "summary": "coverage gate failed",
                "extra_records": [
                    {"name": "test · fix 1", "type": "agent", "status": "pass"},
                    {"name": "test · retry 1", "type": "shell", "status": "pass", "summary": "all green"},
                ],
            }
        ],
    }
    put_run("p", rec)
    shown = runs.show_run(rec["id"], "p")
    assert shown is not None
    assert "✔ test [shell] all green" in shown
    assert "✖" not in shown
