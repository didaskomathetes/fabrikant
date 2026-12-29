"""Golden runs + eval harness (Roadmap #130; builds on ADR 0061 replay).

Covers ``stable_outcomes``/``capture_golden`` (pinned baseline), golden-file
load/save (``projects/<p>.golden.json``), ``compare_golden`` (regression
detection on the stable surface), ``run_eval`` (re-run via replay, trigger
``eval``) and the ``fabrikant golden`` / ``fabrikant eval`` CLI commands.
"""

from __future__ import annotations

import json
import threading

import pytest
from helpers import put_run, stored_run

from fabrikant import cli, golden, replay, sandbox
from fabrikant.sandbox import SandboxEnvironment

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


def _write_spec(projects_dir, name="p", root=None, loops=None):
    """Minimal valid spec (same shape as test_cli / test_replay)."""
    root = root or projects_dir.parent / "proj"
    root.mkdir(parents=True, exist_ok=True)
    loops = loops or {"l": {"steps": [{"type": "shell", "cmd": "true"}]}}
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {root}\nloops:\n"
        + "\n".join(
            f"  {ln}:\n    steps:\n" + "\n".join(f"      - {json.dumps(s)}" for s in ldef["steps"])
            for ln, ldef in loops.items()
        )
    )


_DEFAULT_SANDBOX = object()


def _write_run(runs_dir, project, rid, status="pass", loop="l", sandbox=_DEFAULT_SANDBOX, **extra):
    rec = {
        "id": rid,
        "project": project,
        "loop": loop,
        "status": status,
        "started": "2024-01-01T00:00:00Z",
        "spec_hash": "abc123def456",
        "vars": {},
        "steps": [],
    }
    if sandbox is _DEFAULT_SANDBOX:
        rec["sandbox"] = SandboxEnvironment.current().to_dict()
    elif sandbox is not None:
        rec["sandbox"] = sandbox
    rec.update(extra)
    put_run(project, rec)
    return rec


def _write_golden(projects_dir, project, name, golden_dict):
    p = projects_dir / f"{project}.golden.json"
    data = {"schema": 1, "goldens": {}}
    if p.is_file():
        data = json.loads(p.read_text(encoding="utf-8"))
    data["goldens"][name] = golden_dict
    p.write_text(json.dumps(data, indent=2))
    return p


_STEPS = [
    {"name": "a", "type": "shell", "status": "pass", "summary": "ok", "verdict": ""},
    {"name": "review", "type": "review", "status": "pass", "summary": "ok", "verdict": "approved"},
]


# ------------------------------------------------------------------ stable_outcomes
def test_stable_outcomes_extracts_status_and_step_fields():
    rec = {"status": "pass", "steps": _STEPS}
    assert golden.stable_outcomes(rec) == {
        "status": "pass",
        "steps": [
            {"name": "a", "status": "pass", "verdict": ""},
            {"name": "review", "status": "pass", "verdict": "approved"},
        ],
    }


def test_stable_outcomes_empty_run():
    assert golden.stable_outcomes({"status": "fail", "steps": []}) == {"status": "fail", "steps": []}


# ------------------------------------------------------------------ capture_golden
def test_capture_golden_from_record(projects_dir, runs_dir):
    rec = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS)
    g = golden.capture_golden("p", "l", "orig-1", record=rec)
    assert g["loop"] == "l"
    assert g["baseline_run"] == "orig-1"
    assert g["spec_hash"] == "abc123def456"
    assert g["expect"]["status"] == "pass"
    assert g["expect"]["steps"][1]["verdict"] == "approved"


def test_capture_golden_lookup_by_id(projects_dir, runs_dir):
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS)
    g = golden.capture_golden("p", "l", "orig-1")
    assert g["baseline_run"] == "orig-1"


def test_capture_golden_refuses_non_terminal(projects_dir, runs_dir):
    rec = _write_run(runs_dir, "p", "r1", status="running", loop="l")
    with pytest.raises(golden.GoldenError, match="not finished"):
        golden.capture_golden("p", "l", "r1", record=rec)


def test_capture_golden_refuses_loop_mismatch(projects_dir, runs_dir):
    rec = _write_run(runs_dir, "p", "r1", status="pass", loop="other")
    with pytest.raises(golden.GoldenError, match="belongs to loop"):
        golden.capture_golden("p", "l", "r1", record=rec)


def test_capture_golden_missing_run(projects_dir, runs_dir):
    with pytest.raises(golden.GoldenError, match="not found"):
        golden.capture_golden("p", "l", "nope")


# ------------------------------------------------------------------ file load/save
def test_load_goldens_empty_when_no_file(projects_dir):
    assert golden.load_goldens("p") == {}


def test_load_goldens_reads_file(projects_dir):
    _write_golden(projects_dir, "p", "l", {"loop": "l", "baseline_run": "x", "expect": {"status": "pass", "steps": []}})
    gs = golden.load_goldens("p")
    assert list(gs) == ["l"]
    assert gs["l"]["baseline_run"] == "x"


def test_load_goldens_bad_schema(projects_dir):
    (projects_dir / "p.golden.json").write_text(json.dumps({"schema": 99, "goldens": {}}))
    with pytest.raises(golden.GoldenError, match="schema"):
        golden.load_goldens("p")


def test_get_golden_unknown(projects_dir):
    _write_golden(projects_dir, "p", "a", {"loop": "l", "baseline_run": "x", "expect": {"status": "pass", "steps": []}})
    with pytest.raises(golden.GoldenError, match="unknown"):
        golden.get_golden("p", "nope")


def test_save_golden_merges_and_roundtrips(projects_dir):
    g1 = {"loop": "l1", "baseline_run": "a", "expect": {"status": "pass", "steps": []}}
    g2 = {"loop": "l2", "baseline_run": "b", "expect": {"status": "fail", "steps": []}}
    p = golden.save_golden("p", "l1", g1)
    golden.save_golden("p", "l2", g2)
    assert p.suffix == ".json"
    gs = golden.load_goldens("p")
    assert set(gs) == {"l1", "l2"}
    assert gs["l1"]["baseline_run"] == "a"
    # atomic write leaves no temp file behind
    assert not (projects_dir / "p.golden.json.tmp").exists()


# ------------------------------------------------------------------ compare_golden
def _golden_with(expect):
    return {"loop": "l", "baseline_run": "x", "expect": expect}


def test_compare_golden_identical_no_regression():
    g = _golden_with(
        {
            "status": "pass",
            "steps": [
                {"name": "a", "status": "pass", "verdict": ""},
                {"name": "review", "status": "pass", "verdict": "approved"},
            ],
        }
    )
    rec = {"status": "pass", "steps": _STEPS}
    assert golden.compare_golden(g, rec) == []


def test_compare_golden_status_regression():
    g = _golden_with({"status": "pass", "steps": []})
    rec = {"status": "fail", "steps": []}
    assert any("status" in d for d in golden.compare_golden(g, rec))


