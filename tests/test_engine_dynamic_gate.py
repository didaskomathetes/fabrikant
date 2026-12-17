"""Engine: dynamic gate (ADR 0010) — step result needs_approval → pause → resume.

human_gate decides at runtime whether human approval is needed.
The engine path is analogous to static `approval: true`, but step-driven:
pause with approval context, ctx flag persisted, resume runs the step again
(the step remembers its state in a ctx variable).
"""

from __future__ import annotations

from helpers import approve_gate, gate_context

from fabrikant.engine import run_loop


def _write_spec(projects_dir, tmp_path, name, steps_yaml):
    root = tmp_path / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    body = "\n".join("    " + ln for ln in steps_yaml.strip().splitlines())
    lines = [f"name: {name}", f"root: {root}", "loops:", "  s:", "    steps:", body]
    (projects_dir / f"{name}.fabrikant.yaml").write_text("\n".join(lines) + "\n")


def test_dynamic_gate_pauses_and_resumes(runs_dir, projects_dir, tmp_path, monkeypatch):
    from fabrikant import engine

    calls = {"n": 0}

    def _fake_gate(ctx, step, emit):
        calls["n"] += 1
        if calls["n"] == 1:
            ctx["human_gate_passed"] = "true"  # like the real step
            return {
                "ok": True,
                "needs_approval": True,
                "approval": {"reason": "criticality", "what": "Critical change: ADR changed"},
                "summary": "critical — pause",
            }
        assert ctx.get("human_gate_passed") == "true"  # flag survives the pause
        return {"ok": True, "summary": "approved (resume)"}

    monkeypatch.setattr(engine, "_step_human_gate", _fake_gate)
    _write_spec(
        projects_dir,
        tmp_path,
        "dyn_gate",
        "- name: work\n  type: shell\n  cmd: echo hi\n"
        "- name: gate\n  type: human_gate\n  repo: o/r\n"
        "- name: merge\n  type: shell\n  cmd: echo merged\n",
    )
    rec = run_loop("dyn_gate", "s")
    assert rec["status"] == "needs_approval"
    assert rec["waiting_step"] == "gate"
    assert gate_context(rec)["reason"] == "criticality"
    assert "ADR changed" in gate_context(rec)["what"]
    # ctx flag persisted (resume source)
    assert rec["vars"]["human_gate_passed"] == "true"
    # steps after that not run
    assert [s["name"] for s in rec["steps"]] == ["work", "gate"]

    approve_gate("dyn_gate", rec["id"])
    rec2 = run_loop("dyn_gate", "s", resume_id=rec["id"])
    assert rec2["status"] == "pass"
    assert calls["n"] == 2
    gate = next(s for s in rec2["steps"] if s["name"] == "gate")
    assert gate["status"] == "pass"
    merge = next(s for s in rec2["steps"] if s["name"] == "merge")
    assert merge["status"] == "pass"


def test_dynamic_gate_not_critical_runs_through(runs_dir, projects_dir, tmp_path, monkeypatch):
    from fabrikant import engine

    monkeypatch.setattr(engine, "_step_human_gate", lambda ctx, step, emit: {"ok": True, "summary": "not critical"})
    _write_spec(
        projects_dir,
        tmp_path,
        "dyn_gate_ok",
        "- name: gate\n  type: human_gate\n  repo: o/r\n- name: merge\n  type: shell\n  cmd: echo merged\n",
    )
    rec = run_loop("dyn_gate_ok", "s")
    assert rec["status"] == "pass"
    assert "approval" not in rec


def test_dynamic_gate_log_shows_context(runs_dir, projects_dir, tmp_path, monkeypatch):
    from fabrikant import engine

    monkeypatch.setattr(
        engine,
        "_step_human_gate",
        lambda ctx, step, emit: {
            "ok": True,
            "needs_approval": True,
            "approval": {"reason": "criticality", "what": "Critical: data loss possible"},
        },
    )
    _write_spec(projects_dir, tmp_path, "dyn_gate_log", "- name: gate\n  type: human_gate\n  repo: o/r\n")
    rec = run_loop("dyn_gate_log", "s")
    log = (runs_dir / "dyn_gate_log" / f"{rec['id']}.log").read_text()
    assert "wartet auf Approval" in log
    assert "Critical: data loss possible" in log
