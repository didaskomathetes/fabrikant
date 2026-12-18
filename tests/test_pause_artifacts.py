"""Pause artifacts (ADR 0075, #141.3): a gate pause stores workspace and agent state, a resume in a fresh
process restores both before continuing after the gate."""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
from types import SimpleNamespace

import pytest
from helpers import approve_gate
from test_engine_worktree import _setup

from fabrikant import agent_state, config, engine, pauseartifacts, runartifacts
from fabrikant.engine import run_loop
from fabrikant.i18n import t
from fabrikant.runartifacts import (
    AgentState,
    ArtifactKind,
    ArtifactStore,
    ArtifactStoreError,
    DirectoryStore,
    StoreName,
)

WORKSPACE = ArtifactKind.WORKSPACE_BUNDLE
AGENT_STATE = ArtifactKind.AGENT_STATE


@pytest.fixture(params=[StoreName.DIRECTORY, StoreName.DATABASE], ids=["directory", "database"])
def store(request, tmp_path, monkeypatch) -> ArtifactStore:
    monkeypatch.setenv(runartifacts.STORE_ENV, request.param.value)
    monkeypatch.setenv(runartifacts.DIR_ENV, str(tmp_path / "artifacts"))
    return runartifacts.configured_store()


def _log(runs_dir, name: str, rec: dict) -> str:
    return (runs_dir / name / f"{rec['id']}.log").read_text()


def _write_spec(projects_dir, tmp_path, name: str, steps: list[dict], *, worktree: bool = False) -> None:
    root = tmp_path / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    body = "\n".join("      - " + json.dumps(step) for step in steps)
    wt = f"    worktree: {str(worktree).lower()}\n"
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {root}\nloops:\n  s:\n{wt}    steps:\n{body}\n"
    )


def _restart_worktree(tmp_path, name: str, run_id: str) -> None:
    """Simulate a fresh process: the paused run's worktree is gone (and no stale git worktree entry remains)."""
    shutil.rmtree(tmp_path / "wt" / name / run_id)
    subprocess.run(
        ["git", "-C", str(tmp_path / "repo"), "worktree", "prune"], check=True, capture_output=True, text=True
    )