def test_compare_golden_verdict_regression():
    g = _golden_with({"status": "pass", "steps": [{"name": "review", "status": "pass", "verdict": "approved"}]})
    rec = {
        "status": "pass",
        "steps": [{"name": "review", "type": "review", "status": "pass", "verdict": "changes_requested"}],
    }
    assert any("review" in d and "verdict" in d for d in golden.compare_golden(g, rec))


def test_compare_golden_missing_step():
    g = _golden_with(
        {
            "status": "pass",
            "steps": [{"name": "a", "status": "pass", "verdict": ""}, {"name": "b", "status": "pass", "verdict": ""}],
        }
    )
    rec = {"status": "pass", "steps": [{"name": "a", "type": "shell", "status": "pass", "verdict": ""}]}
    assert any("'b'" in d and "missing in eval run" in d for d in golden.compare_golden(g, rec))


def test_compare_golden_extra_step():
    g = _golden_with({"status": "pass", "steps": [{"name": "a", "status": "pass", "verdict": ""}]})
    rec = {
        "status": "pass",
        "steps": [
            {"name": "a", "type": "shell", "status": "pass", "verdict": ""},
            {"name": "c", "type": "shell", "status": "pass", "verdict": ""},
        ],
    }
    assert any("'c'" in d and "missing in golden" in d for d in golden.compare_golden(g, rec))


def _steps(*pairs):
    return [{"name": n, "type": "shell", "status": st, "verdict": ""} for n, st in pairs]


def _expect(*pairs, status="pass"):
    return _golden_with({"status": status, "steps": [{"name": n, "status": st, "verdict": ""} for n, st in pairs]})


def test_compare_golden_duplicate_step_names_not_masked():
    g = _expect(("a", "pass"), ("a", "pass"))
    rec = {"status": "pass", "steps": _steps(("a", "pass"), ("a", "fail"))}
    assert any("step 1" in d and "status" in d for d in golden.compare_golden(g, rec))


def test_compare_golden_duplicate_name_count_difference():
    g = _expect(("a", "pass"), ("a", "pass"))
    rec = {"status": "pass", "steps": _steps(("a", "pass"))}
    diffs = golden.compare_golden(g, rec)
    assert any("step count" in d for d in diffs)
    assert any("step 1" in d and "missing in eval run" in d for d in diffs)


def test_compare_golden_reorder_detected():
    g = _expect(("a", "pass"), ("b", "pass"))
    rec = {"status": "pass", "steps": _steps(("b", "pass"), ("a", "pass"))}
    diffs = golden.compare_golden(g, rec)
    assert any("step 0" in d and "expected name 'a'" in d for d in diffs)
    assert any("step 1" in d and "expected name 'b'" in d for d in diffs)


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"status": "pass", "steps": []},  # no expect
        {"loop": "l", "baseline_run": "x", "expect": {}},
        {"loop": "l", "baseline_run": "x", "expect": {"steps": []}},  # status missing
        {"loop": "l", "baseline_run": "x", "expect": {"status": None, "steps": []}},
        {"loop": "l", "baseline_run": "x", "expect": {"status": "pass"}},  # steps missing
        {"loop": "l", "baseline_run": "x", "expect": {"status": "pass", "steps": ["a"]}},
        {"loop": "l", "baseline_run": "x", "expect": {"status": "pass", "steps": [{"status": "pass"}]}},
        {"loop": "l", "baseline_run": 5, "expect": {"status": "pass", "steps": []}},
        {"loop": 1, "baseline_run": "x", "expect": {"status": "pass", "steps": []}},
        "nope",
    ],
)
def test_compare_golden_malformed_raises(bad):
    with pytest.raises(golden.GoldenError, match="malformed"):
        golden.compare_golden(bad, {"status": "pass", "steps": []})


def test_load_goldens_rejects_malformed_golden(projects_dir):
    _write_golden(projects_dir, "p", "l", {"loop": "l", "baseline_run": "x", "expect": {}})
    with pytest.raises(golden.GoldenError, match="malformed"):
        golden.load_goldens("p")


def test_save_golden_rejects_malformed(projects_dir):
    with pytest.raises(golden.GoldenError, match="malformed"):
        golden.save_golden("p", "l", {"loop": "l"})
    assert not (projects_dir / "p.golden.json").exists()


def test_golden_roundtrip_dataclass():
    d = {
        "loop": "l",
        "baseline_run": "x",
        "spec_hash": "h",
        "expect": {"status": "pass", "steps": _expect(("a", "pass"))["expect"]["steps"]},
    }
    assert golden.Golden.from_dict(d).to_dict() == d


# ------------------------------------------------------------------ project validation
@pytest.mark.parametrize("bad", ["../evil", "a/b", "a\\b", "", ".", "..", ".hidden", "a b", "x/../y"])
def test_project_traversal_rejected(projects_dir, bad):
    with pytest.raises(golden.GoldenError, match="invalid project"):
        golden.golden_path(bad)
    with pytest.raises(golden.GoldenError, match="invalid project"):
        golden.load_goldens(bad)
    with pytest.raises(golden.GoldenError, match="invalid project"):
        golden.save_golden(bad, "l", {})


def test_project_valid_names_accepted(projects_dir):
    assert golden.golden_path("my-proj_1.x").parent == projects_dir


# ------------------------------------------------------------------ volatile baseline
@pytest.mark.parametrize("status", ["timeout", "error"])
def test_capture_golden_refuses_volatile_steps(projects_dir, runs_dir, status):
    rec = _write_run(runs_dir, "p", "r1", status="fail", loop="l", steps=_steps(("a", "pass"), ("slow", status)))
    with pytest.raises(golden.GoldenError, match="volatile") as e:
        golden.capture_golden("p", "l", "r1", record=rec)
    assert "slow" in str(e.value)


def test_capture_golden_allows_plain_fail_step(projects_dir, runs_dir):
    rec = _write_run(runs_dir, "p", "r1", status="fail", loop="l", steps=_steps(("a", "fail")))
    assert golden.capture_golden("p", "l", "r1", record=rec)["expect"]["status"] == "fail"


