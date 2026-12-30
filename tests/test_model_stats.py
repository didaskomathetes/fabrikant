"""Tests: run outcome statistics per loop and builder model (#939)."""

from __future__ import annotations

import pytest
from helpers import put_run

from fabrikant import model_stats
from fabrikant.runmodel import FailureKind, Run, RunStatus, Step, StepStatus, Usage
from fabrikant.steprecords import RecordKind

USAGE_A = Usage(provider="opencode", model="m-a", prompt_tokens=10, completion_tokens=5, total_tokens=15, cost_usd=0.5)
USAGE_B = Usage(provider="codex", model="m-b", prompt_tokens=4, completion_tokens=1, total_tokens=5, cost_usd=0.25)


def _agent(usage=USAGE_A, duration=10.0, name="build", status=StepStatus.PASS):
    return Step(name=name, type="agent", status=status, duration_s=duration, usage=usage)


def _run(
    rid,
    *,
    status=RunStatus.PASS,
    kind=None,
    steps=(),
    started="2026-01-01T10:00:00",
    finished="2026-01-01T10:01:00",
    loop="l",
):
    return Run(
        id=rid,
        project="p",
        loop=loop,
        status=status,
        started=started,
        finished=finished,
        failure_kind=kind,
        steps=tuple(steps),
    )


def test_groups_by_loop_and_builder_model_and_ignores_fix_model():
    fix = Step(name="fix", type="agent", status=StepStatus.PASS, usage=USAGE_B, kind=RecordKind.FIX)
    pr = Step(name="review", type="pr_review", status=StepStatus.PASS, extra_records=(fix,))
    runs = [
        _run("1", steps=[_agent(USAGE_A, 10.0), pr]),
        _run("2", steps=[_agent(USAGE_B, 30.0)]),
        _run("3", steps=[_agent(USAGE_A, 20.0)], loop="other"),
        _run("4", steps=[Step(name="test", type="shell", status=StepStatus.PASS)]),  # unattributable
    ]
    rows = model_stats.model_stats(runs, loop="l")
    assert [(r.loop, r.backend, r.model, r.runs) for r in rows] == [
        ("l", "codex", "m-b", 1),
        ("l", "opencode", "m-a", 1),
    ]


def test_prompt_and_rounds_and_failures():
    env = Step(name="ci", type="shell", status=StepStatus.FAIL, failure_kind=FailureKind.ENVIRONMENT)
    bad = Step(name="test", type="shell", status=StepStatus.FAIL, failure_kind=FailureKind.OUTCOME)
    review_extra = Step(name="r2", type="agent", status=StepStatus.PASS, kind=RecordKind.REVIEW_ROUND)
    fix_extra = Step(name="f1", type="agent", status=StepStatus.PASS, kind=RecordKind.FIX)
    pr = Step(name="pr", type="pr_review", status=StepStatus.PASS, extra_records=(review_extra, fix_extra))
    runs = [
        _run("ok", steps=[_agent(USAGE_A, 10.0), pr], finished="2026-01-01T10:02:00"),
        _run(
            "out",
            status=RunStatus.FAIL,
            kind=FailureKind.OUTCOME,
            steps=[_agent(USAGE_A, 20.0), bad],
            finished="2026-01-01T10:03:00",
        ),
        _run("env", status=RunStatus.FAIL, kind=FailureKind.ENVIRONMENT, steps=[_agent(USAGE_A, 30.0), env]),
        _run("trn", status=RunStatus.FAIL, kind=FailureKind.TRANSIENT, steps=[_agent(USAGE_A, 40.0)]),
        _run(
            "unpriced",
            status=RunStatus.FAIL,
            kind=FailureKind.UNKNOWN,
            steps=[_agent(Usage(provider="opencode", model="m-a"))],
        ),
    ]
    row = model_stats.model_stats(runs)[0]
    d = row.as_dict()
    assert d["runs"] == 5 and d["passed"] == 1
    assert d["environment_failures"] == 1 and d["transient_failures"] == 1
    assert d["pass_rate"] == round(1 / 3, 4)
    assert d["failures_by_step"] == {
        "ci": {"environment": 1},
        "run": {"transient": 1, "unknown": 1},
        "test": {"outcome": 1},
    }
    assert d["review_rounds"] == 2 and d["review_rounds_avg"] == 0.4
    assert d["fix_rounds"] == 1 and d["fix_rounds_avg"] == 0.2
    assert d["cost_usd"] == 2.0
    assert d["cost_usd_per_run"] == 0.4
    assert d["cost_usd_per_passed_run"] == 0.5
    assert d["tokens_per_run"] == 12.0
    assert d["tokens_per_passed_run"] == 15.0
    assert d["builder_duration_s"] == {"median": 20.0, "p95": 40.0}
    assert d["run_duration_s"]["median"] == 60.0


