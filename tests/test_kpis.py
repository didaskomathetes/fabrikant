"""Tests: Factory-KPIs (`kpis`, Issue #127) — Cycle Time, Judge-Veto, Defect Escape, Prometheus, Store-Backends."""

import pytest
from helpers import put_run

from fabrikant import kpis, metrics
from fabrikant.runmodel import FailureKind, ReviewResult, Run, RunStatus, Step, StepStatus, VerifyCheck
from fabrikant.steprecords import RecordKind

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


def _step(review=None, verify=()):
    return Step(name="s", type="agent", status=StepStatus.PASS, review=review, verify=tuple(verify))


def _run(rid, status=RunStatus.PASS, started="", finished="", steps=(), failure_kind=None, project="p", loop="l"):
    return Run(
        id=rid,
        project=project,
        loop=loop,
        status=status,
        started=started,
        finished=finished,
        steps=tuple(steps),
        failure_kind=failure_kind,
    )


def _fail(rid, started, kind=FailureKind.OUTCOME):
    return _run(rid, RunStatus.FAIL, started, started, failure_kind=kind)


def test_cycle_time_only_for_passed_runs_with_valid_times():
    ok = _run("a", started="2026-01-01T10:00:00+00:00", finished="2026-01-01T10:01:30+00:00")
    assert kpis.cycle_time_s(ok) == 90
    assert kpis.cycle_time_s(_run("b", RunStatus.FAIL, "2026-01-01T10:00:00", "2026-01-01T10:01:00")) is None
    assert kpis.cycle_time_s(_run("c", started="2026-01-01T10:00:00")) is None
    assert kpis.cycle_time_s(_run("d", started="broken", finished="2026-01-01T10:00:00")) is None
    assert kpis.cycle_time_s(_run("e", started="2026-01-01T11:00:00", finished="2026-01-01T10:00:00")) is None


def test_cycle_time_stats_even_and_odd():
    runs = [
        _run(str(i), started="2026-01-01T10:00:00", finished=f"2026-01-01T10:00:{s:02d}")
        for i, s in enumerate([10, 20, 51])
    ]
    ct = kpis.loop_kpis(runs).as_dict()["cycle_time_s"]
    assert ct == {"count": 3, "avg": 27.0, "median": 20.0, "max": 51.0}
    ct = kpis.loop_kpis(runs[:2]).as_dict()["cycle_time_s"]
    assert ct["median"] == 15.0


def test_empty_loop_has_no_rates():
    d = kpis.loop_kpis([]).as_dict()
    assert d["runs"] == 0 and d["judge_veto_rate"] is None and d["defect_escape_rate"] is None
    assert d["cycle_time_s"] == {"count": 0, "avg": None, "median": None, "max": None}


def test_judge_veto_rate():
    veto = _step(review=ReviewResult(verdict="changes_requested"))
    approved = _step(review=ReviewResult(verdict="approved"))
    runs = [_run("1", steps=[veto, approved]), _run("2", steps=[approved]), _run("3", steps=[_step()])]
    t = kpis.loop_kpis(runs)
    assert (t.reviewed_runs, t.vetoed_runs, t.judge_veto_rate) == (2, 1, 0.5)


def test_defect_caught_vs_escaped():
    red = _step(verify=[VerifyCheck(name="t", ok=False)])
    runs = [
        _run("1", RunStatus.FAIL, "2026-01-01T10:00:00", steps=[red]),  # caught (verify red)
        _run("2", started="2026-01-02T10:00:00"),  # accepted
        _fail("3", "2026-01-03T10:00:00"),  # outcome failure after accept → escaped
        _fail("4", "2026-01-04T10:00:00", FailureKind.TRANSIENT),  # not a defect
    ]
    t = kpis.loop_kpis(reversed(runs))  # input order irrelevant
    assert (t.defects_caught, t.defects_escaped, t.defect_escape_rate) == (1, 1, 0.5)


def test_failure_before_any_accept_is_caught_not_escaped():
    t = kpis.loop_kpis([_fail("1", "2026-01-01T10:00:00"), _run("2", started="2026-01-02T10:00:00")])
    assert (t.defects_caught, t.defects_escaped) == (1, 0)


