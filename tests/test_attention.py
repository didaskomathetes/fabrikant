"""Start page: which failed runs are still open (runs/attention.py) and the payload of GET /api/start."""

import json
import urllib.request
from datetime import UTC, datetime, timedelta

import pytest
from helpers import put_run

from fabrikant import config
from fabrikant.runmodel import VERDICT_MERGED, VERDICT_QUEUED
from fabrikant.runs import attention
from fabrikant.runstore import parse_run

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)


def _rec(n, loop="develop", status="fail", project="p", steps=(), trigger="manual", **run_vars):
    """Run ``n`` hours before NOW."""
    started = (NOW - timedelta(hours=n)).isoformat()
    return {"id": f"r{n}", "project": project, "loop": loop, "status": status, "started": started,
            "trigger": trigger, "steps": list(steps), "vars": run_vars}  # fmt: skip


def _merge(status="pass", verdict=""):
    return {"name": "merge", "type": "pr_merge", "status": status, "verdict": verdict}


def _open(*recs):
    return [r.id for r in attention.open_failures([parse_run(rec) for rec in recs])]


def test_a_failure_stays_open_until_the_same_loop_takes_the_item_again():
    old = _rec(5, issue_number="7")
    assert _open(old) == ["r5"]
    assert _open(_rec(1, status="running", issue_number="7"), old) == []
    assert _open(_rec(1, status="pass", issue_number="8"), old) == ["r5"]  # another issue
    assert _open(_rec(1, status="pass", loop="review", issue_number="7"), old) == ["r5"]  # another loop
    assert _open(_rec(1, status="pass", project="q", issue_number="7"), old) == ["r5"]  # another project
    assert _open(_rec(1, status="pass", trigger="on_issue:#7"), old) == []  # the trigger names the issue


def test_a_canceled_run_takes_nothing_over():
    old = _rec(5, issue_number="7")
    assert _open(_rec(1, status="canceled", issue_number="7"), old) == ["r5"]


def test_a_later_merge_of_the_pr_settles_a_failure_of_any_loop():
    old = _rec(5, issue_number="7", pr_number="9")
    assert _open(_rec(1, loop="merge", status="pass", steps=[_merge()], pr_number="9"), old) == []
    merged = _merge(verdict=VERDICT_MERGED)
    assert _open(_rec(1, loop="merge", status="pass", steps=[merged], pr_number="9"), old) == []
    queued = _merge(verdict=VERDICT_QUEUED)
    assert _open(_rec(1, loop="merge", status="pass", steps=[queued], pr_number="9"), old) == ["r5"]
    # A failed merge is the newer failure of the same PR: only it is listed.
    assert _open(_rec(1, loop="merge", steps=[_merge("fail")], pr_number="9"), old) == ["r1"]


def test_runs_without_an_item_are_settled_by_the_next_run_of_the_loop():
    assert _open(_rec(1, loop="nightly", status="pass"), _rec(5, loop="nightly")) == []
    assert _open(_rec(1, loop="nightly"), _rec(3, loop="docs"), _rec(5, loop="nightly")) == ["r1", "r3"]


def test_overview_reads_all_projects_and_only_the_window():
    put_run("p", _rec(1, status="running", issue_number="1"))
    put_run("q", _rec(2, project="q", issue_number="2"))
    put_run("p", _rec(3, status="pass", issue_number="3"))
    put_run("p", _rec(24 * attention.WINDOW_DAYS + 1, issue_number="4"))
    overview = attention.runs_overview(NOW)
    assert {k: [r["id"] for r in overview[k]] for k in ("active", "failed", "finished")} == {
        "active": ["r1"],
        "failed": ["r2"],
        "finished": ["r3"],
    }


def test_an_approved_run_waiting_for_a_slot_is_active_one_waiting_for_a_human_is_not():
    put_run("p", _rec(1, status="needs_approval") | {"approval_queued": NOW.isoformat()})
    put_run("p", _rec(2, status="needs_approval"))
    assert [r["id"] for r in attention.runs_overview(NOW)["active"]] == ["r1"]


def test_the_overview_is_limited(monkeypatch):
    for limit in ("MAX_ACTIVE", "MAX_FAILED", "MAX_FINISHED"):
        monkeypatch.setattr(attention, limit, 1)
    for n, status in enumerate(["running", "running", "running", "fail", "fail", "pass", "pass"], start=1):
        put_run("p", _rec(n, status=status, issue_number=str(n)))
    overview = attention.runs_overview(NOW)
    assert [[r["id"] for r in overview[k]] for k in ("active", "failed", "finished")] == [["r1"], ["r4"], ["r6"]]


@pytest.fixture
def cron_projects(tmp_path, monkeypatch):
    (tmp_path / "projects").mkdir()
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    for name in ("one", "two"):
        (tmp_path / "projects" / f"{name}.fabrikant.yaml").write_text(
            f"name: {name}\nroot: {tmp_path}\nloops:\n  nightly:\n    triggers:\n"
            '      - {type: cron, cron: "0 3 * * *"}\n    steps:\n      - {type: shell, name: s, cmd: "true"}\n'
        )


def test_start_plans_one_time_runs_too(cron_projects):
    """Also of a paused loop, which a one-time run starts; not of a disabled one."""
    from fabrikant import pause, schedule
    from fabrikant.server.payloads import start_payload

    soon = datetime.now() + timedelta(seconds=30)
    schedule.add_onetime("one", "nightly", soon)
    schedule.add_onetime("two", "nightly", soon)
    pause.set_state("one", None, "paused", actor="test")
    pause.set_state("two", None, "disabled", actor="test")
    assert [(p["project"], p["next_due"]) for p in start_payload()["planned"]] == [
        ("one", soon.isoformat(timespec="seconds"))
    ]


def test_start_endpoint_plans_only_active_loops(cron_projects, live_server):
    from fabrikant import pause

    pause.set_state("two", None, "paused", actor="test")
    with urllib.request.urlopen(f"{live_server()}/api/start") as resp:
        body = json.load(resp)
    assert [(p["project"], p["loop"]) for p in body["planned"]] == [("one", "nightly")]
    assert body["planned"][0]["next_due"]
    assert body["active"] == body["failed"] == body["finished"] == []
