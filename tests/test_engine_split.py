"""Engine split: the extracted modules keep resolving through ``fabrikant.engine``.

Covers the re-export identity, the worker-state aliasing (tests rebind/patch
``engine._queued_triggers`` etc.) and the checkpoint glue resolving its sibling
helpers through the engine module (so ``engine._merge_agent_state`` patches apply).
"""

from types import SimpleNamespace
from typing import Any

import pytest

from fabrikant import engine, engine_checkpoint, engine_intent, engine_worker


def test_intent_helpers_reexported_identically():
    assert engine._issue_link is engine_intent._issue_link
    assert engine._pr_link is engine_intent._pr_link
    assert engine._step_intent is engine_intent._step_intent
    assert engine._approval_context is engine_intent._approval_context
    assert engine._emit_approval is engine_intent._emit_approval


def test_checkpoint_helpers_reexported_identically():
    assert engine._finish_workdir is engine_checkpoint._finish_workdir
    assert engine._save_checkpoint is engine_checkpoint._save_checkpoint
    assert engine.reject_run is engine_checkpoint.reject_run


def test_worker_names_reexported_identically():
    assert engine._WorkerPool is engine_worker._WorkerPool
    assert engine._safe_run is engine_worker._safe_run
    assert engine.start_run is engine_worker.start_run
    assert engine.spawn_priority_worker is engine_worker.spawn_priority_worker
    assert engine.requeue_queued_runs is engine_worker.requeue_queued_runs


def test_worker_state_is_shared_with_engine(monkeypatch):
    """Rebinding ``engine._queued_triggers`` is what the worker functions see."""
    monkeypatch.setattr(engine, "_queued_triggers", {("p", "l", "cron"): 1.0})
    assert engine_worker.queued_trigger_snapshot() == [
        {"project": "p", "loop": "l", "trigger": "cron", "enqueued_at": 1.0}
    ]


def test_worker_singletons_are_stored_on_engine(monkeypatch):
    monkeypatch.setattr(engine, "_run_pool", None)
    monkeypatch.setattr(engine, "_launcher", None)
    pool = engine._get_run_pool()
    try:
        assert engine._run_pool is pool
        assert engine._get_run_pool() is pool
    finally:
        engine.shutdown_launcher(timeout=1)
    assert engine._run_pool is None
    assert engine._launcher is None


def test_finish_workdir_pause_merges_before_saving_artifacts(monkeypatch):
    """The pause bundle saves state/ with the updated snapshot: merge runs before artifact save (issue #50)."""
    from fabrikant import engine_checkpoint

    calls = []
    monkeypatch.setattr(engine, "_merge_agent_state", lambda rn: calls.append("merge") or None)
    monkeypatch.setattr(engine, "_save_pause_artifacts", lambda rn: calls.append("save") or True)
    monkeypatch.setattr(engine_checkpoint, "_release_paused_branch", lambda rn, saved: calls.append(("release", saved)))
    rn = SimpleNamespace(
        worktree=True,
        run_id="r1",
        project="p",
        spec={"repo": "o/r"},
        record={},
        emit=lambda _msg: None,
        lease=None,
        base=None,
        state_snapshot={},
        log=SimpleNamespace(event=lambda *a, **k: None),
    )
    engine._finish_workdir(rn, paused=True)  # type: ignore[arg-type]
    assert calls == ["merge", "save", ("release", True)]


def test_finish_workdir_uses_engine_patched_helpers(monkeypatch):
    """``engine._merge_agent_state``/``engine._cleanup_scratch`` patches reach the moved glue."""
    calls = []
    monkeypatch.setattr(engine, "_merge_agent_state", lambda rn: calls.append("merge"))
    monkeypatch.setattr(engine, "_cleanup_scratch", lambda _run_id, emit: calls.append("scratch"))
    rn = SimpleNamespace(
        worktree=True,
        run_id="r1",
        project="p",
        spec={"repo": "o/r"},
        record={},
        emit=lambda _msg: None,
        lease=None,
        base=None,
        state_snapshot={},
        log=SimpleNamespace(event=lambda *a, **k: None),
    )
    engine._finish_workdir(rn, paused=True)  # type: ignore[arg-type]
    assert calls == ["merge"]
    rn.worktree = False
    engine._finish_workdir(rn, paused=True)  # type: ignore[arg-type]
    assert calls == ["merge", "scratch"]