def test_report_groups_by_project_and_loop():
    out = kpis.kpi_report([_run("1", project="a", loop="x"), _run("2", project="a", loop="y"), _run("3", project="b")])
    assert out["projects"]["a"]["runs"] == 2 and sorted(out["projects"]["a"]["loops"]) == ["x", "y"]
    assert out["total"]["runs"] == 3
    assert kpis.kpi_report([]) == {"projects": {}, "total": kpis.KpiTotals().as_dict()}


def test_render_prometheus_skips_undefined_values():
    text = kpis.render_prometheus(
        [_run("1", started="2026-01-01T10:00:00", finished="2026-01-01T10:00:05", loop='a"b')]
    )
    assert "# TYPE fabrikant_kpi_cycle_time_avg_seconds gauge" in text
    assert 'fabrikant_kpi_cycle_time_avg_seconds{project="p",loop="a\\"b"} 5.0' in text
    assert 'fabrikant_kpi_defects_caught{project="p",loop="a\\"b"} 0' in text
    assert "fabrikant_kpi_judge_veto_rate{" not in text  # no review → no sample
    # KPI gauges + profiling families (step/round histograms, rounds, agent sessions/attempts/tokens, model stats).
    assert kpis.render_prometheus([]).count("# HELP") == len(kpis._PROM_GAUGES) + 31


def test_counter_render_unchanged_by_shared_helper():
    c = metrics.Counter("x_total", "h\\elp", ["a"])
    c.inc(2, a="v")
    assert c.render() == '# HELP x_total h\\\\elp\n# TYPE x_total counter\nx_total{a="v"} 2.0'


def _write(runs_dir, rid, project, started, finished, status="pass", failure_kind=None):
    rec = {"id": rid, "project": project, "loop": "l", "status": status, "started": started, "finished": finished}
    if failure_kind:
        rec["failure_kind"] = failure_kind
    put_run(project, rec)


@pytest.fixture
def seeded(store_backend, runs_dir):
    _write(runs_dir, "20260101T000000Z-l", "p", "2026-01-01T10:00:00+00:00", "2026-01-01T10:01:00+00:00")
    _write(runs_dir, "20260102T000000Z-l", "p", "2026-01-02T10:00:00+00:00", "2026-01-02T10:03:00+00:00")
    _write(runs_dir, "20260103T000000Z-l", "p", "2026-01-03T10:00:00+00:00", "", "fail", "outcome")
    _write(runs_dir, "20260102T000001Z-l", "q", "2026-01-02T11:00:00+00:00", "2026-01-02T11:00:10+00:00")
    return runs_dir


def test_kpis_report_from_store(seeded):
    out = kpis.kpis_report()
    assert out["total"]["runs"] == 4 and out["total"]["defects_escaped"] == 1
    assert out["projects"]["p"]["cycle_time_s"]["avg"] == 120.0
    assert kpis.kpis_report("q")["total"]["runs"] == 1
    assert kpis.kpis_report(date_from="2026-01-02", date_to="2026-01-02")["total"]["runs"] == 2


def test_kpis_report_rejects_bad_date(seeded):
    with pytest.raises(ValueError):
        kpis.kpis_report(date_from="yesterday")


def test_prometheus_text_from_store(seeded):
    kpis.reset_prometheus_cache()
    text = kpis.prometheus_text()
    assert 'fabrikant_kpi_defects_escaped{project="p",loop="l"} 1' in text
    assert 'fabrikant_kpi_cycle_time_avg_seconds{project="q",loop="l"} 10.0' in text


def _with_usage(run, cost, tokens=10):
    from dataclasses import replace

    from fabrikant.runmodel import Usage

    step = Step(
        name="a",
        type="agent",
        status=StepStatus.PASS,
        usage=Usage(provider="b", prompt_tokens=tokens, completion_tokens=0, total_tokens=tokens, cost_usd=cost),
    )
    return replace(run, steps=(step,))


def test_runtime_covers_any_status_but_needs_both_timestamps():
    fail = _run("a", RunStatus.FAIL, "2026-01-01T10:00:00", "2026-01-01T10:00:30")
    assert kpis.runtime_s(fail) == 30
    assert kpis.runtime_s(_run("b", started="2026-01-01T10:00:00")) is None
    assert kpis.runtime_s(_run("c", started="broken", finished="2026-01-01T10:00:00")) is None
    assert kpis.runtime_s(_run("d", started="2026-01-01T11:00:00", finished="2026-01-01T10:00:00")) is None


