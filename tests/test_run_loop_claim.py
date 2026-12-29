"""Issue #72: with ``claim=True`` the exported ``run_loop`` claims and releases its own run slot, while explicit held and
nested-hotfix callers skip the claim."""

from __future__ import annotations

import functools
import json
import logging
import threading

import pytest
from helpers import approve_gate

from fabrikant import RunRefusedError, engine, engine_worker, replay, runs
from fabrikant.cli import _wake_sync
from fabrikant.decisions import service
from fabrikant.failures import SetupError

PROJECT = "claimloop"
run_loop = functools.partial(engine.run_loop, claim=True)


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


def test_nested_under_refuses_a_parent_run_that_is_not_executing(runs_dir, projects_dir, tmp_path, monkeypatch):
    _write_spec(projects_dir, tmp_path, {"work": _work_loop()})
    dispatched: list = []
    monkeypatch.setattr(engine_worker, "run_request", lambda *a, **k: dispatched.append((a, k)))

    with pytest.raises(RunRefusedError):
        run_loop(PROJECT, "work", initial_vars={"pr_number": "7"}, nested_under="not-running")

    assert dispatched == []
    assert runs.list_runs(PROJECT) == []


def test_nested_under_refuses_a_parent_run_that_has_finished(runs_dir, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, {"work": _work_loop()})
    parent = run_loop(PROJECT, "work", initial_vars={"pr_number": "7"})
    assert parent["status"] == "pass"

    with pytest.raises(RunRefusedError):
        run_loop(PROJECT, "work", initial_vars={"pr_number": "8"}, nested_under=parent["id"])

    assert [r["id"] for r in runs.list_runs(PROJECT)] == [parent["id"]]


def test_nested_alert_route_parent_on_main_thread_runs_hotfix_on_worker_thread(
    runs_dir, projects_dir, tmp_path, monkeypatch
):
    _write_spec(
        projects_dir,
        tmp_path,
        {
            "triage": {"steps": [{"name": "route", "type": "alert_route", "routes": {"bug": "hotfix"}}]},
            "hotfix": {"steps": [{"name": "s", "type": "shell", "cmd": "true"}]},
        },
    )
    threads: list[str] = []

    def hotfix_shell(ctx, step, emit):
        threads.append(threading.current_thread().name)
        return {"ok": True, "summary": "ok"}

    monkeypatch.setattr(engine, "_step_shell", hotfix_shell)
    # Execute the parent on this (main) thread like the run-job entry point, so the nested
    # hotfix is dispatched to a worker thread instead of running inline.
    engine._enter_launcher_runner()
    try:
        triage = run_loop(PROJECT, "triage", initial_vars={"category": "bug"})
    finally:
        engine._leave_launcher_runner()

    assert triage["status"] == "pass", triage
    assert len(threads) == 1 and threads[0].startswith("fabrikant-worker-")
    assert runs.slot_snapshot()["active"] == []


def test_resume_from_another_thread_while_run_executes_still_needs_its_own_claim(
    runs_dir, projects_dir, tmp_path, monkeypatch
):
    _write_spec(projects_dir, tmp_path, {"work": _work_loop()})
    started, finish = threading.Event(), threading.Event()

    def blocking_shell(ctx, step, emit):
        started.set()
        assert finish.wait(5)
        return {"ok": True, "summary": "ok"}

    monkeypatch.setattr(engine, "_step_shell", blocking_shell)
    parent: list[dict] = []
    errors: list[BaseException] = []

    def run_parent() -> None:
        try:
            parent.append(run_loop(PROJECT, "work", run_id="running-parent", initial_vars={"pr_number": "7"}))
        except BaseException as e:  # noqa: BLE001 - surfaced by the assertions below
            errors.append(e)

    thread = threading.Thread(target=run_parent)
    thread.start()
    try:
        assert started.wait(5)
        with pytest.raises(RunRefusedError):
            run_loop(PROJECT, "work", resume_id="running-parent", initial_vars={"pr_number": "7"})
    finally:
        finish.set()
        thread.join(timeout=5)

    assert not thread.is_alive() and not errors
    assert parent and parent[0]["status"] == "pass"
    assert runs.slot_snapshot()["active"] == []