# ------------------------------------------------------------------ concurrent save
def test_save_golden_concurrent_no_lost_updates(projects_dir):
    n = 12
    errors: list[BaseException] = []

    def _save(i):
        g = {"loop": f"l{i}", "baseline_run": f"r{i}", "expect": {"status": "pass", "steps": []}}
        try:
            golden.save_golden("p", f"g{i}", g)
        except BaseException as e:  # pragma: no cover - failure path
            errors.append(e)

    threads = [threading.Thread(target=_save, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert set(golden.load_goldens("p")) == {f"g{i}" for i in range(n)}
    assert not list(projects_dir.glob("*.tmp"))


def test_save_golden_failure_cleans_temp(projects_dir, monkeypatch):
    monkeypatch.setattr("os.replace", lambda *a: (_ for _ in ()).throw(OSError("boom")))
    g = {"loop": "l", "baseline_run": "x", "expect": {"status": "pass", "steps": []}}
    with pytest.raises(OSError, match="boom"):
        golden.save_golden("p", "l", g)
    assert not list(projects_dir.glob("*.tmp"))


def test_replay_trigger_constants():
    assert (replay.TRIGGER_REPLAY, replay.TRIGGER_EVAL) == ("replay", "eval")


# ------------------------------------------------------------------ run_eval
def _fake_eval_record(orig, status="pass"):
    return {
        "id": "eval-1",
        "project": orig["project"],
        "loop": orig["loop"],
        "status": status,
        "spec_hash": "newhash9999",
        "replay_of": orig["id"],
        "steps": [dict(s) for s in orig.get("steps", [])],
    }


def test_run_eval_uses_eval_trigger_and_compares(projects_dir, runs_dir, monkeypatch):
    _write_spec(projects_dir, "p", loops={"l": {"steps": [{"type": "shell", "cmd": "true"}]}})
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS)
    g = golden.capture_golden("p", "l", "orig-1", record=orig)
    golden.save_golden("p", "l", g)
    calls = []

    def _fake_run_loop(*a, **k):
        calls.append(k)
        return _fake_eval_record(orig)

    monkeypatch.setattr(replay, "run_loop", _fake_run_loop)
    golden_, baseline, record, diffs = golden.run_eval("p", "l", "l", actor="t")
    assert calls[0]["trigger"] == replay.TRIGGER_EVAL
    assert calls[0]["replay_of"] == "orig-1"
    assert calls[0]["note"] == "eval of orig-1"
    assert calls[0]["operator_note"] == ""  # eval label never reaches prompts; original had no note
    assert record["id"] == "eval-1"
    assert diffs == []  # identical stable surface
    assert baseline["id"] == "orig-1"


def test_run_eval_delivers_original_operator_note_not_eval_label(projects_dir, runs_dir, monkeypatch):
    _write_spec(projects_dir, "p", loops={"l": {"steps": [{"type": "shell", "cmd": "true"}]}})
    orig = _write_run(
        runs_dir,
        "p",
        "orig-1",
        status="pass",
        loop="l",
        steps=_STEPS,
        vars={"issue_number": "7", "note": "ONLY slice 2"},
    )
    g = golden.capture_golden("p", "l", "orig-1", record=orig)
    golden.save_golden("p", "l", g)
    calls = []

    def _fake_run_loop(*a, **k):
        calls.append(k)
        return _fake_eval_record(orig)

    monkeypatch.setattr(replay, "run_loop", _fake_run_loop)
    golden.run_eval("p", "l", "l", actor="t")
    assert calls[0]["note"] == "eval of orig-1"
    assert calls[0]["operator_note"] == "ONLY slice 2"
    assert "eval of" not in calls[0]["operator_note"]


def test_run_eval_refuses_sandbox_image_change_as_environment_mismatch(projects_dir, runs_dir, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "docker")
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_NODE", "node@sha256:old")
    _write_spec_with_sandbox(projects_dir)
    orig = _write_run(
        runs_dir,
        "p",
        "orig-1",
        status="pass",
        loop="l",
        steps=_STEPS[:1],
        sandbox={
            "enabled": True,
            "runtime": "docker",
            "image": "node@sha256:old",
            "step_images": ["node@sha256:old"],
        },
        sandbox_image="node@sha256:old",
    )
    golden.save_golden("p", "l", golden.capture_golden("p", "l", "orig-1", record=orig))
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_NODE", "node@sha256:new")
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: pytest.fail("must not run on image mismatch"))
    with pytest.raises(golden.GoldenError) as e:
        golden.run_eval("p", "l")
    assert "node@sha256:old" in str(e.value) and "node@sha256:new" in str(e.value)


def test_run_eval_detects_regression(projects_dir, runs_dir, monkeypatch):
    _write_spec(projects_dir, "p")
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS)
    g = golden.capture_golden("p", "l", "orig-1", record=orig)
    golden.save_golden("p", "l", g)
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: _fake_eval_record(orig, status="fail"))
    _, _, record, diffs = golden.run_eval("p", "l")
    assert record["status"] == "fail"
    assert diffs  # non-empty → regression


def test_run_eval_wrong_loop(projects_dir, runs_dir):
    _write_spec(projects_dir, "p", loops={"other": {"steps": [{"type": "shell", "cmd": "true"}]}})
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="other", steps=[])
    g = golden.capture_golden("p", "other", "orig-1", record=orig)
    golden.save_golden("p", "l1", g)  # golden named l1, but its loop is "other"
    with pytest.raises(golden.GoldenError, match="belongs to loop"):
        golden.run_eval("p", "l1")  # request loop l1, golden says "other"


def test_run_eval_missing_baseline(projects_dir, runs_dir):
    _write_spec(projects_dir, "p")
    _write_golden(
        projects_dir, "p", "l", {"loop": "l", "baseline_run": "gone", "expect": {"status": "pass", "steps": []}}
    )
    with pytest.raises(golden.GoldenError, match=r"baseline run .* not found"):
        golden.run_eval("p", "l")


# ------------------------------------------------------------------ eval_report
def test_eval_report_no_regression():
    g = {"loop": "l", "baseline_run": "o", "spec_hash": "abc123def456", "expect": {"status": "pass", "steps": []}}
    base = {"id": "o", "status": "pass"}
    rec = {"id": "e", "status": "pass", "spec_hash": "newhash9999"}
    out = golden.eval_report(g, base, rec, [])
    assert "no regression" in out
    assert "abc123def456" in out
    assert "newhash9999" in out


def test_eval_report_regression():
    out = golden.eval_report(
        _golden_with({"status": "pass", "steps": []}),
        {"id": "o", "status": "pass"},
        {"id": "e", "status": "fail"},
        ["status: expected 'pass', eval yields 'fail'"],
    )
    assert "REGRESSION" in out


def test_eval_report_idle_timeout_names_reason_and_hanging_tests():
    rec = {
        "id": "e",
        "status": "fail",
        "steps": [
            {"name": "tests", "status": "timeout", "timeout_reason": "idle"},
            {
                "name": "quality",
                "status": "timeout",
                "timeout_reason": "idle",
                "progress": {"running_nodeids": ["tests/test_a.py::test_one", "tests/test_b.py::test_two"]},
            },
        ],
    }
    from fabrikant.i18n import t

    out = golden.eval_report(_golden_with({"status": "pass", "steps": []}), {"id": "o"}, rec, [])
    assert t("golden.timeout_step", index=0, name="tests", reason="idle") in out
    assert t("golden.timeout_running_tests", tests="tests/test_a.py::test_one, tests/test_b.py::test_two") in out
    assert t("golden.timeout_step", index=1, name="quality", reason="idle") in out
    assert "no regression" in out  # report info never changes the comparison result