def test_failed_counts_fail_and_error_only():
    statuses = [RunStatus.PASS, RunStatus.FAIL, RunStatus.ERROR, RunStatus.REJECTED, RunStatus.RUNNING]
    t = kpis.loop_kpis([_run(str(i), s, started=f"2026-01-0{i + 1}T10:00:00") for i, s in enumerate(statuses)])
    assert (t.runs, t.passed, t.failed) == (5, 1, 2)


def test_runtime_cost_and_tokens_aggregate_and_merge():
    a = _with_usage(_run("1", started="2026-01-01T10:00:00", finished="2026-01-01T10:01:00"), 0.5, 100)
    b = _with_usage(_run("2", RunStatus.FAIL, "2026-01-02T10:00:00", "2026-01-02T10:03:00"), None, 50)
    out = kpis.kpi_report([a, b, _run("3", project="q")])
    p = out["projects"]["p"]
    assert p["runtime_s"] == {"count": 2, "total": 240, "avg": 120, "max": 180}
    assert p["cost"]["total_tokens"] == 150 and p["cost"]["cost_usd"] == 0.5 and p["cost"]["unpriced_steps"] == 1
    assert out["total"]["cost"]["total_tokens"] == 150 and out["total"]["failed"] == 1
    assert out["projects"]["q"]["runtime_s"]["avg"] is None  # never finished
    assert kpis.loop_kpis([]).as_dict()["cost"]["total_tokens"] == 0


def test_prometheus_exports_ops_gauges():
    run = _with_usage(_run("1", started="2026-01-01T10:00:00", finished="2026-01-01T10:01:00"), 0.25, 7)
    text = kpis.render_prometheus([run])
    assert 'fabrikant_kpi_tokens_total{project="p",loop="l"} 7' in text
    assert 'fabrikant_kpi_cost_usd_total{project="p",loop="l"} 0.25' in text
    assert 'fabrikant_kpi_runtime_seconds_total{project="p",loop="l"} 60' in text
    assert 'fabrikant_kpi_runs_failed{project="p",loop="l"} 0' in text


def test_prometheus_step_duration_and_agent_backend_families():
    from fabrikant.runmodel import Usage

    agent = Usage(model="m1", provider="opencode", prompt_tokens=10, completion_tokens=4, total_tokens=14)
    failed_agent = Usage(model="m2", provider="codex", prompt_tokens=3, completion_tokens=0, total_tokens=3)
    legacy = Usage(prompt_tokens=1, completion_tokens=2, total_tokens=3)  # no provider/model → unknown/""
    steps = [
        Step(name="build", type="agent", status=StepStatus.PASS, duration_s=12.0, usage=agent),
        Step(name="fix", type="agent", status=StepStatus.FAIL, duration_s=2.0, usage=failed_agent),
        Step(name="test", type="shell", status=StepStatus.FAIL, duration_s=3.0),
        Step(name="legacy", type="agent", status=StepStatus.TIMEOUT, usage=legacy),
        Step(name="skip", type="git", status=StepStatus.SKIPPED),  # no duration → no sample
        Step(name="neg", type="shell", status=StepStatus.PASS, duration_s=-1.0),  # invalid → skipped
        Step(name="inf", type="shell", status=StepStatus.PASS, duration_s=float("inf")),  # invalid → skipped
    ]
    text = kpis.render_prometheus([_run("1", steps=steps)])
    # Per-step duration histogram (labels project, loop, step, step_type).
    assert "# TYPE fabrikant_step_duration_seconds histogram" in text
    assert (
        'fabrikant_step_duration_seconds_bucket{project="p",loop="l",step="build",step_type="agent",le="10.0"} 0'
        in text
    )
    assert (
        'fabrikant_step_duration_seconds_bucket{project="p",loop="l",step="build",step_type="agent",le="30.0"} 1'
        in text
    )
    assert (
        'fabrikant_step_duration_seconds_bucket{project="p",loop="l",step="build",step_type="agent",le="+Inf"} 1'
        in text
    )
    assert 'fabrikant_step_duration_seconds_sum{project="p",loop="l",step="test",step_type="shell"} 3.0' in text
    assert 'fabrikant_step_duration_seconds_count{project="p",loop="l",step="fix",step_type="agent"} 1' in text
    assert 'step="skip"' not in text and 'step="neg"' not in text and 'step="inf"' not in text
    # Agent backend sessions/attempts/tokens per backend+model.
    assert (
        'fabrikant_agent_sessions_total{project="p",loop="l",backend="opencode",model="m1",result="passed"} 1' in text
    )
    assert 'fabrikant_agent_sessions_total{project="p",loop="l",backend="codex",model="m2",result="failed"} 1' in text
    assert 'fabrikant_agent_sessions_total{project="p",loop="l",backend="unknown",model="",result="failed"} 1' in text
    assert 'fabrikant_agent_attempts_total{project="p",loop="l",backend="opencode",model="m1"} 1' in text
    assert 'fabrikant_agent_tokens_total{project="p",loop="l",backend="opencode",model="m1",direction="in"} 10' in text
    assert 'fabrikant_agent_tokens_total{project="p",loop="l",backend="opencode",model="m1",direction="out"} 4' in text
    assert 'fabrikant_agent_tokens_total{project="p",loop="l",backend="unknown",model="",direction="out"} 2' in text
    # Shell step without usage appears in no backend family.
    assert 'backend="shell"' not in text