def test_nested_alert_route_still_runs_at_the_project_limit(runs_dir, projects_dir, tmp_path, monkeypatch):
    root = tmp_path / "root-alert"
    root.mkdir()
    (projects_dir / f"{PROJECT}.fabrikant.yaml").write_text(
        json.dumps(
            {
                "name": PROJECT,
                "root": str(root),
                "max_parallel": 1,
                "loops": {
                    "triage": {
                        "steps": [
                            {"name": "route", "type": "alert_route", "routes": {"bug": "hotfix"}},
                        ]
                    },
                    "hotfix": {
                        "steps": [
                            {"name": "s", "type": "shell", "cmd": "true"},
                        ]
                    },
                },
            }
        )
    )
    ran: list[bool] = []
    assert runs.max_parallel_for(PROJECT) == 1  # no repo: fixed at 1 (ADR 0028), stated explicitly in the spec

    def hotfix_shell(ctx, step, emit):
        # The triage run already holds the project's only slot while its hotfix starts nested.
        assert runs.slot_snapshot()["slots_used"][PROJECT] == 1
        ran.append(runs.claim_run(PROJECT, "other") is None)
        return {"ok": True, "summary": "ok"}

    monkeypatch.setattr(engine, "_step_shell", hotfix_shell)

    triage = run_loop(PROJECT, "triage", initial_vars={"category": "bug"})

    assert triage["status"] == "pass", triage
    assert ran == [True]
    assert sorted(r["status"] for r in runs.list_runs(PROJECT)) == ["pass", "pass"]
    assert runs.slot_snapshot()["active"] == []


def test_wake_sync_prints_refusal_when_the_run_slot_is_occupied(runs_dir, projects_dir, tmp_path, monkeypatch, capsys):
    _write_spec(
        projects_dir,
        tmp_path,
        {
            "work": {
                "worktree": False,
                "max_parallel": 1,
                "steps": [{"type": "shell", "name": "s", "cmd": "true", "approval": True}],
            }
        },
    )
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    paused = run_loop(PROJECT, "work", initial_vars={"pr_number": "7"})
    assert paused["status"] == "needs_approval"
    request_id = paused["approval"]["decision_request"]
    approve_gate(PROJECT, paused["id"])
    held = runs.claim_run(PROJECT, "work", {"pr_number": "8"})
    assert held is not None
    try:
        _wake_sync(service.get(request_id))
    finally:
        held.release()

    out = capsys.readouterr().out
    assert "parallel-run limit reached" in out and "work" in out
    assert runs.get_run(paused["id"], PROJECT)["status"] == "needs_approval"
    assert [r["id"] for r in runs.list_runs(PROJECT)] == [paused["id"]]


@pytest.mark.parametrize("claim", [None, False])
def test_run_loop_without_claim_starts_at_a_full_limit(runs_dir, projects_dir, tmp_path, monkeypatch, caplog, claim):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    _write_spec(projects_dir, tmp_path, {"work": _work_loop(max_parallel=1)})
    held = runs.claim_run(PROJECT, "work", {"pr_number": "7"})
    assert held is not None
    try:
        with caplog.at_level(logging.WARNING, logger="fabrikant.engine"):
            rec = engine.run_loop(PROJECT, "work", initial_vars={"pr_number": "7"}, claim=claim)
    finally:
        held.release()
    assert rec["status"] == "pass"
    assert any("claim=True" in r.getMessage() for r in caplog.records) is (claim is None)


def test_replay_takes_a_slot(runs_dir, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, {"work": _work_loop(max_parallel=1)})
    original = run_loop(PROJECT, "work", initial_vars={"pr_number": "7"})
    held = runs.claim_run(PROJECT, "work", {"pr_number": "8"})
    assert held is not None
    try:
        with pytest.raises(RunRefusedError):
            replay.replay_run(original["id"], project=PROJECT)
    finally:
        held.release()