def test_gate_helpers_reexported_identically():
    from fabrikant import engine_gates

    names = (
        "_pause_for_approval",
        "_withdraw_orphan",
        "set_decision_waker",
        "_wake_if_decided",
        "_gate_subject",
        "_retry_update_branch_edges",
        "_gate_pr_number",
        "_gate_leads_to_merge",
        "_gate_repo",
        "_gate_head_checks",
        "_resolve_gate_head",
        "_reused_gate_approval",
        "_bind_approved_head",
        "_apply_reused_approval",
        "_gate_request",
        "_approve_hint",
        "_tier_gate",
        "_Grant",
        "_grant_decision",
        "_not_granted",
        "_gate_nonce",
        "_grant_human_answer",
        "_grant_earlier_rejection",
    )
    for name in names:
        assert getattr(engine, name) is getattr(engine_gates, name)
    assert hasattr(engine, "_decision_waker")
    assert not hasattr(engine_gates, "_decision_waker")


def test_gate_function_replacement_on_engine_reaches_moved_code(monkeypatch):
    """Replacing a moved function on ``engine`` is seen by callers inside ``engine_gates``."""
    from fabrikant import engine_gates
    from fabrikant.approval import ApprovalRequest

    calls = []
    approval = ApprovalRequest(reason="step", step="build")
    monkeypatch.setattr(engine, "_gate_request", lambda rn, appr, **_: calls.append(appr) or appr)
    monkeypatch.setattr(engine, "_persist", lambda *a, **k: calls.append("persist"))
    monkeypatch.setattr(engine, "_emit_approval", lambda *a, **k: calls.append("approval"))
    rn = SimpleNamespace(
        project="p",
        run_id="r1",
        record={"status": "running", "steps": []},
        ctx={},
        log=SimpleNamespace(event=lambda *a, **k: None),
        emit=lambda _msg: None,
    )
    engine_gates._pause_for_approval(rn, "build", approval, "waiting")  # type: ignore[arg-type]
    assert calls == [approval, "persist", "approval"]
    assert rn.record["status"] == "needs_approval"


def test_decision_waker_state_lives_on_engine(monkeypatch):
    """Setting or replacing the waker on ``engine`` is what the moved wake code reads."""
    from fabrikant import engine_gates
    from fabrikant.approval import ApprovalRequest
    from fabrikant.runmodel import DecisionStatus

    monkeypatch.setattr(engine, "_decision_waker", None)
    seen = []
    wake = lambda req: seen.append(req)  # noqa: E731
    engine_gates.set_decision_waker(wake)
    assert engine._decision_waker is wake

    req = SimpleNamespace(is_open=False, status=DecisionStatus.REJECTED, id="req-1")
    monkeypatch.setattr(engine_gates.decisions, "get", lambda _id: req)
    rn = SimpleNamespace(emit=lambda _msg, *_a: None)
    paused = {
        "status": "needs_approval",
        "approval": ApprovalRequest(reason="step", decision_request="req-1").to_dict(),
    }
    engine_gates._wake_if_decided(rn, paused)  # type: ignore[arg-type]
    assert seen == [req]

    replacement = lambda req: seen.append(("replacement", req))  # noqa: E731
    monkeypatch.setattr(engine, "_decision_waker", replacement)
    engine_gates._wake_if_decided(rn, paused)  # type: ignore[arg-type]
    assert seen[-1] == ("replacement", req)