def test_pause_then_restart_restores_workspace_and_agent_state(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    work = {
        "name": "w",
        "type": "shell",
        "cmd": (
            "git checkout -q -b work && echo committed > a.txt && git add a.txt && git commit -qm work && "
            'echo dirty > b.txt && mkdir -p state && printf \'{"42": "sha42"}\\n\' > state/reviewed-prs.json && '
            "ln -s a.txt link.txt"
        ),
    }
    gate = {
        "name": "gate",
        "type": "shell",
        "approval": True,
        "cmd": (
            'test "$(git rev-parse --abbrev-ref HEAD)" = work && '
            'test "$(cat a.txt)" = committed && test "$(cat b.txt)" = dirty && '
            'test "$(readlink link.txt)" = a.txt && grep -q sha42 state/reviewed-prs.json'
        ),
    }
    name = _setup(projects_dir, tmp_path, monkeypatch, f"- {json.dumps(work)}\n- {json.dumps(gate)}", name="pause")
    paused = run_loop(name, "s")
    assert paused["status"] == "needs_approval", _log(runs_dir, name, paused)
    assert store.exists(name, paused["id"], WORKSPACE)
    assert store.exists(name, paused["id"], AGENT_STATE)

    # A fresh process has no worktree; the shared agent state may also have moved on meanwhile.
    _restart_worktree(tmp_path, name, paused["id"])
    shared = agent_state.shared_dir(name) / "reviewed-prs.json"
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_text(json.dumps({"99": "other"}))

    approve_gate(name, paused["id"])
    resumed = run_loop(name, "s", resume_id=paused["id"])

    assert resumed["status"] == "pass", _log(runs_dir, name, resumed)
    log = _log(runs_dir, name, resumed)
    assert t("engine.pause_artifacts_saved", run_id=paused["id"]) in log
    assert t("engine.pause_artifacts_restored", run_id=paused["id"]) in log
    # The local paused state (42) won over the shared state changed meanwhile (99), then merged back.
    assert json.loads(shared.read_text()) == {"99": "other", "42": "sha42"}


def test_pause_stores_and_restores_agent_session_ids(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    steps = "- {name: w, type: shell, cmd: 'true'}\n- {name: gate, type: shell, cmd: 'true', approval: true}"
    name = _setup(projects_dir, tmp_path, monkeypatch, steps, name="session")
    real_dispatch = engine._dispatch_step

    def dispatch(ctx, step, emit):
        res = real_dispatch(ctx, step, emit)
        if step.get("name") == "w":
            res = {**res, "agent_session": "ses-1"}
        return res

    monkeypatch.setattr(engine, "_dispatch_step", dispatch)
    seen: list[tuple[bool, list[str]]] = []
    real_steps = engine._run_steps

    def capture(rn, loop, start_i, resuming):
        result = real_steps(rn, loop, start_i, resuming)
        seen.append((resuming, list(rn.agent_sessions)))
        return result

    monkeypatch.setattr(engine, "_run_steps", capture)

    paused = run_loop(name, "s")
    assert paused["status"] == "needs_approval"
    assert seen == [(False, ["ses-1"])]
    state = pauseartifacts.load_agent_state(name, paused["id"], store)
    assert state == AgentState(session_ids=("ses-1",))

    approve_gate(name, paused["id"])
    resumed = run_loop(name, "s", resume_id=paused["id"])

    assert resumed["status"] == "pass", _log(runs_dir, name, resumed)
    assert seen == [(False, ["ses-1"]), (True, ["ses-1"])]


def test_worktree_free_pause_restores_scratch_workspace(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    _write_spec(
        projects_dir,
        tmp_path,
        "scratch_artifacts",
        [
            {"name": "w", "type": "shell", "cmd": "printf 'remember\\n' > note.txt"},
            {"name": "gate", "type": "shell", "approval": True, "cmd": 'test "$(cat note.txt)" = remember'},
        ],
        worktree=False,
    )
    paused = run_loop("scratch_artifacts", "s")
    assert paused["status"] == "needs_approval", _log(runs_dir, "scratch_artifacts", paused)
    assert not (config.SCRATCH_DIR / paused["id"]).exists()  # scratch dirs are cleaned on pause

    approve_gate("scratch_artifacts", paused["id"])
    resumed = run_loop("scratch_artifacts", "s", resume_id=paused["id"])

    assert resumed["status"] == "pass", _log(runs_dir, "scratch_artifacts", resumed)


def test_corrupt_workspace_artifact_is_logged_and_existing_worktree_kept(
    runs_dir, projects_dir, tmp_path, monkeypatch, store
):
    name = _setup(
        projects_dir,
        tmp_path,
        monkeypatch,
        "- {name: w, type: shell, cmd: 'echo pre > pre.txt'}\n"
        "- {name: gate, type: shell, approval: true, cmd: 'test -f pre.txt'}",
        name="corrupt",
    )
    paused = run_loop(name, "s")
    store.put(name, paused["id"], WORKSPACE, b"not a workspace bundle")
    approve_gate(name, paused["id"])

    resumed = run_loop(name, "s", resume_id=paused["id"])

    assert resumed["status"] == "pass", _log(runs_dir, name, resumed)
    assert "invalid workspace bundle" in _log(runs_dir, name, resumed)


def test_pause_artifact_store_failure_is_logged_and_pause_succeeds(
    runs_dir, projects_dir, tmp_path, monkeypatch, store
):
    name = _setup(
        projects_dir,
        tmp_path,
        monkeypatch,
        "- {name: gate, type: shell, cmd: 'true', approval: true}",
        name="store_fail",
    )

    def boom(*a, **k):
        raise ArtifactStoreError("store down")

    monkeypatch.setattr(runartifacts, "configured_store", boom)
    paused = run_loop(name, "s")

    assert paused["status"] == "needs_approval"
    assert t("engine.pause_artifacts_failed", error="store down") in _log(runs_dir, name, paused)


def test_pause_artifact_module_save_and_load_edge_cases(tmp_path, monkeypatch):
    store = DirectoryStore(tmp_path / "artifacts")
    messages: list[str] = []
    saved = pauseartifacts.save_pause_artifacts(
        "proj",
        "run-1",
        None,
        store,
        agent_state=AgentState(session_ids=("s1",)),
        emit=messages.append,
        messages=("saved {run_id}", "failed {error}"),
    )
    assert saved is True
    assert messages == ["saved run-1"]
    assert pauseartifacts.load_agent_state("proj", "run-1", store) == AgentState(session_ids=("s1",))
    assert pauseartifacts.load_agent_state("proj", "missing", store) is None
    store.put("proj", "run-bad", AGENT_STATE, b"not json")
    assert pauseartifacts.load_agent_state("proj", "run-bad", store) is None
    assert pauseartifacts.restore_workspace("proj", "missing", tmp_path, store) is False

    def fail_put(*_a, **_k):
        raise ArtifactStoreError("disk full")

    monkeypatch.setattr(store, "put", fail_put)
    messages.clear()
    base = tmp_path / "base"
    base.mkdir()
    (base / "file.txt").write_text("x")
    assert (
        pauseartifacts.save_pause_artifacts(
            "proj", "run-2", base, store, emit=messages.append, messages=("saved {run_id}", "failed {error}")
        )
        is False
    )
    assert messages == ["failed disk full", "failed disk full"]


def test_workspace_bundle_roundtrip_and_invalid_payloads(tmp_path, monkeypatch):
    store = DirectoryStore(tmp_path / "artifacts")
    src = tmp_path / "src"
    (src / "state").mkdir(parents=True)
    (src / "a.txt").write_text("a")
    (src / "state" / "x.json").write_text("{}")
    os.symlink("a.txt", src / "link")
    data = pauseartifacts.workspace_bundle("proj", "run-1", src)
    store.put("proj", "run-1", WORKSPACE, data)
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "old.txt").write_text("old")

    assert pauseartifacts.restore_workspace("proj", "run-1", dest, store) is True
    assert (dest / "a.txt").read_text() == "a"
    assert (dest / "state" / "x.json").read_text() == "{}"
    assert os.readlink(dest / "link") == "a.txt"
    assert not (dest / "old.txt").exists()

    monkeypatch.setattr(
        pauseartifacts,
        "workspace_bundle",
        lambda *a, **k: (_ for _ in ()).throw(pauseartifacts.GitError("git failed", "")),
    )
    messages: list[str] = []
    assert (
        pauseartifacts.save_pause_artifacts(
            "proj",
            "run-git-fail",
            src,
            store,
            emit=messages.append,
            messages=("saved {run_id}", "failed {error}"),
        )
        is False
    )
    assert messages and "git failed" in messages[0]


@pytest.mark.parametrize(
    "raw",
    [
        b"short",
        struct.pack(">I", 100) + b"x",
        struct.pack(">I", 4) + b"{bad" + struct.pack(">I", 0),
        struct.pack(">I", 4) + b"null" + struct.pack(">I", 0),
        struct.pack(">I", 2) + b"{}" + struct.pack(">I", 5) + b"ab",
    ],
)
def test_restore_rejects_invalid_workspace_bundle(tmp_path, raw):
    store = DirectoryStore(tmp_path / "artifacts")
    store.put("proj", "run-1", WORKSPACE, raw)
    with pytest.raises(ArtifactStoreError):
        pauseartifacts.restore_workspace("proj", "run-1", tmp_path, store)


def test_restore_helper_logs_store_error(tmp_path, monkeypatch):
    msgs: list[str] = []
    rn = SimpleNamespace(project="proj", run_id="run-1", base=tmp_path, emit=msgs.append, agent_sessions=[])
    monkeypatch.setattr(
        runartifacts, "configured_store", lambda *a, **k: (_ for _ in ()).throw(ArtifactStoreError("no store"))
    )

    assert engine._restore_pause_artifacts(rn) is False  # type: ignore[arg-type]
    assert any("no store" in msg for msg in msgs)


def test_restore_helper_logs_agent_state_error(tmp_path, monkeypatch, store):
    msgs: list[str] = []
    rn = SimpleNamespace(project="proj", run_id="run-1", base=tmp_path, emit=msgs.append, agent_sessions=[])
    monkeypatch.setattr(
        pauseartifacts, "load_agent_state", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("state boom"))
    )

    assert engine._restore_pause_artifacts(rn) is False  # type: ignore[arg-type]
    assert any("state boom" in msg for msg in msgs)