def test_prometheus_text_is_cached_within_ttl(monkeypatch):
    calls = []
    monkeypatch.setattr(kpis, "runs_in_range", lambda *a: calls.append(a) or [])
    kpis.reset_prometheus_cache()
    kpis.prometheus_text()
    kpis.prometheus_text()
    assert len(calls) == 1
    monkeypatch.setattr(kpis, "PROMETHEUS_CACHE_TTL_S", 0.0)
    kpis.prometheus_text()
    assert len(calls) == 2
    kpis.reset_prometheus_cache()


def _extra(name, type="agent", duration=None, status=StepStatus.PASS, kind=None):
    return Step(name=name, type=type, status=status, duration_s=duration, kind=kind)


def test_gate_fix_rounds_reported_per_step_and_loop_without_summary_parsing():
    gate = Step(
        name="test",
        type="shell",
        status=StepStatus.FAIL,
        duration_s=5.0,
        summary="FAIL: invisible summary (round 99)",
        extra_records=(
            _extra("test · fix 1", duration=4.0, kind=RecordKind.FIX),
            _extra("test · retry 1", type="shell", duration=1.0, kind=RecordKind.RETRY),
            _extra("test · fix 2", duration=6.0, kind=RecordKind.FIX),
            _extra("test · retry 2", type="shell", duration=1.0, kind=RecordKind.RETRY),
        ),
    )
    plain = Step(name="lint", type="shell", status=StepStatus.PASS, summary="needed 5 rounds")
    out = kpis.kpi_report([_run("1", RunStatus.PASS, "2026-01-01T10:00:00", "2026-01-01T10:01:00", [gate, plain])])
    loop = out["projects"]["p"]["loops"]["l"]
    assert loop["rounds"] == 2 and loop["rounds_by_step"] == {"test": 2}
    assert loop["round_duration_s"] == {"count": 2, "total": 10.0, "avg": 5.0, "max": 6.0}
    assert loop["round_duration_s_by_step"]["test"]["count"] == 2
    assert out["total"]["rounds"] == 2


def test_pr_review_rounds_from_extra_records_only():
    review = Step(
        name="review",
        type="pr_review",
        status=StepStatus.FAIL,
        summary="approved (round 3)",
        extra_records=(
            _extra("review · fix 1", duration=3.0, kind=RecordKind.FIX),
            _extra("review · round 2", duration=1.0, kind=RecordKind.REVIEW_ROUND),
            _extra("review · fix 2", duration=5.0, kind=RecordKind.FIX),
            _extra("review · check 1", type="shell", duration=0.5, kind=RecordKind.CHECK),
        ),
    )
    review_only = Step(
        name="review2",
        type="pr_review",
        status=StepStatus.PASS,
        extra_records=(_extra("review2 · round 2", duration=2.0, kind=RecordKind.REVIEW_ROUND),),
    )
    out = kpis.kpi_report([_run("1", RunStatus.FAIL, steps=[review, review_only])])
    loop = out["projects"]["p"]["loops"]["l"]
    assert loop["rounds"] == 2 and loop["rounds_by_step"] == {"review": 2}
    assert loop["round_duration_s"]["total"] == 8.0