def test_setup_and_step_helpers_reexported_identically():
    from fabrikant import engine_setup, engine_step

    setup_names = (
        "RunStart",
        "_Run",
        "_PauseTransitionPending",
        "_init_record",
        "_resume_point",
        "_wait_for_pause_transition",
        "_build_ctx",
        "_persist",
        "_persist_vars",
        "_scope_note",
        "_load_resume_snapshot",
        "_resolve_run_spec",
        "_check_run_env",
    )
    step_names = (
        "STEP_RESULT_FIELDS",
        "STEP_SKIPPED",
        "_ABORT_STATUS",
        "_FAILED_STEP_STATUSES",
        "_apply_extra_records",
        "_apply_base_record",
        "_stored_base_record",
        "_step_event_result",
        "_log_extra_record",
        "_log_extra_records",
        "_dispatch_step_with_extras",
        "_set_step_record",
        "_step_pass",
        "_step_fail",
        "_timeout_failure_result",
        "_executed_cmd",
        "_as_text",
        "_step_canceled",
        "_execute_step",
        "_skip_remaining",
        "_gate_fix_rounds",
        "_run_fix_session",
        "_copy_cancel_request_fields",
        "_cancel_requested",
        "_builtin_handlers",
        "_with_connection",
        "_dispatch_step",
    )
    for name in setup_names:
        assert getattr(engine, name) is getattr(engine_setup, name)
    for name in step_names:
        assert getattr(engine, name) is getattr(engine_step, name)


def test_setup_resume_snapshot_patch_on_engine_reaches_moved_code(monkeypatch):
    from fabrikant import engine_setup

    seen = []

    def load(project, resume_id):
        seen.append((project, resume_id))
        return {"loops": {}}

    monkeypatch.setattr(engine, "_load_resume_snapshot", load)
    spec, snapshot, restored = engine_setup._resolve_run_spec("p", "l", "r1")
    assert spec == {"loops": {}} and snapshot is None and restored is True
    assert seen == [("p", "r1")]


def test_cancel_check_patch_on_engine_reaches_moved_code(monkeypatch):
    from types import SimpleNamespace

    from fabrikant import engine_step

    calls = []
    monkeypatch.setattr(
        engine_step.cancellation,
        "current",
        lambda _project, _run_id: SimpleNamespace(check=lambda force: True),
    )
    monkeypatch.setattr(
        engine,
        "_copy_cancel_request_fields",
        lambda project, run_id, record: calls.append((project, run_id, record)),
    )
    rn: Any = SimpleNamespace(project="p", run_id="r1", record={})
    assert engine_step._cancel_requested(rn) is True
    assert calls == [("p", "r1", {})]


def test_caller_vars_filter_engine_only_keys():
    from fabrikant import checkpoint, connections, engine_setup
    from fabrikant.steps.pr_review import PENDING_FIX_CTX

    engine_only = sorted(checkpoint.ENGINE_ONLY_VARS)[0]
    assert engine_setup._caller_vars(
        {
            "decision_x": "forge",
            engine_only: "abc",
            PENDING_FIX_CTX: "fix",
            connections.BUILDER_CONNECTION_VAR: "conn",
            "root": "/elsewhere",
            "issue_number": 42,
        }
    ) == {"issue_number": "42"}


@pytest.mark.parametrize("resume", [False, True])
def test_spec_env_root_does_not_move_the_project_root(monkeypatch, tmp_path, resume):
    from fabrikant import engine_setup

    monkeypatch.setattr(engine_setup.config, "SCRATCH_DIR", tmp_path / "scratch")
    monkeypatch.setattr(engine, "_restore_pause_artifacts", lambda rn: None)
    project_root = tmp_path / "project"
    spec = {
        "root": project_root,
        "env": {"root": str(tmp_path / "elsewhere"), "OTHER": "1"},
        "loops": {"l": {"steps": []}},
    }
    rn: Any = SimpleNamespace(
        spec=spec,
        project="p",
        run_id="r1",
        trigger="manual",
        record={"vars": {"root": str(tmp_path / "stale")}},
        log=SimpleNamespace(event=lambda *a, **k: None),
        emit=lambda *a, **k: None,
        worktree=False,
    )
    ctx = engine_setup._build_ctx(rn, "l", "", resume, None)
    assert ctx["root"] == str(project_root)  # the report and state steps check their paths against it
    assert ctx["OTHER"] == "1"