def test_eval_report_deadline_timeout_shows_reason_only():
    rec = {
        "id": "e",
        "status": "fail",
        "steps": [
            {
                "name": "slow",
                "status": "timeout",
                "timeout_reason": "deadline",
                "progress": {"running_nodeids": ["tests/test_a.py::test_one"]},
            }
        ],
    }
    from fabrikant.i18n import t

    out = golden.eval_report(_golden_with({"status": "fail", "steps": []}), {"id": "o"}, rec, [])
    assert t("golden.timeout_step", index=0, name="slow", reason="deadline") in out
    assert "tests/test_a.py::test_one" not in out


def test_eval_report_timeout_without_reason_is_unchanged():
    rec = {
        "id": "e",
        "status": "fail",
        "steps": [
            {"name": "old", "status": "timeout"},
            {"name": "weird", "status": "timeout", "timeout_reason": "bogus"},
        ],
    }
    assert golden._timeout_lines(rec) == []


def test_timeout_lines_fallback_and_malformed_progress():
    rec = {
        "steps": [
            "not-a-step",
            {"name": "passing", "status": "pass", "timeout_reason": "idle"},
            {
                "name": "legacy",
                "status": "timeout",
                "timeout_reason": "idle",
                "progress": {"running_tests": ["tests/a.py::test_a", 42]},
            },
            {"name": "empty", "status": "timeout", "timeout_reason": "idle", "progress": {}},
            {"name": "bad", "status": "timeout", "timeout_reason": "idle", "progress": "nope"},
            {"name": "notlist", "status": "timeout", "timeout_reason": "idle", "progress": {"running_nodeids": "x"}},
        ],
    }
    from fabrikant.i18n import t

    lines = golden._timeout_lines(rec)
    assert any("legacy" in line and "idle" in line for line in lines)
    assert t("golden.timeout_running_tests", tests="tests/a.py::test_a") in lines
    assert not any("42" in line for line in lines)
    assert sum("tests/a.py::test_a" in line for line in lines) == 1


def test_eval_report_timeout_translated(monkeypatch):
    from fabrikant.i18n import t

    monkeypatch.setenv("FABRIKANT_LANG", "en")
    rec = {
        "id": "e",
        "status": "fail",
        "steps": [
            {
                "name": "tests",
                "status": "timeout",
                "timeout_reason": "idle",
                "progress": {"running_nodeids": ["tests/a.py::test_a"]},
            }
        ],
    }
    out = golden.eval_report(_golden_with({"status": "fail", "steps": []}), {"id": "o"}, rec, [])
    assert t("golden.timeout_step", index=0, name="tests", reason="idle") in out
    assert t("golden.timeout_running_tests", tests="tests/a.py::test_a") in out


# ------------------------------------------------------------------ CLI
def test_cmd_golden_capture(projects_dir, runs_dir, capsys):
    _write_spec(projects_dir, "p")
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS)
    args = type("A", (), {"golden_cmd": "capture", "project": "p", "loop": "l", "run_id": "orig-1", "name": None})()
    cli.cmd_golden(args)  # success path: no SystemExit
    assert "orig-1" in capsys.readouterr().out
    assert (projects_dir / "p.golden.json").is_file()
    assert list(golden.load_goldens("p")) == ["l"]


def test_cmd_golden_show(projects_dir, capsys):
    _write_golden(
        projects_dir,
        "p",
        "l",
        {
            "loop": "l",
            "baseline_run": "x",
            "spec_hash": "abc123",
            "expect": {"status": "pass", "steps": [{"name": "a", "status": "pass", "verdict": ""}]},
        },
    )
    cli.cmd_golden(type("A", (), {"golden_cmd": "show", "project": "p", "name": None})())
    out = capsys.readouterr().out
    assert "l  loop=l" in out
    assert "baseline=x" in out


def test_cmd_golden_show_one(projects_dir, capsys):
    _write_golden(
        projects_dir,
        "p",
        "l1",
        {"loop": "l", "baseline_run": "x", "spec_hash": "", "expect": {"status": "pass", "steps": []}},
    )
    _write_golden(
        projects_dir,
        "p",
        "l2",
        {"loop": "l", "baseline_run": "y", "spec_hash": "", "expect": {"status": "pass", "steps": []}},
    )
    cli.cmd_golden(type("A", (), {"golden_cmd": "show", "project": "p", "name": "l1"})())
    out = capsys.readouterr().out
    assert "l1" in out and "l2" not in out


def _stub_eval(monkeypatch, diffs):
    base = {"id": "orig-1", "project": "p", "loop": "l", "status": "pass", "spec_hash": "abc123def456"}
    rec = _fake_eval_record(base)
    g = {"loop": "l", "baseline_run": "orig-1", "spec_hash": "abc123def456", "expect": {"status": "pass", "steps": []}}
    monkeypatch.setattr(cli, "run_eval", lambda *a, **k: (g, base, rec, diffs))
    monkeypatch.setattr(cli, "claim_run", lambda *a, **k: type("C", (), {"scope": "p", "release": lambda self: None})())


def test_cmd_eval_pass(projects_dir, capsys, monkeypatch):
    _write_golden(projects_dir, "p", "l", {"loop": "l", "baseline_run": "x", "expect": {"status": "pass", "steps": []}})
    _stub_eval(monkeypatch, [])
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(type("A", (), {"project": "p", "loop": "l", "name": None, "yes": True})())
    assert e.value.code == 0
    assert "no regression" in capsys.readouterr().out


def test_cmd_eval_regression(projects_dir, capsys, monkeypatch):
    _write_golden(projects_dir, "p", "l", {"loop": "l", "baseline_run": "x", "expect": {"status": "pass", "steps": []}})
    _stub_eval(monkeypatch, ["status: expected 'pass', eval yields 'fail'"])
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(type("A", (), {"project": "p", "loop": "l", "name": None, "yes": True})())
    assert e.value.code == 1
    assert "REGRESSION" in capsys.readouterr().out


def test_cmd_eval_unknown_golden(projects_dir, capsys):
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(type("A", (), {"project": "p", "loop": "l", "name": "nope", "yes": True})())
    assert e.value.code == cli.EXIT_ERROR
    assert "unknown" in capsys.readouterr().out


def test_cmd_eval_no_tty_without_yes_aborts(projects_dir, capsys, monkeypatch):
    _write_golden(projects_dir, "p", "l", {"loop": "l", "baseline_run": "x", "expect": {"status": "pass", "steps": []}})
    calls = []
    monkeypatch.setattr(cli, "run_eval", lambda *a, **k: calls.append(1))
    monkeypatch.setattr("sys.stdin", type("S", (), {"isatty": lambda self: False})())
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(type("A", (), {"project": "p", "loop": "l", "name": None, "yes": False})())
    assert e.value.code == cli.EXIT_ERROR
    assert "--yes" in capsys.readouterr().out
    assert calls == []