@pytest.mark.parametrize(
    ("step_name", "step_type", "extra_records", "expected"),
    [
        pytest.param(
            "review",
            "pr_review",
            (
                _extra("review · Fix 1", duration=float("nan")),  # German name without kind: not a round
                _extra("review · fix 2", duration=-1.0),  # English name without kind: not a round
                _extra("arbitrary name", duration=float("nan"), kind=RecordKind.FIX),  # invalid duration omitted
                _extra("arbitrary name", duration=-1.0, kind=RecordKind.FIX),  # negative duration omitted
                _extra("arbitrary name", duration=2.0, kind=RecordKind.FIX),
                _extra("review · round 3", duration=4.0, kind=RecordKind.REVIEW_ROUND),
                _extra("review · check 1", type="shell", duration=0.5, kind=RecordKind.CHECK),
            ),
            (3, [2.0]),
            id="kind-only-ignores-invalid-durations-and-other-kinds",
        ),
        pytest.param(
            "review",
            "pr_review",
            (
                _extra("renamed later", duration=2.0, kind=RecordKind.FIX),
                _extra("also renamed", duration=1.0, kind=RecordKind.REVIEW_ROUND),
            ),
            (1, [2.0]),
            id="stable-kind-independent-of-names",
        ),
        pytest.param(
            "review",
            "pr_review",
            (
                _extra("review · fix 1", duration=1.5),
                _extra("review · Fix 1", duration=2.5),
                _extra("review · round 2", duration=3.0),
                _extra("review · check 1", type="shell", duration=0.5),
            ),
            (0, []),
            id="missing-kind-not-counted-for-english-or-german-names",
        ),
        pytest.param(
            "test",
            "shell",
            (
                _extra("custom repair", duration=None, kind=RecordKind.FIX),
                _extra("retry", type="shell", duration=1.0, kind=RecordKind.RETRY),
            ),
            (1, []),
            id="shell-gate-fix-and-retry-by-kind",
        ),
    ],
)
def test_rounds_count_by_kind_only(step_name, step_type, extra_records, expected):
    """Only agent records with kind fix count; names, other kinds and invalid durations do not matter."""
    step = Step(name=step_name, type=step_type, status=StepStatus.PASS, extra_records=extra_records)
    assert kpis.step_rounds(step) == expected
    assert kpis.loop_kpis([_run("1", steps=[step])]).rounds == expected[0]
    merged = kpis.KpiTotals()
    merged.merge(kpis.loop_kpis([_run("1", steps=[step])]))
    merged.merge(kpis.loop_kpis([_run("2", steps=[step])]))
    assert merged.rounds == expected[0] * 2
    assert merged.rounds_by_step == ({step_name: expected[0] * 2} if expected[0] else {})
    assert merged.round_durations_by_step.get(step_name, []) == expected[1] * 2


def test_prometheus_rounds_and_duration_series():
    gate = Step(
        name="test",
        type="shell",
        status=StepStatus.FAIL,
        extra_records=(
            _extra("test · fix 1", duration=4.0, kind=RecordKind.FIX),
            _extra("test · retry 1", type="shell", duration=1.0, kind=RecordKind.RETRY),
            _extra("test · fix 2", duration=6.0, kind=RecordKind.FIX),
        ),
    )
    text = kpis.render_prometheus([_run("1", steps=[gate])])
    assert (
        "# HELP fabrikant_step_round_duration_seconds Duration of fix sessions in seconds (gate re-run excluded)"
        in text
    )
    assert 'fabrikant_kpi_rounds_total{project="p",loop="l"} 2' in text
    assert 'fabrikant_step_rounds_total{project="p",loop="l",step="test"} 2' in text
    assert 'fabrikant_step_round_duration_seconds_count{project="p",loop="l",step="test"} 2' in text
    assert 'fabrikant_step_round_duration_seconds_sum{project="p",loop="l",step="test"} 10.0' in text
    # Steps without fix rounds emit no per-step rounds series.
    other = kpis.render_prometheus([_run("1", steps=[Step(name="test", type="shell", status=StepStatus.PASS)])])
    assert "fabrikant_step_rounds_total{" not in other
