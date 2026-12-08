"""Chart data of the dashboard view (``dashboard``, ``GET /api/kpis/dashboard``)."""

import json
import urllib.error
import urllib.request

import pytest
from helpers import put_run

from fabrikant import dashboard
from fabrikant.decisions import model, store
from fabrikant.decisions.model import DecisionRequest
from fabrikant.runmodel import (
    Approval,
    ApprovalReason,
    ApprovalStatus,
    DecisionStatus,
    FailureKind,
    Run,
    RunStatus,
    Step,
    StepStatus,
    Usage,
)


def _run(rid, status=RunStatus.PASS, started="2026-01-02T10:00:00+00:00", **kw):
    return Run(id=rid, project=kw.pop("project", "p"), loop=kw.pop("loop", "l"), status=status, started=started, **kw)


def _git(summary, status=StepStatus.PASS, type="git"):
    return Step(name="ship", type=type, status=status, summary=summary)


def _request(status, kind="step_run", at="2026-01-02T10:00:00.000000Z"):
    return DecisionRequest(
        id=model.new_request_id(),
        kind=kind,
        source="run:r",
        subject={},
        requested_by="run:r",
        requested_at=at,
        status=status,
        project="p",
    )


def _gate(status, request=""):
    return Approval(status=status, reason=ApprovalReason.STEP, decision_request=request)


@pytest.mark.parametrize(
    ("step", "shipped"),
    [
        (_git("commit, push feature/x"), 1),
        (_git("fetch, branch x, commit, push x via API (1 Commit(s), signiert, abc)"), 1),
        (_git("commit (no-op: nothing to commit), push x"), 0),
        (_git("commit"), 0),
        (_git("push x"), 0),
        (_git("commit, push x", StepStatus.FAIL), 0),
        (_git("commit, push x", type="shell"), 0),
    ],
)
def test_only_committed_and_pushed_git_steps_ship(step, shipped):
    assert dashboard.shipped_commits(_run("r", steps=(step,))) == shipped


def test_daily_series_fills_gaps_and_sums_per_bucket():
    usage = Usage(total_tokens=5, cost_usd=0.5)
    runs = [
        _run("a", steps=(Step(name="s", type="agent", status=StepStatus.PASS, usage=usage), _git("commit, push x"))),
        _run("b", RunStatus.NEEDS_APPROVAL),
        _run("c", RunStatus.ERROR, "2026-01-04T10:00:00+00:00"),
        _run("undated", started=""),
    ]
    granularity, buckets = dashboard.time_series(runs)
    assert granularity == dashboard.DAY
    assert [b.start for b in buckets] == ["2026-01-02", "2026-01-03", "2026-01-04"]
    first = buckets[0].as_dict()
    assert (first["passed"], first["open"], first["shipped_commits"], first["cost"]["cost_usd"]) == (1, 1, 1, 0.5)
    assert buckets[1].as_dict()["passed"] == 0 and buckets[2].error == 1


def test_long_ranges_are_bucketed_by_month_over_the_whole_filter():
    granularity, buckets = dashboard.time_series([_run("a")], "2025-11-15", "2026-02-01")
    assert granularity == dashboard.MONTH
    assert [(b.start, b.passed) for b in buckets] == [("2025-11", 0), ("2025-12", 0), ("2026-01", 1), ("2026-02", 0)]


def test_series_without_runs_or_range_is_empty():
    assert dashboard.time_series([]) == (dashboard.DAY, [])


def test_approvals_count_requests_and_gates_without_a_request():
    requests = [
        _request(DecisionStatus.APPROVED),
        _request(DecisionStatus.APPLIED),
        _request(DecisionStatus.FAILED),
        _request(DecisionStatus.REJECTED),
        _request(DecisionStatus.PENDING),
        _request(DecisionStatus.WITHDRAWN),
        _request(DecisionStatus.APPLIED, kind="human_input"),
    ]
    runs = [
        _run("a", approval=_gate(ApprovalStatus.APPROVED)),
        _run("b", approval=_gate(ApprovalStatus.REJECTED)),
        _run("c", approval=_gate(ApprovalStatus.PENDING)),
        _run("d", approval=_gate(ApprovalStatus.APPROVED, request="dr_x")),  # counted by its request
    ]
    assert dashboard.approvals(runs, requests).as_dict() == {"approved": 4, "rejected": 2, "pending": 2, "rate": 0.6667}
    assert dashboard.approvals(runs, None).approved == 2  # no decision store: every gate counts
    assert dashboard.approvals([], []).rate is None


def test_data_has_statuses_failure_classes_and_loop_rows():
    runs = [
        _run("a", steps=(_git("commit, push x"),)),
        _run("b", RunStatus.FAIL, loop="m", failure_kind=FailureKind.OUTCOME),
        _run("c", RunStatus.ERROR, loop="m"),
        _run("d", RunStatus.REJECTED, project="q"),
    ]
    data = dashboard.dashboard_data(runs, [_request(DecisionStatus.APPLIED, kind="git_push")])
    assert data["statuses"] == {"passed": 1, "failed": 1, "error": 1, "rejected": 1, "open": 0}
    assert data["failure_kinds"] == {"outcome": 1, "unknown": 1}
    assert data["shipped_commits"] == 2  # one git step and one applied push request
    assert [(r["project"], r["loop"], r["runs"], r["shipped_commits"]) for r in data["loops"]] == [
        ("p", "l", 1, 1),
        ("p", "m", 2, 0),
        ("q", "l", 1, 0),
    ]


def test_decision_requests_are_filtered_by_the_period():
    ds = store.decision_store()
    for day in ("01", "02", "03"):
        ds.insert(_request(DecisionStatus.PENDING, at=f"2026-01-{day}T10:00:00.000000Z"))
    found = dashboard.decision_requests(None, "2026-01-02", "2026-01-02")
    assert found is not None and [r.requested_at[:10] for r in found] == ["2026-01-02"]
    assert len(dashboard.decision_requests("p", "", "") or []) == 3


@pytest.mark.run_stores("json")
def test_json_store_has_no_decision_requests():
    assert dashboard.decision_requests(None, "", "") is None


def test_api_serves_the_filtered_report_and_rejects_a_bad_date(live_server):
    put_run("p", {"id": "a", "project": "p", "loop": "l", "status": "pass", "started": "2026-01-02T10:00:00Z"})
    url = live_server()
    with urllib.request.urlopen(f"{url}/api/kpis/dashboard?project=p&from=2026-01-01&to=2026-01-03") as response:
        data = json.load(response)
    assert data["total"]["runs"] == 1 and len(data["series"]) == 3
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(f"{url}/api/kpis/dashboard?from=yesterday")
    assert error.value.code == 400