# ------------------------------------------------------------------ run-store mark (ADR 0068)
def test_save_golden_marks_baseline_run_in_store(projects_dir, runs_dir):
    _write_spec(projects_dir, "p")
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS)
    g = golden.capture_golden("p", "l", "orig-1")
    golden.save_golden("p", "mygolden", g)
    rec = stored_run("orig-1", "p")
    assert rec["golden"] == "mygolden"


def test_golden_for_run_resolves_mark(projects_dir, runs_dir):
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", golden="l")
    assert golden.golden_for_run("orig-1") == ("p", "l")


def test_golden_for_run_unmarked_returns_none(runs_dir):
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l")
    assert golden.golden_for_run("orig-1") is None


def test_golden_for_run_unknown_returns_none(runs_dir):
    assert golden.golden_for_run("nope") is None


def test_mark_baseline_best_effort_missing_run(projects_dir, runs_dir):
    # No run written: the mark is skipped, not an error (CI: empty runs dir).
    assert golden.mark_baseline("p", "gone", "l") is False


# ------------------------------------------------------------------ eval --golden <run-id>
def test_cmd_eval_golden_run_id(projects_dir, runs_dir, capsys, monkeypatch):
    _write_golden(
        projects_dir, "p", "l", {"loop": "l", "baseline_run": "orig-1", "expect": {"status": "pass", "steps": []}}
    )
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", golden="l")
    _stub_eval(monkeypatch, [])
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(
            type("A", (), {"project": None, "loop": None, "name": None, "golden_run": "orig-1", "yes": True})()
        )
    assert e.value.code == 0
    assert "no regression" in capsys.readouterr().out


def test_cmd_eval_golden_run_not_marked(projects_dir, runs_dir, capsys):
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l")  # no golden mark
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(
            type("A", (), {"project": None, "loop": None, "name": None, "golden_run": "orig-1", "yes": True})()
        )
    assert e.value.code == cli.EXIT_ERROR
    assert "not marked as a golden" in capsys.readouterr().out


def test_cmd_eval_golden_run_unknown(projects_dir, runs_dir, capsys):
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(type("A", (), {"project": None, "loop": None, "name": None, "golden_run": "nope", "yes": True})())
    assert e.value.code == cli.EXIT_ERROR
    assert "unknown" in capsys.readouterr().out


def test_cmd_eval_missing_project_loop_and_golden(projects_dir, capsys):
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(type("A", (), {"project": None, "loop": None, "name": None, "golden_run": None, "yes": True})())
    assert e.value.code == cli.EXIT_ERROR
    assert "--golden" in capsys.readouterr().out


def test_recapture_clears_the_previous_baseline_mark(projects_dir, runs_dir):
    _write_spec(projects_dir, "p")
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS)
    _write_run(runs_dir, "p", "orig-2", status="pass", loop="l", steps=_STEPS)
    golden.save_golden("p", "l", golden.capture_golden("p", "l", "orig-1"))
    golden.save_golden("p", "l", golden.capture_golden("p", "l", "orig-2"))
    assert golden.golden_for_run("orig-1") is None
    assert golden.golden_for_run("orig-2") == ("p", "l")


def test_recapture_keeps_a_mark_that_belongs_to_another_golden(projects_dir, runs_dir):
    _write_spec(projects_dir, "p")
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS)
    _write_run(runs_dir, "p", "orig-2", status="pass", loop="l", steps=_STEPS)
    golden.save_golden("p", "a", golden.capture_golden("p", "l", "orig-1"))
    golden.save_golden("p", "b", golden.capture_golden("p", "l", "orig-1"))  # orig-1 now marked "b"
    golden.save_golden("p", "a", golden.capture_golden("p", "l", "orig-2"))  # re-capture "a"
    assert golden.golden_for_run("orig-1") == ("p", "b")  # not cleared: its mark is not "a"


def test_unmark_baseline_missing_run_is_a_noop(projects_dir, runs_dir):
    assert golden.unmark_baseline("p", "gone", "l") is False


def test_cmd_eval_golden_with_stale_mark_is_refused(projects_dir, runs_dir, capsys):
    # orig-1 still carries the mark (e.g. written by an older version) but the golden moved on.
    _write_golden(
        projects_dir, "p", "l", {"loop": "l", "baseline_run": "orig-2", "expect": {"status": "pass", "steps": []}}
    )
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", golden="l")
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(
            type("A", (), {"project": None, "loop": None, "name": None, "golden_run": "orig-1", "yes": True})()
        )
    assert e.value.code == cli.EXIT_ERROR
    assert "no longer the baseline" in capsys.readouterr().out


@pytest.mark.parametrize("extra", [{"project": "p"}, {"loop": "l"}, {"name": "n"}])
def test_cmd_eval_golden_cannot_be_combined_with_positionals(projects_dir, capsys, extra):
    args = {"project": None, "loop": None, "name": None, "golden_run": "orig-1", "yes": True} | extra
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(type("A", (), args)())
    assert e.value.code == cli.EXIT_ERROR
    assert "do not combine" in capsys.readouterr().out


def test_mark_baseline_failure_is_logged_not_raised(projects_dir, runs_dir, caplog):
    with caplog.at_level("DEBUG", logger="fabrikant.golden"):
        assert golden.mark_baseline("p", "gone", "l") is False
    assert "skipped" in caplog.text


# ------------------------------------------------------------------ review follow-ups (ADR 0068)
def test_unmark_baseline_logs_store_error_and_swallows(runs_dir, monkeypatch, caplog):
    from fabrikant.runstore import sql_store

    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", golden="l")

    def boom(*a, **k):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(type(sql_store()), "update_fields", boom)  # class-level: patch the concrete store class
    with caplog.at_level("WARNING", logger="fabrikant.golden"):
        assert golden.unmark_baseline("p", "orig-1", "l") is False
    assert any(r.levelname == "WARNING" for r in caplog.records)


def test_missing_run_is_skipped_quietly(runs_dir, caplog):
    with caplog.at_level("WARNING", logger="fabrikant.golden"):
        assert golden.mark_baseline("p", "gone", "l") is False
    assert not caplog.records


def test_unmark_keeps_mark_of_other_golden(runs_dir):
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", golden="other")
    assert golden.unmark_baseline("p", "orig-1", "l") is False
    assert golden.golden_for_run("orig-1") == ("p", "other")


def test_golden_for_run_without_project_is_unmarked(runs_dir, monkeypatch):
    from fabrikant.runstore import sql_store

    monkeypatch.setattr(type(sql_store()), "get_record", lambda *a, **k: {"golden": "l", "project": ""})
    assert golden.golden_for_run("x") is None