@pytest.mark.parametrize("resume", [False, True])
def test_start_var_root_is_ignored_and_logged(monkeypatch, tmp_path, resume):
    from fabrikant import engine_setup

    monkeypatch.setattr(engine_setup.config, "SCRATCH_DIR", tmp_path / "scratch")
    monkeypatch.setattr(engine, "_restore_pause_artifacts", lambda rn: None)
    project_root = tmp_path / "project"
    spec = {
        "root": project_root,
        "env": {},
        "loops": {"l": {"steps": []}},
    }
    emitted: list[tuple[str, object]] = []
    rn: Any = SimpleNamespace(
        spec=spec,
        project="p",
        run_id="r1",
        trigger="manual",
        record={"vars": {"root": str(tmp_path / "stale")}},
        log=SimpleNamespace(event=lambda *a, **k: None),
        emit=lambda msg, *a, **k: emitted.append((msg, a[0] if a else k.get("level"))),
        worktree=False,
    )
    ctx = engine_setup._build_ctx(rn, "l", "", resume, {"root": str(tmp_path / "forged"), "OTHER": "1"})
    assert ctx["root"] == str(project_root)
    assert ctx["OTHER"] == "1"
    warnings = [(message, level) for message, level in emitted if level is engine_setup.Level.WARNING]
    assert len(warnings) == 1
    message, level = warnings[0]
    assert "root" in message and "ignor" in message.lower()
    assert level is engine_setup.Level.WARNING
    assert engine_setup._caller_vars({"root": "/forged", "OTHER": "1"}) == {"OTHER": "1"}


def test_resume_with_spec_root_var_does_not_warn(monkeypatch, tmp_path):
    from fabrikant import engine_setup

    monkeypatch.setattr(engine_setup.config, "SCRATCH_DIR", tmp_path / "scratch")
    monkeypatch.setattr(engine, "_restore_pause_artifacts", lambda rn: None)
    project_root = tmp_path / "project"
    spec = {
        "root": project_root,
        "env": {},
        "loops": {"l": {"steps": []}},
    }
    emitted: list[tuple[str, object]] = []
    rn: Any = SimpleNamespace(
        spec=spec,
        project="p",
        run_id="r1",
        trigger="manual",
        record={"vars": {"root": str(project_root)}},
        log=SimpleNamespace(event=lambda *a, **k: None),
        emit=lambda msg, *a, **k: emitted.append((msg, a[0] if a else k.get("level"))),
        worktree=False,
    )
    ctx = engine_setup._build_ctx(rn, "l", "", True, {"root": str(project_root)})
    assert ctx["root"] == str(project_root)
    assert not [message for message, level in emitted if level is engine_setup.Level.WARNING]


def test_step_error_traceback_reaches_the_failing_function(monkeypatch):
    from fabrikant import engine_step

    def failing_git_step(_ctx, _step):
        raise ValueError("boom")

    monkeypatch.setattr(engine, "_step_git", failing_git_step)
    lines = []
    rn: Any = SimpleNamespace(
        spec={},
        project="p",
        run_id="r1",
        ctx={},
        record={"steps": []},
        agent_sessions=[],
        step_offset=0,
        log=SimpleNamespace(event=lambda *a, **k: None),
        emit=lambda msg, *a: lines.append(msg),
    )
    assert engine_step._execute_step(rn, {"name": "ship", "type": "git"}, 1) == "error"
    assert any("failing_git_step" in line and "Traceback" in line for line in lines)


def test_setup_error_traceback_reaches_the_failing_function(monkeypatch):
    def failing_git_remote():
        raise ValueError("boom")

    def failing_fetch():
        failing_git_remote()

    def failing_ensure_worktree(_spec, _run_id):
        failing_fetch()

    monkeypatch.setattr(engine, "ensure_worktree", failing_ensure_worktree)
    lines: list[str] = []
    rn: Any = SimpleNamespace(
        spec={"root": "/tmp", "repo": "", "loops": {}},
        project="p",
        trigger="manual",
        run_id="r1",
        record={"steps": []},
        ctx={},
        worktree=True,
        log=SimpleNamespace(event=lambda *a, **k: None),
        emit=lambda msg, *a: lines.append(msg),
    )
    start = engine.RunStart(project_name="p", loop_name="loop")
    assert engine._execute_run(rn, {"steps": []}, start, 0, rn.record, rn.log, rn.emit) is None
    assert rn.record["status"] == "error"
    assert any("failing_git_remote" in line and "Traceback" in line for line in lines)
