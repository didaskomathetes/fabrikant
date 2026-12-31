"""Self-improve loop helpers (#684): read-only export and validated publish."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
import yaml
from helpers import put_run

from fabrikant import config, self_improve
from fabrikant.runmodel import Step, StepStatus, Usage
from fabrikant.runstore import sql_store


def _seed(project: str = "p", run_id: str = "r1", **extra):
    record = {
        "id": run_id,
        "status": "pass",
        "loop": "develop",
        "started": "2026-01-01T10:00:00+00:00",
        "finished": "2026-01-01T10:01:00+00:00",
        "steps": [
            {
                "name": "test",
                "type": "shell",
                "status": "pass",
                "duration_s": 30,
                "usage": {
                    "model": "m1",
                    "provider": "b1",
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                    "cost_usd": 0.5,
                },
            }
        ],
        **extra,
    }
    return put_run(project, record)


def _events(run_id: str, *stamps: str):
    log = sql_store().session_log
    for i, ts in enumerate(stamps, start=1):
        log.event(run_id, i, ts, "step_start" if i == 1 else "step_done", "test", "shell", "pass", "{}")


def test_export_writes_files_aggregates_and_never_env(tmp_path, monkeypatch):
    monkeypatch.setenv("SELF_IMPROVE_TEST_SECRET", "super-secret-value")
    _seed("p", "r1")
    _seed(
        "p",
        "r2",
        loop="review",
        status="fail",
        finished="2026-01-01T10:02:00+00:00",
        failure_kind="outcome",
        started="2026-01-01T10:01:00+00:00",
    )
    _seed("p", "r3", status="running", finished="", started="2026-01-01T12:00:00+00:00")
    _events("r1", "2026-01-01T10:00:00+00:00", "2026-01-01T10:00:40+00:00")
    out = tmp_path / "export"
    private = tmp_path / "private"
    manifest = self_improve.export_project(
        "p",
        out,
        runs_limit=2,
        now=datetime(2026, 1, 1, 12, 0, 10, tzinfo=UTC),
        data_dir=tmp_path / "data",
        private_dir=private,
    )
    assert manifest["runs"] == 2 and manifest["running"] == 1
    for name in self_improve.EXPORT_FILES:
        assert (out / name).is_file()
        assert "super-secret-value" not in (out / name).read_text()
    runs = json.loads((out / self_improve.EXPORT_RUNS).read_text())
    assert [r["id"] for r in runs["runs"]] == ["r3", "r2"]
    trusted = json.loads((private / self_improve.EXPORT_RUNS).read_text())
    assert trusted["project"] == "p" and [r["id"] for r in trusted["runs"]] == ["r3", "r2"]
    assert "super-secret-value" not in (private / self_improve.EXPORT_RUNS).read_text()
    assert runs["runs"][0]["steps"][0]["tokens"] == 15
    running = json.loads((out / self_improve.EXPORT_RUNNING).read_text())
    assert running["runs"][0]["id"] == "r3"
    assert running["runs"][0]["seconds_since_last_event"] == 10.0
    aggs = json.loads((out / self_improve.EXPORT_AGGREGATES).read_text())
    assert aggs["loops"]["develop"]["count"] == 1
    assert aggs["steps"]["test"]["cost_usd"] == 1.0
    assert aggs["models"]["m1"]["tokens"] == 30
    from fabrikant import kpis

    assert 'project="p"' in (out / self_improve.EXPORT_PROMETHEUS).read_text()
    assert kpis.kpi_report([])["total"]["runs"] == 0


def test_export_private_run_ids_follow_the_worktree_layout(tmp_path):
    _seed("p", "r1")
    session = tmp_path / config.HARNESS_DIR / "self-improve"
    out = session / "export"
    self_improve.export_project("p", out, data_dir=tmp_path / "data")
    trusted = tmp_path / config.HARNESS_PRIVATE_DIR / "self-improve" / self_improve.EXPORT_RUNS
    assert json.loads(trusted.read_text())["runs"] == [{"id": "r1"}]
    suggestions = session / "suggestions.json"
    suggestions.write_text(json.dumps({"suggestions": [_suggestion()]}))
    result = self_improve.publish_suggestions("p", "r1", suggestions, out_dir=tmp_path / "out")
    assert [s["id"] for s in result["suggestions"]] == ["s1"]


def test_longest_event_gap_and_without_events():
    _seed("p", "r1")
    _events("r1", "2026-01-01T10:00:00+00:00", "2026-01-01T10:00:40+00:00", "2026-01-01T10:01:00+00:00")
    assert self_improve.longest_event_gap("r1") == 40.0
    assert self_improve.longest_event_gap("missing") is None


def test_export_rejects_non_positive_limit(tmp_path):
    with pytest.raises(self_improve.SelfImproveError):
        self_improve.export_project("p", tmp_path, runs_limit=0)


def test_followups_reads_previous_files(tmp_path):
    target = tmp_path / "self-improve"
    target.mkdir()
    (target / "old.suggestions.json").write_text(json.dumps({"project": "p", "suggestions": []}))
    (target / "bad.suggestions.json").write_text("not json")
    found = self_improve._followups(target, 5, "p")
    assert any(item["file"] == "old.suggestions.json" for item in found)


def test_followups_are_scoped_to_project_and_limit_after_filter(tmp_path):
    target = tmp_path / "self-improve"
    target.mkdir()
    (target / "20260101T000000Z-a1.suggestions.json").write_text(json.dumps({"project": "a", "suggestions": []}))
    (target / "20260101T000001Z-a2.suggestions.json").write_text(json.dumps({"project": "a", "suggestions": []}))
    (target / "20260101T000002Z-b1.suggestions.json").write_text(json.dumps({"project": "b", "suggestions": []}))
    (target / "20260101T000003Z-b2.suggestions.json").write_text(json.dumps({"project": "b", "suggestions": []}))
    assert [item["file"] for item in self_improve._followups(target, 1, "a")] == [
        "20260101T000001Z-a2.suggestions.json"
    ]
    assert [item["file"] for item in self_improve._followups(target, 5, "a")] == [
        "20260101T000001Z-a2.suggestions.json",
        "20260101T000000Z-a1.suggestions.json",
    ]


def _suggestion(**extra):
    base = {
        "id": "s1",
        "kind": "spec",
        "title": "Tune timeout",
        "hypothesis": "higher timeout avoids transient fails",
        "evidence": [{"run_id": "r1", "fact": "timed out"}],
        "change": {"target": "spec.yaml", "proposal": "raise timeout"},
        "metric": "fail rate",
        "baseline": "10%",
        "expected": "5%",
        "falsified_if": "fail rate unchanged",
        "check_after": "20 runs",
        "confidence": "medium",
        "risk": "low",
    }
    return {**base, **extra}


def _export(tmp_path):
    out = tmp_path / "export"
    out.mkdir()
    (out / "runs.json").write_text(json.dumps({"runs": [{"id": "r1"}]}))
    return out


def test_publish_drops_invalid_and_unknown_run_keeps_valid(tmp_path):
    export = _export(tmp_path)
    payload = {
        "followups": [
            {"id": "old", "verdict": "confirmed", "evidence": "still true"},
            {"id": "bad", "verdict": "nope", "evidence": "x"},
        ],
        "suggestions": [
            _suggestion(),
            _suggestion(id="missing-fields", metric=""),
            _suggestion(id="unknown-run", evidence=[{"run_id": "r999", "fact": "x"}]),
            _suggestion(id="bad-kind", kind="nope"),
            _suggestion(id="s2"),
            _suggestion(id="s3"),
            _suggestion(id="s4"),
        ],
    }
    path = tmp_path / "suggestions.json"
    path.write_text(json.dumps(payload))
    result = self_improve.publish_suggestions("p", "r1", path, export, out_dir=tmp_path / "out")
    assert [s["id"] for s in result["suggestions"]] == ["s1", "s2", "s3"]
    assert [f["id"] for f in result["followups"]] == ["old"]
    assert result["project"] == "p" and result["run_id"] == "r1"
    assert "3/7" in result["summary"]
    assert (tmp_path / "out" / "r1.suggestions.json").is_file()
    published = json.loads((tmp_path / "out" / "r1.suggestions.json").read_text())
    assert published["project"] == "p" and published["run_id"] == "r1"
    md = (tmp_path / "out" / "r1.suggestions.md").read_text()
    assert "Follow-up verdicts" in md and "Tune timeout" in md


def test_publish_ignores_tampered_public_export_run_ids(tmp_path):
    export = _export(tmp_path)
    (export / "runs.json").write_text(json.dumps({"runs": [{"id": "r1"}, {"id": "r999"}]}))
    trusted = tmp_path / "private"
    trusted.mkdir()
    (trusted / "runs.json").write_text(json.dumps({"runs": [{"id": "r1"}]}))
    payload = {"suggestions": [_suggestion(id="invented", evidence=[{"run_id": "r999", "fact": "x"}])]}
    path = tmp_path / "s.json"
    path.write_text(json.dumps(payload))
    result = self_improve.publish_suggestions("p", "r1", path, trusted, out_dir=tmp_path / "out")
    assert result["suggestions"] == []


def test_publish_and_followups_are_scoped_to_project(tmp_path):
    out = tmp_path / "out"
    private = tmp_path / "private"
    private.mkdir()
    (private / "runs.json").write_text(json.dumps({"runs": [{"id": "r1"}]}))
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"suggestions": [_suggestion()]}))
    self_improve.publish_suggestions("a", "20260101T000001Z-a1", path, private, out_dir=out)
    self_improve.publish_suggestions("b", "20260101T000002Z-b1", path, private, out_dir=out)
    self_improve.publish_suggestions("a", "20260101T000000Z-a0", path, private, out_dir=out)
    found_a = self_improve._followups(out, 1, "a")
    found_b = self_improve._followups(out, 1, "b")
    assert [item["file"] for item in found_a] == ["20260101T000001Z-a1.suggestions.json"]
    assert [item["file"] for item in found_b] == ["20260101T000002Z-b1.suggestions.json"]
    assert found_a[0]["data"]["project"] == "a" and found_b[0]["data"]["project"] == "b"


def test_publish_errors(tmp_path):
    export = _export(tmp_path)
    path = tmp_path / "s.json"
    with pytest.raises(self_improve.SelfImproveError):
        self_improve.publish_suggestions("p", "bad/id", path, export)
    with pytest.raises(self_improve.SelfImproveError):
        self_improve.publish_suggestions("p", "r1", path, export)
    path.write_text("[]")
    with pytest.raises(self_improve.SelfImproveError):
        self_improve.publish_suggestions("p", "r1", path, export)
    path.write_text("{}")
    with pytest.raises(self_improve.SelfImproveError):
        self_improve.publish_suggestions("p", "r1", path, tmp_path / "missing-export")


def test_publish_empty_and_source_evidence(tmp_path):
    export = _export(tmp_path)
    payload = {"suggestions": [_suggestion(evidence=[{"source": "memories.json", "fact": "f"}])]}
    path = tmp_path / "s.json"
    path.write_text(json.dumps(payload))
    result = self_improve.publish_suggestions("p", "r1", path, export, out_dir=tmp_path / "out")
    assert len(result["suggestions"]) == 1
    path.write_text(json.dumps({"suggestions": []}))
    result = self_improve.publish_suggestions("p", "r1", path, export, out_dir=tmp_path / "out")
    assert result["suggestions"] == [] and "No suggestions" in (tmp_path / "out" / "r1.suggestions.md").read_text()


def test_project_info_and_memories(tmp_path, monkeypatch):
    info = self_improve._project_info("unknown-project")
    assert info["project"] == "unknown-project"
    monkeypatch.setattr(self_improve, "memory_store", lambda: (_ for _ in ()).throw(RuntimeError("no db")))
    with pytest.raises(self_improve.SelfImproveError):
        self_improve._active_memories("p")


def test_template_uses_server_python_and_exports_fabrikant_home():
    path = config.PACKAGE_DIR / "templates" / "self-improve.loop.yaml"
    steps = {step["name"]: step for step in yaml.safe_load(path.read_text())["loop"]["steps"]}
    for name in ("export", "publish"):
        step = steps[name]
        assert '"{fabrikant_python}"' in step["cmd"]
        assert "python3" not in step["cmd"]
        assert step["env"] == {"FABRIKANT_HOME": "{fabrikant_home}"}


def test_percentile_edge_cases():
    assert self_improve._percentile([], 0.5) is None
    assert self_improve._percentile([4], 0.9) == 4.0
    assert self_improve._percentile([1, 2], 0.5) == 1.5
    assert self_improve._present([1]) and self_improve._present(3) and not self_improve._present(True)
    assert not self_improve._present("  ") and self_improve._present("x")


def test_project_info_with_spec_and_running_events(tmp_path, monkeypatch):
    spec = tmp_path / "p.fabrikant.yaml"
    spec.write_text("name: p\n")
    prompt = tmp_path / "p.md"
    prompt.write_text("hello")
    monkeypatch.setattr(self_improve, "spec_path", lambda _p: spec)
    monkeypatch.setattr(
        self_improve, "load_projects", lambda: {"p": {"loops": {"l": {"steps": [{"prompt_file": "p.md"}]}}}}
    )
    monkeypatch.setattr(self_improve, "resolve_relative", lambda raw, _spec: tmp_path / raw)
    info = self_improve._project_info("p")
    assert info["spec"] == {"name": "p.fabrikant.yaml", "size": spec.stat().st_size}
    assert info["prompts"] == [{"name": "p.md", "size": 5}]
    _seed("p", "r1", status="running", finished="")
    _events("r1", "2026-01-01T10:00:00+00:00")
    entry = self_improve._running_entry(self_improve.STORE.get("r1", "p"), datetime(2026, 1, 1, 10, 0, 30, tzinfo=UTC))
    assert entry["step"] == "test" and entry["seconds_in_step"] == 30.0

    class FakeVersion:
        memory_id = "mem_1"
        version = 1
        content_hash = "h"
        content = type(
            "C", (), {"kind": "fact", "title": "t", "body": "b", "scopes": (), "tags": (), "valid_until": None}
        )()

    monkeypatch.setattr(
        self_improve, "memory_store", lambda: type("S", (), {"active": lambda self, _p: [FakeVersion()]})()
    )
    assert self_improve._active_memories("p")[0]["memory_id"] == "mem_1"


def test_export_includes_extra_records_and_aggregates_without_double_count(tmp_path):
    _seed(
        "p",
        "r-extras",
        steps=[
            {
                "name": "review",
                "type": "pr_review",
                "status": "fail",
                "duration_s": 95,
                "usage": {
                    "model": "base-model",
                    "provider": "b1",
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                    "cost_usd": 0.5,
                },
                "extra_records": [
                    {
                        "name": "review · fix 1",
                        "type": "agent",
                        "status": "pass",
                        "duration_s": 100,
                        "usage": {
                            "model": "fix-model",
                            "prompt_tokens": 6,
                            "completion_tokens": 4,
                            "total_tokens": 10,
                            "cost_usd": 0.25,
                        },
                    },
                    {
                        "name": "review · check 1",
                        "type": "shell",
                        "status": "fail",
                        "failure_kind": "outcome",
                        "duration_s": 2,
                        "usage": {"model": "check-model", "total_tokens": 4, "cost_usd": 0.1},
                    },
                    {
                        "name": "review · check 7",
                        "type": "shell",
                        "status": "pass",
                        "duration_s": 3,
                        "usage": {"model": "check-model", "total_tokens": 6, "cost_usd": 0.2},
                    },
                ],
            },
            {
                "name": "build",
                "type": "shell",
                "status": "pass",
                "duration_s": 5,
            },
            {
                "name": "orphan",
                "type": "agent",
                "status": "pass",
                "duration_s": 1,
                "extra_records": [
                    {
                        "name": "orphan · round",
                        "type": "agent",
                        "status": "pass",
                        "duration_s": 4,
                        "usage": {"model": "extra-only", "total_tokens": 2},
                    }
                ],
            },
        ],
    )
    out = tmp_path / "export"
    self_improve.export_project("p", out, data_dir=tmp_path / "data", private_dir=tmp_path / "private")
    runs = json.loads((out / self_improve.EXPORT_RUNS).read_text())["runs"]
    steps = {s["name"]: s for s in runs[0]["steps"]}
    review = steps["review"]
    assert review["tokens"] == 15 and review["cost_usd"] == 0.5
    extras = review["extra_records"]
    assert [e["name"] for e in extras] == ["review · fix 1", "review · check 1", "review · check 7"]
    assert set(extras[0]) == {
        "name",
        "type",
        "status",
        "duration_s",
        "failure_kind",
        "tokens",
        "cost_usd",
    }
    assert extras[0]["tokens"] == 10 and extras[0]["cost_usd"] == 0.25
    assert extras[1]["status"] == "fail" and extras[1]["failure_kind"] == "outcome"
    assert extras[1]["duration_s"] == 2
    assert "extra_records" not in steps["build"]
    assert steps["build"]["tokens"] == 0 and steps["build"]["cost_usd"] is None
    # A base record without usage reports no base tokens even when its extras carry usage.
    assert steps["orphan"]["tokens"] == 0 and steps["orphan"]["cost_usd"] is None
    assert steps["orphan"]["extra_records"][0]["tokens"] == 2

    aggs = json.loads((out / self_improve.EXPORT_AGGREGATES).read_text())
    assert aggs["steps"]["review"]["tokens"] == 15
    assert aggs["steps"]["review"]["cost_usd"] == 0.5
    assert aggs["steps"]["review · fix"]["tokens"] == 10
    check = aggs["steps"]["review · check"]
    assert check["count"] == 2 and check["failed"] == 1 and check["tokens"] == 10
    assert check["failure_kinds"] == {"outcome": 1}
    assert check["duration_s"]["max"] == 3.0
    assert "review · check 1" not in aggs["steps"] and "review · check 7" not in aggs["steps"]
    assert aggs["steps"]["orphan"]["tokens"] == 0
    assert aggs["steps"]["orphan · round"]["tokens"] == 2
    assert sum(entry["tokens"] for entry in aggs["steps"].values()) == 37
    assert aggs["loops"]["develop"]["tokens"] == 37
    assert aggs["models"]["base-model"]["tokens"] == 15
    assert aggs["models"]["fix-model"]["tokens"] == 10
    assert aggs["models"]["check-model"]["tokens"] == 10
    assert aggs["models"]["extra-only"]["count"] == 1
    assert sum(entry["tokens"] for entry in aggs["models"].values()) == 37


def test_base_usage_edge_cases():
    assert self_improve._extra_group_name("review · check 12") == "review · check"
    assert self_improve._extra_group_name("review · check") == "review · check"
    base = Step(name="x", type="shell", status=StepStatus.PASS)
    assert self_improve._base_usage(base) == (0, None, False)
    shared = Usage(total_tokens=5, cost_usd=None)
    extra = Step(
        name="x · check 1",
        type="shell",
        status=StepStatus.PASS,
        usage=shared,
    )
    with_extra = Step(
        name="x",
        type="shell",
        status=StepStatus.PASS,
        usage=shared,
        extra_records=(extra,),
    )
    assert self_improve._base_usage(with_extra) == (0, None, False)
    priced = Usage(total_tokens=9, cost_usd=0.7)
    priced_extra = Step(
        name="x · check 1", type="shell", status=StepStatus.PASS, usage=Usage(total_tokens=4, cost_usd=0.2)
    )
    with_cost = Step(name="x", type="shell", status=StepStatus.PASS, usage=priced, extra_records=(priced_extra,))
    assert self_improve._base_usage(with_cost) == (5, 0.5, True)
    priced_extra = Step(
        name="x · fix 1", type="agent", status=StepStatus.PASS, usage=Usage(total_tokens=4, cost_usd=0.25)
    )
    unknown_base = Step(
        name="x",
        type="pr_review",
        status=StepStatus.PASS,
        usage=Usage(total_tokens=19, cost_usd=0.25),
        extra_records=(priced_extra,),
    )
    assert self_improve._base_usage(unknown_base) == (15, None, True)


def test_unknown_base_cost_stays_none_with_priced_extra(tmp_path):
    _seed(
        "p",
        "r-unknown-cost",
        steps=[
            {
                "name": "review",
                "type": "pr_review",
                "status": "fail",
                "failure_kind": "outcome",
                "duration_s": 95,
                "usage": {"model": "opencode", "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                "extra_records": [
                    {
                        "name": "review · fix 1",
                        "type": "agent",
                        "status": "pass",
                        "duration_s": 100,
                        "usage": {
                            "model": "claude",
                            "prompt_tokens": 2,
                            "completion_tokens": 3,
                            "total_tokens": 5,
                            "cost_usd": 0.25,
                        },
                    }
                ],
            }
        ],
    )
    out = tmp_path / "export"
    self_improve.export_project("p", out, data_dir=tmp_path / "data", private_dir=tmp_path / "private")
    runs = json.loads((out / self_improve.EXPORT_RUNS).read_text())["runs"]
    review = runs[0]["steps"][0]
    assert review["tokens"] == 15 and review["cost_usd"] is None
    assert review["extra_records"][0]["tokens"] == 5
    assert review["extra_records"][0]["cost_usd"] == 0.25
    checked = self_improve.STORE.get("r-unknown-cost", "p").steps[0]
    assert checked.own_usage is not None and checked.own_usage.cost_usd is None
    aggs = json.loads((out / self_improve.EXPORT_AGGREGATES).read_text())
    assert aggs["steps"]["review"]["cost_usd"] == 0.0
    assert aggs["steps"]["review · fix"]["cost_usd"] == 0.25
    assert aggs["models"]["claude"]["cost_usd"] == 0.25


def test_step_without_extra_records_keeps_raw_total_tokens(tmp_path):
    _seed(
        "p",
        "r-llm-total",
        steps=[
            {
                "name": "llm",
                "type": "llm",
                "status": "pass",
                "duration_s": 1,
                "usage": {
                    "model": "m",
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 0,
                    "cost_usd": 0.1,
                },
            }
        ],
    )
    out = tmp_path / "export"
    self_improve.export_project("p", out, data_dir=tmp_path / "data", private_dir=tmp_path / "private")
    runs = json.loads((out / self_improve.EXPORT_RUNS).read_text())["runs"]
    assert runs[0]["steps"][0]["tokens"] == 0
    aggs = json.loads((out / self_improve.EXPORT_AGGREGATES).read_text())
    assert aggs["steps"]["llm"]["tokens"] == 0
    assert aggs["models"]["m"]["tokens"] == 0