def test_cmd_eval_rejects_empty_golden(capsys):
    args = type("A", (), {"project": None, "loop": None, "name": None, "golden_run": "", "yes": True})()
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(args)
    assert e.value.code == cli.EXIT_ERROR
    assert "--golden" in capsys.readouterr().out


def test_main_eval_golden_wiring_without_positionals(projects_dir, runs_dir, capsys, monkeypatch):
    _write_golden(
        projects_dir, "p", "l", {"loop": "l", "baseline_run": "orig-1", "expect": {"status": "pass", "steps": []}}
    )
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", golden="l")
    _stub_eval(monkeypatch, [])
    with pytest.raises(SystemExit) as e:
        cli.main(["eval", "--golden", "orig-1", "--yes"])
    assert e.value.code == 0
    assert "no regression" in capsys.readouterr().out


def _capture_args(name=None, force=False):
    return type(
        "A",
        (),
        {"golden_cmd": "capture", "project": "p", "loop": "l", "run_id": "orig-1", "name": name, "force": force},
    )()


def test_capture_refuses_run_marked_for_another_golden(projects_dir, runs_dir, capsys):
    _write_spec(projects_dir, "p")
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", golden="first", steps=_STEPS)
    with pytest.raises(SystemExit) as e:
        cli.cmd_golden(_capture_args(name="second"))
    assert e.value.code == cli.EXIT_ERROR
    assert "--force" in capsys.readouterr().out
    assert golden.golden_for_run("orig-1") == ("p", "first")
    cli.cmd_golden(_capture_args(name="second", force=True))
    assert golden.golden_for_run("orig-1") == ("p", "second")


# ------------------------------------------------------------------ sandbox config + vacuous durations
def _clear_sandbox_env(monkeypatch):
    for var in ("FABRIKANT_SANDBOX", "FABRIKANT_SANDBOX_RUNTIME", "FABRIKANT_SANDBOX_IMAGE"):
        monkeypatch.delenv(var, raising=False)


def test_capture_golden_records_sandbox_from_run_record(projects_dir, runs_dir):
    env = {"enabled": True, "runtime": "kubernetes", "image": "example/sandbox:v1"}
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS, sandbox=env)
    g = golden.capture_golden("p", "l", "orig-1")
    assert g["sandbox"] == env
    assert stored_run("orig-1", "p")["sandbox"] == env  # round-trips through the store


def test_capture_golden_omits_sandbox_when_record_has_none(projects_dir, runs_dir, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "kubernetes")
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE", "example/sandbox:v2")
    rec = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS, sandbox=None)
    g = golden.capture_golden("p", "l", "orig-1", record=rec)
    assert "sandbox" not in g


def test_sandbox_environment_parse_matches_and_describe(monkeypatch):
    from fabrikant.sandbox import DEFAULT_IMAGE, SandboxEnvironment

    env = SandboxEnvironment.current({})
    assert env == SandboxEnvironment(False, "docker", DEFAULT_IMAGE)
    assert env.matches(SandboxEnvironment(False, "kubernetes", "other/image"))
    assert not env.matches(SandboxEnvironment(True, "docker", DEFAULT_IMAGE))
    on = SandboxEnvironment(True, "kubernetes", "img:1")
    assert on.matches(SandboxEnvironment(True, "kubernetes", "img:1"))
    assert not on.matches(SandboxEnvironment(True, "docker", "img:1"))
    assert "kubernetes" in on.describe() and "img:1" in on.describe()
    from fabrikant.i18n import t

    assert env.describe() == t("sandbox.environment_off")
    assert SandboxEnvironment.from_dict(None) is None
    assert SandboxEnvironment.from_dict({"enabled": "yes"}) is None
    assert SandboxEnvironment.from_dict(on.to_dict()) == on


def test_golden_malformed_sandbox_rejected():
    d = {
        "loop": "l",
        "baseline_run": "x",
        "sandbox": {"enabled": "yes"},
        "expect": {"status": "pass", "steps": []},
    }
    with pytest.raises(golden.GoldenError, match="sandbox"):
        golden.Golden.from_dict(d)


def test_golden_roundtrip_with_sandbox_and_no_duration():
    d = {
        "loop": "l",
        "baseline_run": "x",
        "spec_hash": "h",
        "sandbox": {"enabled": True, "runtime": "docker", "image": "img"},
        "expect": {
            "status": "pass",
            "steps": [{"name": "a", "status": "pass", "verdict": ""}],
        },
    }
    g = golden.Golden.from_dict(d)
    assert g.to_dict() == d
    assert g.sandbox is not None and g.sandbox.enabled


def test_capture_golden_omits_step_durations(projects_dir, runs_dir):
    steps = [{"name": "a", "type": "shell", "status": "pass", "verdict": "", "duration_s": 120.0}]
    rec = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=steps)
    g = golden.capture_golden("p", "l", "orig-1", record=rec)
    assert g["expect"]["steps"][0] == {"name": "a", "status": "pass", "verdict": ""}


def test_compare_golden_flags_vacuous_duration():
    g = _golden_with(
        {
            "status": "pass",
            "steps": [{"name": "quality", "status": "pass", "verdict": ""}],
        }
    )
    baseline = {
        "status": "pass",
        "steps": [{"name": "quality", "type": "shell", "status": "pass", "verdict": "", "duration_s": 127.75}],
    }
    rec = {
        "status": "pass",
        "steps": [{"name": "quality", "type": "shell", "status": "pass", "verdict": "", "duration_s": 0.56}],
    }
    from fabrikant.i18n import t

    diffs = golden.compare_golden(g, rec, baseline)
    assert (
        t(
            "golden.vacuous_step",
            index=0,
            name="quality",
            baseline=127.75,
            actual=0.56,
            ratio=golden.VACUOUS_DURATION_RATIO,
        )
        in diffs
    )


def test_compare_golden_duration_not_flagged_at_threshold_or_without_baseline():
    g = _golden_with(
        {
            "status": "pass",
            "steps": [
                {"name": "a", "status": "pass", "verdict": ""},
                {"name": "b", "status": "pass", "verdict": ""},
                {"name": "zero", "status": "pass", "verdict": ""},
            ],
        }
    )
    baseline = {
        "status": "pass",
        "steps": [
            {"name": "a", "type": "shell", "status": "pass", "verdict": "", "duration_s": 10.0},
            {"name": "b", "type": "shell", "status": "pass", "verdict": ""},
            {"name": "zero", "type": "shell", "status": "pass", "verdict": "", "duration_s": 0.0},
        ],
    }
    rec = {
        "status": "pass",
        "steps": [
            {"name": "a", "type": "shell", "status": "pass", "verdict": "", "duration_s": 1.0},  # exactly 1/10
            {"name": "b", "type": "shell", "status": "pass", "verdict": "", "duration_s": 0.001},
            {"name": "zero", "type": "shell", "status": "pass", "verdict": "", "duration_s": 0.0},
        ],
    }
    assert golden.compare_golden(g, rec, baseline) == []
    assert golden.compare_golden(g, rec) == []


