"""Issue #72: the exported ``run_loop`` claims and releases its own run slot, while explicit held and
nested-hotfix callers skip the claim."""

from __future__ import annotations

import json

import pytest
from helpers import approve_gate

from fabrikant import engine, engine_worker, runs
from fabrikant.engine import RunRefusedError, run_loop
from fabrikant.failures import SetupError

PROJECT = "claimloop"


def _write_spec(projects_dir, tmp_path, loops: dict, *, name: str = PROJECT) -> str:
    root = tmp_path / f"root-{name}"
    root.mkdir(exist_ok=True)
    (projects_dir / f"{name}.fabrikant.yaml").write_text(json.dumps({"name": name, "root": str(root), "loops": loops}))
    return name


def _work_loop(**options) -> dict:
    return {"worktree": False, "steps": [{"type": "shell", "name": "s", "cmd": "true"}], **options}


def test_run_loop_claims_during_the_run_and_releases_after_pass(runs_dir, projects_dir, tmp_path, monkeypatch):
    _write_spec(projects_dir, tmp_path, {"work": _work_loop()})
    during: list = []

    def shell(ctx, step, emit):
        probe = runs.claim_run(PROJECT, "work", {"pr_number": "7"})
        during.append(probe)
        if probe is not None:
            probe.release()
        return {"ok": True, "summary": "ok"}

    monkeypatch.setattr(engine, "_step_shell", shell)
    rec = run_loop(PROJECT, "work", initial_vars={"pr_number": "7"})

    assert rec["status"] == "pass"
    assert during == [None]  # the exported entry point claimed the run's own key before the step
    assert runs.slot_snapshot()["active"] == []
    probe = runs.claim_run(PROJECT, "work", {"pr_number": "7"})
    assert probe is not None
    probe.release()


@pytest.mark.parametrize(("cmd", "status"), [("true", "pass"), ("false", "fail")])
def test_run_loop_releases_claim_on_pass_and_fail(runs_dir, projects_dir, tmp_path, cmd, status):
    _write_spec(
        projects_dir,
        tmp_path,
        {"work": {"worktree": False, "steps": [{"type": "shell", "name": "s", "cmd": cmd}]}},
    )

    rec = run_loop(PROJECT, "work", initial_vars={"pr_number": "7"})

    assert rec["status"] == status
    assert runs.slot_snapshot()["active"] == []
    probe = runs.claim_run(PROJECT, "work", {"pr_number": "7"})
    assert probe is not None
    probe.release()


def test_run_loop_releases_claim_on_pause_and_resumes_own_paused_record(runs_dir, projects_dir, tmp_path):
    _write_spec(
        projects_dir,
        tmp_path,
        {"work": {"worktree": False, "steps": [{"type": "shell", "name": "s", "cmd": "true", "approval": True}]}},
    )

    paused = run_loop(PROJECT, "work", initial_vars={"pr_number": "7"})
    assert paused["status"] == "needs_approval"
    assert runs.slot_snapshot()["active"] == []

    # A fresh run on the same loop + item is blocked by the paused record.
    with pytest.raises(RunRefusedError):
        run_loop(PROJECT, "work", initial_vars={"pr_number": "7"})

    # The slot itself was released: another item of the same loop runs.
    other = run_loop(PROJECT, "work", initial_vars={"pr_number": "8"})
    assert other["status"] == "needs_approval"

    # The own paused record does not block the resume claim (exclude_run_id).
    approve_gate(PROJECT, paused["id"])
    resumed = run_loop(PROJECT, "work", resume_id=paused["id"])
    assert resumed["status"] == "pass"
    assert runs.slot_snapshot()["active"] == []


def test_run_loop_releases_claim_on_error_record(runs_dir, projects_dir, tmp_path, monkeypatch):
    _write_spec(projects_dir, tmp_path, {"work": _work_loop()})

    def boom(ctx, step, emit):
        raise RuntimeError("step exploded")

    monkeypatch.setattr(engine, "_step_shell", boom)
    rec = run_loop(PROJECT, "work", initial_vars={"pr_number": "7"})

    assert rec["status"] == "error"
    assert runs.slot_snapshot()["active"] == []
    probe = runs.claim_run(PROJECT, "work", {"pr_number": "7"})
    assert probe is not None
    probe.release()


