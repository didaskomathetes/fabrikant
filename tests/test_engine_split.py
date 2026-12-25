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