def test_compare_golden_subresolution_baseline_duration_not_flagged():
    g = _golden_with({"status": "pass", "steps": [{"name": "a", "status": "pass", "verdict": ""}]})
    baseline = {"status": "pass", "steps": [{"name": "a", "status": "pass", "verdict": "", "duration_s": 0.01}]}
    rec = {"status": "pass", "steps": [{"name": "a", "status": "pass", "verdict": "", "duration_s": 0.0}]}
    assert golden.compare_golden(g, rec, baseline) == []


def test_compare_golden_short_step_load_jitter_not_flagged():
    """Sub-second baselines are not judged by ratio: a 0.34s check taking 0.01s under load is no pass."""
    g = _golden_with({"status": "pass", "steps": [{"name": "check", "status": "pass", "verdict": ""}]})
    baseline = {
        "status": "pass",
        "steps": [{"name": "check", "status": "pass", "verdict": "", "duration_s": 0.34}],
    }
    rec = {"status": "pass", "steps": [{"name": "check", "status": "pass", "verdict": "", "duration_s": 0.01}]}
    assert golden.VACUOUS_DURATION_MIN_S == 1.0
    assert golden.compare_golden(g, rec, baseline) == []


def test_run_eval_refuses_sandbox_mismatch(projects_dir, runs_dir, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    env = {"enabled": True, "runtime": "kubernetes", "image": "example/sandbox:v1"}
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS, sandbox=env)
    golden.save_golden("p", "l", golden.capture_golden("p", "l", "orig-1", record=orig))
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: pytest.fail("must not run on mismatch"))
    from fabrikant.i18n import t
    from fabrikant.sandbox import SandboxEnvironment

    with pytest.raises(golden.GoldenError) as e:
        golden.run_eval("p", "l")
    expected = t(
        "golden.sandbox_mismatch",
        baseline=SandboxEnvironment.from_dict(env).describe(),
        current=SandboxEnvironment.current().describe(),
    )
    assert str(e.value) == expected
    assert "kubernetes" in str(e.value) and "example/sandbox:v1" in str(e.value)


def test_run_eval_refuses_old_golden_without_sandbox(projects_dir, runs_dir, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS, sandbox=None)
    golden.save_golden(
        "p",
        "l",
        {"loop": "l", "baseline_run": "orig-1", "spec_hash": "h", "expect": golden.stable_outcomes(orig)},
    )
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: pytest.fail("must not run with unknown environment"))
    from fabrikant.i18n import t

    with pytest.raises(golden.GoldenError) as e:
        golden.run_eval("p", "l")
    assert str(e.value) == t("golden.sandbox_unknown_refused", name="l")
    assert "--allow-unknown-environment" in str(e.value)


def test_run_eval_refuses_when_baseline_record_has_no_sandbox(projects_dir, runs_dir, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS, sandbox=None)
    golden.save_golden(
        "p",
        "l",
        {
            "loop": "l",
            "baseline_run": "orig-1",
            "spec_hash": "h",
            "sandbox": sandbox.SandboxEnvironment.current().to_dict(),
            "expect": golden.stable_outcomes(orig),
        },
    )
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: pytest.fail("must not run with unknown environment"))
    from fabrikant.i18n import t

    with pytest.raises(golden.GoldenError) as e:
        golden.run_eval("p", "l")
    assert str(e.value) == t("golden.sandbox_unknown_refused", name="l")


def test_run_eval_allows_unknown_environment_with_flag(projects_dir, runs_dir, monkeypatch, caplog):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS, sandbox=None)
    golden.save_golden(
        "p",
        "l",
        {"loop": "l", "baseline_run": "orig-1", "spec_hash": "h", "expect": golden.stable_outcomes(orig)},
    )
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: _fake_eval_record(orig))
    with caplog.at_level("WARNING", logger="fabrikant.golden"):
        g, baseline, record, diffs = golden.run_eval("p", "l", allow_unknown_environment=True)
    assert diffs == []
    from fabrikant.i18n import t

    assert t("golden.sandbox_unknown", name="l") in caplog.text
    report = golden.eval_report(g, baseline, record, diffs)
    assert t("golden.environment_unchecked") in report


def test_cmd_eval_sandbox_mismatch_exits_error(projects_dir, runs_dir, capsys, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    env = {"enabled": True, "runtime": "kubernetes", "image": "example/sandbox:v1"}
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS, sandbox=env)
    golden.save_golden("p", "l", golden.capture_golden("p", "l", "orig-1", record=orig))
    monkeypatch.setattr(cli, "claim_run", lambda *a, **k: type("C", (), {"scope": "p", "release": lambda self: None})())
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(type("A", (), {"project": "p", "loop": "l", "name": None, "yes": True})())
    assert e.value.code == cli.EXIT_ERROR
    from fabrikant.i18n import t

    out = capsys.readouterr().out
    assert t("golden.sandbox_mismatch", baseline="", current="").split(":")[0] in out
    assert "kubernetes" in out and "example/sandbox:v1" in out


def test_cmd_eval_unknown_environment_refused_exits_error(projects_dir, runs_dir, capsys, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS, sandbox=None)
    golden.save_golden(
        "p",
        "l",
        {"loop": "l", "baseline_run": "orig-1", "spec_hash": "h", "expect": golden.stable_outcomes(orig)},
    )
    monkeypatch.setattr(cli, "claim_run", lambda *a, **k: type("C", (), {"scope": "p", "release": lambda self: None})())
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(type("A", (), {"project": "p", "loop": "l", "name": None, "yes": True})())
    assert e.value.code == cli.EXIT_ERROR
    from fabrikant.i18n import t

    assert t("golden.sandbox_unknown_refused", name="l") in capsys.readouterr().out


def test_cmd_eval_allow_unknown_environment_warns_and_reports_unchecked(projects_dir, runs_dir, capsys, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", steps=_STEPS, sandbox=None)
    golden.save_golden(
        "p",
        "l",
        {"loop": "l", "baseline_run": "orig-1", "spec_hash": "h", "expect": golden.stable_outcomes(orig)},
    )
    monkeypatch.setattr(cli, "claim_run", lambda *a, **k: type("C", (), {"scope": "p", "release": lambda self: None})())
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: _fake_eval_record(orig))
    with pytest.raises(SystemExit) as e:
        cli.cmd_eval(
            type(
                "A",
                (),
                {
                    "project": "p",
                    "loop": "l",
                    "name": None,
                    "yes": True,
                    "allow_unknown_environment": True,
                },
            )()
        )
    assert e.value.code == cli.EXIT_OK
    from fabrikant.i18n import t

    out = capsys.readouterr().out
    assert t("golden.sandbox_unknown", name="l") in out
    assert t("golden.environment_unchecked") in out