def test_run_loop_releases_claim_when_setup_raises(runs_dir, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, {"work": _work_loop()})

    with pytest.raises(SetupError):
        run_loop(PROJECT, "missing")

    assert runs.slot_snapshot()["active"] == []
    probe = runs.claim_run(PROJECT, "work", {"pr_number": "7"})
    assert probe is not None
    probe.release()


def test_run_loop_refuses_active_slot_before_record_or_launcher_dispatch(runs_dir, projects_dir, tmp_path, monkeypatch):
    _write_spec(projects_dir, tmp_path, {"work": _work_loop()})
    dispatched: list = []
    monkeypatch.setattr(engine_worker, "run_request", lambda *a, **k: dispatched.append((a, k)))
    held = runs.claim_run(PROJECT, "work", {"pr_number": "7"})
    assert held is not None
    try:
        with pytest.raises(RunRefusedError):
            run_loop(PROJECT, "work", initial_vars={"pr_number": "7"})
        assert dispatched == []
        assert runs.list_runs(PROJECT) == []
    finally:
        held.release()


def test_run_loop_refuses_when_project_limit_is_full_and_held_scope_is_not_a_marker(runs_dir, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, {"busy": {"steps": [{"type": "report", "text": "ok"}]}})
    held = runs.claim_run(PROJECT, "other", {"pr_number": "1"})  # unknown loop → project scope, one slot
    assert held is not None
    try:
        with pytest.raises(RunRefusedError):
            run_loop(PROJECT, "busy", initial_vars={"pr_number": "2"}, held_scope=PROJECT)
    finally:
        held.release()


def test_run_loop_refuses_when_loop_limit_is_full(runs_dir, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, {"work": _work_loop(max_parallel=1)})
    held = runs.claim_run(PROJECT, "work", {"pr_number": "1"})
    assert held is not None
    try:
        with pytest.raises(RunRefusedError):
            run_loop(PROJECT, "work", initial_vars={"pr_number": "2"})
    finally:
        held.release()

    rec = run_loop(PROJECT, "work", initial_vars={"pr_number": "2"})
    assert rec["status"] == "pass"


def test_run_loop_yields_to_priority_waiter(runs_dir, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, {"work": _work_loop()})
    scope = runs.lock_key(PROJECT, "work")
    runs.mark_priority_waiter(scope, +1)
    try:
        with pytest.raises(RunRefusedError):
            run_loop(PROJECT, "work")
    finally:
        runs.mark_priority_waiter(scope, -1)

    rec = run_loop(PROJECT, "work")
    assert rec["status"] == "pass"


def test_run_loop_refuses_when_exclusive_group_mate_is_active(runs_dir, projects_dir, tmp_path):
    _write_spec(
        projects_dir,
        tmp_path,
        {
            "review": _work_loop(exclusive_group="pr"),
            "reply": _work_loop(exclusive_group="pr"),
        },
    )
    held = runs.claim_run(PROJECT, "review", {"pr_number": "5"})
    assert held is not None
    try:
        with pytest.raises(RunRefusedError):
            run_loop(PROJECT, "reply", initial_vars={"pr_number": "5"})
    finally:
        held.release()


def test_run_loop_claim_held_does_not_claim_twice_or_release_the_callers_claim(runs_dir, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, {"work": _work_loop()})
    held = runs.claim_run(PROJECT, "work", {"pr_number": "7"})
    assert held is not None

    rec = run_loop(
        PROJECT,
        "work",
        initial_vars={"pr_number": "7"},
        held_scope=held.scope,
        claim_held=True,
    )

    assert rec["status"] == "pass"
    assert runs.claim_run(PROJECT, "work", {"pr_number": "7"}) is None  # still held by the caller
    held.release()
    probe = runs.claim_run(PROJECT, "work", {"pr_number": "7"})
    assert probe is not None
    probe.release()