def test_duration_edges_and_empty_percentiles():
    assert model_stats.duration_summary([]) == {"median": None, "p95": None}
    row = model_stats.ModelRow("p", "l", "b", "m")
    d = row.as_dict()
    assert d["pass_rate"] is None and d["cost_usd_per_run"] is None and d["tokens_per_passed_run"] is None
    assert d["builder_duration_s"] == {"median": None, "p95": None}
    # 10 values -> p95 nearest rank is the 10th
    values = [float(i) for i in range(10)]
    assert model_stats.duration_summary(values) == {"median": 4.5, "p95": 9.0}
    # invalid durations ignored
    runs = [_run("x", steps=[_agent(USAGE_A, float("inf"))], finished="")]
    got = model_stats.model_stats(runs)[0]
    assert got.builder_durations == [] and got.run_durations == []


def test_review_only_loop_has_no_fix_rounds():
    review = Step(name="pr", type="pr_review", status=StepStatus.PASS)
    run = _run("r", steps=[_agent(USAGE_A), review])
    assert model_stats._review_rounds(run) == 1
    assert model_stats._fix_rounds(run) == 0
    assert model_stats._decisive_step(run) is None


def test_report_filters_since_and_bad_date(runs_dir):
    put_run(
        "p",
        {
            "id": "a",
            "project": "p",
            "loop": "l",
            "status": "pass",
            "started": "2026-01-01T10:00:00Z",
            "steps": [
                {
                    "name": "build",
                    "type": "agent",
                    "status": "pass",
                    "usage": {"provider": "b", "model": "m", "total_tokens": 1, "cost_usd": 0.1},
                }
            ],
        },
    )
    put_run(
        "p",
        {
            "id": "b",
            "project": "p",
            "loop": "l",
            "status": "pass",
            "started": "2026-02-01T10:00:00Z",
            "steps": [
                {
                    "name": "build",
                    "type": "agent",
                    "status": "pass",
                    "usage": {"provider": "b", "model": "m", "total_tokens": 1, "cost_usd": 0.1},
                }
            ],
        },
    )
    assert len(model_stats.model_stats_report("p")["rows"]) == 1
    assert model_stats.model_stats_report("p")["rows"][0]["runs"] == 2
    assert model_stats.model_stats_report("p", since="2026-01-15")["rows"][0]["runs"] == 1
    with pytest.raises(ValueError):
        model_stats.model_stats_report("p", since="nope")


def test_prometheus_model_families():
    row = model_stats.ModelRow("p", "l", "b", "m", runs=2, passed=1)
    row.environment_failures = 1
    row.failures = {"test": {"outcome": 1}}
    row.cost = model_stats.CostTotals(total_tokens=20, cost_usd=1.0)
    row.passed_cost = model_stats.CostTotals(total_tokens=10, cost_usd=0.5)
    fams = {name: (labels, samples) for name, _help, labels, samples in model_stats.prometheus_samples([row])}
    assert fams["fabrikant_model_runs_total"][1] == [(("p", "l", "b", "m"), 2)]
    assert fams["fabrikant_model_failures_total"][0][-2:] == ["step", "failure_kind"]
    assert ("p", "l", "b", "m", "test", "outcome") in dict(fams["fabrikant_model_failures_total"][1])
    # pass_rate is 1/1 = 1.0 (environment excluded)
    assert dict(fams["fabrikant_model_pass_rate"][1])[("p", "l", "b", "m")] == 1.0
    empty = {
        name: samples
        for name, _h, _l, samples in model_stats.prometheus_samples([model_stats.ModelRow("p", "l", "b", "m")])
    }
    assert empty["fabrikant_model_pass_rate"] == []
