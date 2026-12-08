"""Approved runs waiting for a slot are not "awaiting approval" (issue #397).

An approved resume that waits for a free project or loop slot keeps the status ``needs_approval`` and gets
``approval_queued`` (ADR 0015, ADR 0028 amendment 2026-12-08). Every consumer — ``/api/schedule``, the project
payload, the inbox, the run search, MCP and CLI — must show it as "approved, waiting for a slot" with its place in
line, and must still count a truly paused run.
"""

from __future__ import annotations

import json
import urllib.request

import pytest
from helpers import put_run

from fabrikant import config, engine, inbox, runs, runsearch
from fabrikant import mcp_server as mcp

pytestmark = pytest.mark.run_stores()

PROJECT = "qr"
PAUSED_ID = "20260108T090000Z-qr-paused"
FIRST_ID = "20260108T100000Z-qr-trace-1"
SECOND_ID = "20260108T100500Z-qr-trace-2"

SPEC = """\
name: qr
root: __ROOT__
description: d
repo:
  branch: main
loops:
  trace-run:
    description: host-wide docker stack
    max_parallel: 1
    triggers:
      - {type: manual}
    steps:
      - {type: shell, name: a, cmd: "true", approval: true}
  review:
    description: plain
    triggers:
      - {type: manual}
    steps:
      - {type: shell, name: a, cmd: "true", approval: true}
"""


def _paused(run_id: str, loop: str, started: str, **extra) -> dict:
    return {
        "id": run_id,
        "project": PROJECT,
        "loop": loop,
        "status": "needs_approval",
        "trigger": "manual",
        "started": started,
        "waiting_step": "a",
        "approval": {"reason": "step", "step": "a", "what": "Shell: true"},
        "steps": [],
        **extra,
    }


