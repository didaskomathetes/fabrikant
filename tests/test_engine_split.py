"""Engine split: the extracted modules keep resolving through ``fabrikant.engine``.

Covers the re-export identity, the worker-state aliasing (tests rebind/patch
``engine._queued_triggers`` etc.) and the checkpoint glue resolving its sibling
helpers through the engine module (so ``engine._merge_agent_state`` patches apply).
"""

from types import SimpleNamespace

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