def test_sandbox_environment_for_loop_resolves_spec_and_step_images():
    from fabrikant.sandbox import SandboxEnvironment

    env = {
        "FABRIKANT_SANDBOX": "1",
        "FABRIKANT_SANDBOX_RUNTIME": "docker",
        "FABRIKANT_SANDBOX_IMAGE": "base:1",
        "FABRIKANT_SANDBOX_IMAGE_NODE": "node@sha256:aaa",
        "FABRIKANT_SANDBOX_IMAGE_GODOT": "godot@sha256:bbb",
    }
    spec = {"sandbox": {"image": "node"}}
    loop = {
        "steps": [
            {"type": "shell", "cmd": "true"},
            {"type": "shell", "cmd": "true", "image": "godot"},
        ]
    }
    eff = SandboxEnvironment.for_loop(spec, loop, env)
    assert eff.enabled is True
    assert eff.image == "node@sha256:aaa"
    assert eff.step_images == ("node@sha256:aaa", "godot@sha256:bbb")
    data = eff.to_dict()
    assert data["image"] == "node@sha256:aaa"
    assert data["step_images"] == ["node@sha256:aaa", "godot@sha256:bbb"]
    assert SandboxEnvironment.from_dict(data) == eff
    # Legacy records without step_images parse and compare on the base image only.
    legacy = SandboxEnvironment.from_dict({"enabled": True, "runtime": "docker", "image": "node@sha256:aaa"})
    assert legacy is not None and legacy.step_images == ()
    assert legacy.matches(
        SandboxEnvironment(True, "docker", "node@sha256:aaa", ("node@sha256:aaa", "godot@sha256:bbb"))
    )
    assert not SandboxEnvironment(True, "docker", "node@sha256:aaa", ("node@sha256:aaa", "godot@sha256:bbb")).matches(
        SandboxEnvironment(True, "docker", "node@sha256:aaa", ("node@sha256:aaa", "node@sha256:aaa"))
    )
    assert SandboxEnvironment.from_dict({**data, "step_images": "godot"}) is None


def test_for_loop_unconfigured_images():
    from fabrikant.sandbox import DEFAULT_IMAGE, SandboxEnvironment

    enabled_env = {"FABRIKANT_SANDBOX": "1", "FABRIKANT_SANDBOX_RUNTIME": "docker", "FABRIKANT_SANDBOX_IMAGE": "base:1"}
    spec = {"sandbox": {"image": "node"}}
    with pytest.raises(ValueError, match="FABRIKANT_SANDBOX_IMAGE_NODE"):
        SandboxEnvironment.for_loop(spec, {"steps": []}, enabled_env)
    assert SandboxEnvironment.for_loop_or_none(spec, {"steps": []}, enabled_env) is None

    step_loop = {"steps": [{"type": "shell", "cmd": "true", "image": "godot"}]}
    with pytest.raises(ValueError, match="FABRIKANT_SANDBOX_IMAGE_GODOT"):
        SandboxEnvironment.for_loop({"sandbox": {}}, step_loop, enabled_env)
    assert SandboxEnvironment.for_loop_or_none({"sandbox": {}}, step_loop, enabled_env) is None

    # Disabled sandbox: no image is used, so unconfigured names keep the base image (spec base, then step base).
    disabled_env = {"FABRIKANT_SANDBOX": "0", "FABRIKANT_SANDBOX_IMAGE": "base:1"}
    eff = SandboxEnvironment.for_loop(spec, step_loop, disabled_env)
    assert eff.image == "base:1" and eff.step_images == ("base:1",)
    assert SandboxEnvironment.for_loop({"sandbox": {}}, {"steps": []}, {}).image == DEFAULT_IMAGE
    assert SandboxEnvironment.for_loop_or_none(spec, {"steps": []}, disabled_env) is not None


def test_check_environment_unknown_current_loop_image(monkeypatch, caplog):
    from fabrikant.i18n import t

    _clear_sandbox_env(monkeypatch)
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "docker")
    monkeypatch.delenv("FABRIKANT_SANDBOX_IMAGE_GODOT", raising=False)
    recorded = {"enabled": True, "runtime": "docker", "image": "node@sha256:aaa"}
    spec = {"sandbox": {"image": "godot"}}
    loop = {"steps": []}
    with pytest.raises(golden.GoldenError) as e:
        golden.check_environment(recorded, name="l", spec=spec, loop=loop)
    assert str(e.value) == t("golden.sandbox_unknown_refused", name="l")
    with caplog.at_level("WARNING", logger="fabrikant.golden"):
        assert (
            golden.check_environment(recorded, name="l", spec=spec, loop=loop, allow_unknown_environment=True) is False
        )
    assert t("golden.sandbox_unknown", name="l") in caplog.text


def _write_spec_with_sandbox(projects_dir, step_image: str | None = None):
    root = projects_dir.parent / "proj"
    root.mkdir(parents=True, exist_ok=True)
    steps: list[dict[str, object]] = [{"type": "shell", "cmd": "true"}]
    if step_image:
        steps.append({"type": "shell", "cmd": "true", "sandboxed": True, "image": step_image})
    (projects_dir / "p.fabrikant.yaml").write_text(
        json.dumps(
            {
                "name": "p",
                "root": str(root),
                "sandbox": {"image": "node"},
                "loops": {"l": {"steps": steps}},
            }
        )
    )


def test_run_eval_refuses_effective_step_image_mismatch(projects_dir, runs_dir, monkeypatch):
    for var in ("FABRIKANT_SANDBOX", "FABRIKANT_SANDBOX_RUNTIME", "FABRIKANT_SANDBOX_IMAGE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "docker")
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_NODE", "node@sha256:aaa")
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_GODOT", "godot@sha256:old")
    _write_spec_with_sandbox(projects_dir, step_image="godot")
    orig = _write_run(
        runs_dir,
        "p",
        "orig-1",
        status="pass",
        loop="l",
        steps=_STEPS[:2],
        sandbox={
            "enabled": True,
            "runtime": "docker",
            "image": "node@sha256:aaa",
            "step_images": ["node@sha256:aaa", "godot@sha256:old"],
        },
    )
    golden.save_golden("p", "l", golden.capture_golden("p", "l", "orig-1", record=orig))
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_GODOT", "godot@sha256:new")
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: pytest.fail("must not run on image mismatch"))
    with pytest.raises(golden.GoldenError) as e:
        golden.run_eval("p", "l")
    assert "godot@sha256:old" in str(e.value) and "godot@sha256:new" in str(e.value)


def test_runstore_rejects_malformed_sandbox_field():
    from fabrikant.runstore_sql import InvalidRecordError, encode_record

    with pytest.raises(InvalidRecordError, match="sandbox"):
        encode_record({"id": "r1", "status": "pass", "sandbox": "off"}, "p", "r1")