@pytest.fixture
def qr_home(tmp_path, monkeypatch):
    home = tmp_path / "fabrikant_home"
    (home / "projects").mkdir(parents=True)
    (home / "runs" / PROJECT).mkdir(parents=True)
    (home / "projects" / f"{PROJECT}.fabrikant.yaml").write_text(SPEC.replace("__ROOT__", str(home)))
    monkeypatch.setattr(config, "PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "RUNS_DIR", home / "runs")
    monkeypatch.setattr(config, "STATE_DIR", home / "state")
    put_run(PROJECT, _paused(PAUSED_ID, "review", "2026-01-08T09:00:00"))
    # Two approved trace runs: the later approval is second in line for the loop's single slot.
    put_run(
        PROJECT,
        _paused(
            SECOND_ID,
            "trace-run",
            "2026-01-08T10:05:00",
            approved_by="bob",
            approval_queued="2026-01-08T11:02:00",
        ),
    )
    put_run(
        PROJECT,
        _paused(
            FIRST_ID,
            "trace-run",
            "2026-01-08T10:00:00",
            approved_by="anna",
            approval_queued="2026-01-08T11:01:00",
        ),
    )
    return home


@pytest.fixture
def busy_loop(qr_home):
    """The trace-run loop's only slot is taken by a running run (a claim in this process)."""
    claim = runs.claim_run(PROJECT, "trace-run", {"pr_number": 99})
    assert claim is not None
    yield
    claim.release()


def _get(url: str):
    with urllib.request.urlopen(url) as r:
        return json.loads(r.read().decode())


# ------------------------------------------------------------------ shared helper


def test_awaits_human_tells_paused_from_queued(qr_home):
    records = runs.load_records(PROJECT)
    by_id = {r["id"]: r for r in records}
    assert runs.awaits_human(by_id[PAUSED_ID]) is True
    assert runs.awaits_human(by_id[FIRST_ID]) is False
    assert runs.is_queued_resume(by_id[FIRST_ID]) is True
    typed = {r.id: r for r in runs.load_runs(PROJECT)}
    assert runs.awaits_human(typed[PAUSED_ID]) and not runs.awaits_human(typed[SECOND_ID])
    assert [r["id"] for r in runs.select_pending_approvals(records)] == [PAUSED_ID]
    assert [r.id for r in runs.pending_approval_runs(PROJECT)] == [PAUSED_ID]


# ------------------------------------------------------------------ /api/schedule


def test_schedule_lists_approved_queued_runs_apart_from_approvals(qr_home, busy_loop, clean_token, live_server):
    queue = _get(f"{live_server()}/api/schedule")["queue"]
    assert [a["id"] for a in queue["approval"]] == [PAUSED_ID]  # a truly paused run is still awaiting approval
    resumes = {e["id"]: e for e in queue["queued_resumes"]}
    assert set(resumes) == {FIRST_ID, SECOND_ID}
    second = resumes[SECOND_ID]
    assert (second["waits_for"], second["limit"], second["running"]) == ("loop", 1, 1)
    assert (second["position"], second["waiting"]) == (2, 2)
    assert (second["approved_by"], second["approved_at"]) == ("bob", "2026-01-08T11:02:00")
    assert resumes[FIRST_ID]["position"] == 1


# ------------------------------------------------------------------ project card payload, run view, inbox


def test_project_payload_counts_only_runs_awaiting_a_human(qr_home, busy_loop, clean_token, live_server):
    url = live_server()
    project = next(p for p in _get(f"{url}/api/projects") if p["name"] == PROJECT)
    assert [a["id"] for a in project["pending_approvals"]] == [PAUSED_ID]
    assert [(e["id"], e["position"]) for e in project["queued_resumes"]] == [(FIRST_ID, 1), (SECOND_ID, 2)]
    loops = {lp["name"]: lp for lp in project["loops"]}
    assert loops["trace-run"]["last"]["approval_queued"] == "2026-01-08T11:02:00"
    rec = _get(f"{url}/api/run/{SECOND_ID}?project={PROJECT}")
    assert rec["status"] == "needs_approval"  # the stored status stays, for compatibility
    assert rec["queued_resume"]["position"] == 2 and rec["queued_resume"]["approved_by"] == "bob"
    assert "queued_resume" not in _get(f"{url}/api/run/{PAUSED_ID}?project={PROJECT}")


def test_inbox_lists_only_runs_awaiting_a_human(qr_home):
    assert [i.run_id for i in inbox.open_items(PROJECT)] == [PAUSED_ID]


# ------------------------------------------------------------------ run search (history list + filter)


def test_run_search_filters_awaiting_and_queued_apart(qr_home):
    pending = runsearch.search_runs(PROJECT, status="needs_approval")["runs"]
    assert [r["id"] for r in pending] == [PAUSED_ID]
    queued = runsearch.search_runs(PROJECT, status="approval_queued")["runs"]
    assert [r["id"] for r in queued] == [SECOND_ID, FIRST_ID]
    assert queued[0]["approval_queued"] == "2026-01-08T11:02:00"
    both = runsearch.search_runs(PROJECT, status="needs_approval,approval_queued")["runs"]
    assert len(both) == 3


# ------------------------------------------------------------------ MCP and CLI


def test_mcp_queue_status_separates_queued_resumes(qr_home, monkeypatch):
    monkeypatch.setattr(engine, "pool_status", lambda: {"workers": 2, "busy": 0})
    res = mcp.queue_status()
    assert [r.id for r in res.needs_approval] == [PAUSED_ID]
    assert [(r.id, r.position, r.waits_for) for r in res.queued_resumes] == [
        (FIRST_ID, 1, "loop"),
        (SECOND_ID, 2, "loop"),
    ]
    assert [a.id for a in mcp.list_approvals(PROJECT).approvals] == [PAUSED_ID]


def test_cli_shows_queued_resume_as_approved(qr_home, capsys):
    out = runs.show_run(SECOND_ID, PROJECT)
    assert out is not None
    assert out.splitlines()[0].endswith("approval_queued")
    assert "bob" in out
    from fabrikant import cli

    cli.cmd_runs(type("Args", (), {"runs_cmd": None, "project": PROJECT, "limit": 10})())
    lines = {ln.split()[0]: ln for ln in capsys.readouterr().out.splitlines()}
    assert "approval_queued" in lines[FIRST_ID]
    assert "needs_approval" in lines[PAUSED_ID]
