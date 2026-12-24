"""Pause artifacts (ADR 0075, #141.3): a gate pause stores workspace and agent state, a resume in a fresh
process restores both before continuing after the gate."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers import approve_gate, put_run, stored_run
from test_engine_worktree import _setup

from fabrikant import agent_state, checkpoint, config, engine, pauseartifacts, runartifacts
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
    shared.write_text(json.dumps({"42": "newer", "99": "other"}))

    approve_gate(name, paused["id"])
    resumed = run_loop(name, "s", resume_id=paused["id"])

    assert resumed["status"] == "pass", _log(runs_dir, name, resumed)
    log = _log(runs_dir, name, resumed)
    assert t("engine.pause_artifacts_saved", run_id=paused["id"]) in log
    assert t("engine.pause_artifacts_restored", run_id=paused["id"]) in log
    # The paused workspace still holds its local state (the gate checked sha42), but the pause merge made that
    # local version the snapshot, so resuming does not overwrite the newer shared value (issue #50).
    assert json.loads(shared.read_text()) == {"42": "newer", "99": "other"}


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
    expected = t("engine.pause_artifacts_restore_failed", error=t("pauseartifacts.workspace_digest_mismatch"))
    assert expected in _log(runs_dir, name, resumed)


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
        struct.pack(">I", 100) + b"12345",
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


def test_workspace_bundle_does_not_snapshot_enclosing_source_checkout(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    (checkout / "source.txt").write_text("source")
    scratch = checkout / "scratch" / "run-1"
    scratch.mkdir(parents=True)
    (scratch / "only.txt").write_text("only")
    store = DirectoryStore(tmp_path / "artifacts")
    store.put("proj", "run-1", WORKSPACE, pauseartifacts.workspace_bundle("proj", "run-1", scratch))
    dest = tmp_path / "dest"
    dest.mkdir()

    assert pauseartifacts.restore_workspace("proj", "run-1", dest, store) is True
    assert (dest / "only.txt").read_text() == "only"
    assert not (dest / "source.txt").exists()
    assert not (dest / ".git").exists()


def test_restore_corrupt_archive_keeps_worktree_and_branch(tmp_path):
    base = tmp_path / "worktree"
    base.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(base)], check=True)
    subprocess.run(["git", "-C", str(base), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(base), "config", "user.name", "t"], check=True)
    (base / "keep.txt").write_text("keep")
    subprocess.run(["git", "-C", str(base), "add", "."], check=True)
    subprocess.run(["git", "-C", str(base), "commit", "-qm", "base"], check=True)
    subprocess.run(["git", "-C", str(base), "checkout", "-q", "-b", "work"], check=True)
    (base / "pre.txt").write_text("pre")
    subprocess.run(["git", "-C", str(base), "add", "pre.txt"], check=True)
    subprocess.run(["git", "-C", str(base), "commit", "-qm", "work"], check=True)
    (base / "untracked.txt").write_text("local")

    def git_out(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(base), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    head = git_out("rev-parse", "HEAD")
    meta = json.dumps({"head": head, "branch": "work"}).encode()
    raw = struct.pack(">I", len(meta)) + meta + struct.pack(">I", 0) + b"not a gzip tar"
    store = DirectoryStore(tmp_path / "artifacts")
    store.put("proj", "run-1", WORKSPACE, raw)

    with pytest.raises(ArtifactStoreError) as exc:
        pauseartifacts.restore_workspace("proj", "run-1", base, store)
    assert str(exc.value).startswith(t("pauseartifacts.workspace_invalid_detail", error="").strip())

    assert git_out("rev-parse", "--abbrev-ref", "HEAD") == "work"
    assert git_out("rev-parse", "HEAD") == head
    assert (base / "pre.txt").read_text() == "pre"
    assert (base / "untracked.txt").read_text() == "local"


def test_workspace_bundle_roundtrips_symlinked_directory(tmp_path):
    src = tmp_path / "src"
    (src / "real").mkdir(parents=True)
    (src / "real" / "inner.txt").write_text("inner")
    os.symlink("real", src / "linked")
    store = DirectoryStore(tmp_path / "artifacts")
    store.put("proj", "run-1", WORKSPACE, pauseartifacts.workspace_bundle("proj", "run-1", src))
    dest = tmp_path / "dest"
    dest.mkdir()

    assert pauseartifacts.restore_workspace("proj", "run-1", dest, store) is True
    assert (dest / "linked").is_symlink()
    assert os.readlink(dest / "linked") == "real"
    assert (dest / "linked" / "inner.txt").read_text() == "inner"


def test_pause_and_resume_preserve_checkpoint_ctx_vars(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    steps = "- {name: w, type: shell, cmd: 'true'}\n- {name: gate, type: shell, cmd: 'true', approval: true}"
    name = _setup(projects_dir, tmp_path, monkeypatch, steps, name="checkpoint_vars")
    wanted = {"checkpoint": "c" * 40, "checkpoint_onto": "b" * 40, "checkpoint_source": "s" * 40}
    real_dispatch = engine._dispatch_step
    seen: list[tuple[str, dict[str, str]]] = []

    def dispatch(ctx, step, emit):
        if step.get("name") == "w":
            ctx.update(wanted)
        seen.append((str(step.get("name")), {k: str(v) for k, v in ctx.items() if k in checkpoint.ENGINE_ONLY_VARS}))
        return real_dispatch(ctx, step, emit)

    monkeypatch.setattr(engine, "_dispatch_step", dispatch)
    paused = run_loop(name, "s")
    assert paused["status"] == "needs_approval"
    assert not (set(wanted) & set(paused.get("vars") or {}))
    state = pauseartifacts.load_agent_state(name, paused["id"], store)
    assert state is not None
    assert pauseartifacts.checkpoint_vars(state.checkpoints) == wanted

    approve_gate(name, paused["id"])
    resumed = run_loop(name, "s", resume_id=paused["id"])

    assert resumed["status"] == "pass", _log(runs_dir, name, resumed)
    gate_ctx = [ctx for step, ctx in seen if step == "gate"]
    assert gate_ctx == [wanted]


def test_pause_record_names_store_and_digests_and_rejects_tampering(
    runs_dir, projects_dir, tmp_path, monkeypatch, store
):
    name = _setup(
        projects_dir,
        tmp_path,
        monkeypatch,
        "- {name: w, type: shell, cmd: 'echo pre > pre.txt'}\n"
        "- {name: gate, type: shell, approval: true, cmd: 'test -f pre.txt'}",
        name="pause_record",
    )
    paused = run_loop(name, "s")
    assert paused["status"] == "needs_approval"
    workspace = store.get(name, paused["id"], WORKSPACE)
    agent = store.get(name, paused["id"], AGENT_STATE)
    assert paused["pause_store"] == store.name.value
    assert paused["pause_digest"] == hashlib.sha256(workspace).hexdigest()
    assert paused["agent_state_digest"] == hashlib.sha256(agent).hexdigest()
    stored = stored_run(paused["id"], name)
    assert stored["pause_store"] == store.name.value
    assert stored["pause_digest"] == paused["pause_digest"]
    assert stored["agent_state_digest"] == paused["agent_state_digest"]

    store.put(name, paused["id"], WORKSPACE, b"tampered")
    approve_gate(name, paused["id"])
    resumed = run_loop(name, "s", resume_id=paused["id"])

    assert resumed["status"] == "pass", _log(runs_dir, name, resumed)
    log = _log(runs_dir, name, resumed)
    expected = t("engine.pause_artifacts_restore_failed", error=t("pauseartifacts.workspace_digest_mismatch"))
    assert expected in log


def test_restore_helper_uses_recorded_store_and_restored_checkpoints(tmp_path, monkeypatch):
    monkeypatch.setenv(runartifacts.STORE_ENV, StoreName.DIRECTORY.value)
    monkeypatch.setenv(runartifacts.DIR_ENV, str(tmp_path / "artifacts"))
    store = runartifacts.configured_store()
    src = tmp_path / "src"
    src.mkdir()
    (src / "note.txt").write_text("saved")
    fields: dict[str, str] = {}
    assert pauseartifacts.save_pause_artifacts(
        "proj",
        "run-1",
        src,
        store,
        agent_state=AgentState(("ses-1",), ("checkpoint=abc", "unknown=x")),
        fields=fields,
    )
    assert fields[pauseartifacts.STORE_FIELD] == store.name.value
    monkeypatch.setattr(
        runartifacts, "configured_store", lambda *a, **k: (_ for _ in ()).throw(ArtifactStoreError("configured"))
    )
    dest = tmp_path / "dest"
    dest.mkdir()
    rn = SimpleNamespace(
        project="proj",
        run_id="run-1",
        base=dest,
        record=dict(fields),
        emit=lambda *_: None,
        agent_sessions=[],
        worktree=False,
    )

    assert engine._restore_pause_artifacts(rn) is True  # type: ignore[arg-type]
    assert (dest / "note.txt").read_text() == "saved"
    assert rn.agent_sessions == ["ses-1"]
    assert rn.restored_checkpoints == {"checkpoint": "abc"}


def test_artifact_digest_mismatch_is_refused(tmp_path):
    store = DirectoryStore(tmp_path / "artifacts")
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("a")
    fields: dict[str, str] = {}
    assert pauseartifacts.save_pause_artifacts(
        "proj", "run-1", src, store, agent_state=AgentState(("ses-1",)), fields=fields
    )
    store.put("proj", "run-1", AGENT_STATE, b"not json")
    with pytest.raises(ArtifactStoreError, match=re.escape(t("pauseartifacts.agent_state_digest_mismatch"))):
        pauseartifacts.load_agent_state(
            "proj", "run-1", store, expected_digest=fields[pauseartifacts.AGENT_DIGEST_FIELD]
        )
    store.put("proj", "run-1", WORKSPACE, b"tampered")
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(ArtifactStoreError, match=re.escape(t("pauseartifacts.workspace_digest_mismatch"))):
        pauseartifacts.restore_workspace(
            "proj", "run-1", dest, store, expected_digest=fields[pauseartifacts.DIGEST_FIELD]
        )
    assert not list(dest.iterdir())


def _tar_bundle(members: list[tarfile.TarInfo], files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for info in members:
            tar.addfile(info, io.BytesIO(files[info.name]) if info.name in files else None)
    meta = json.dumps({"head": "", "branch": ""}).encode()
    return struct.pack(">I", len(meta)) + meta + struct.pack(">I", 0) + buf.getvalue()


def test_workspace_bundle_omits_git_directory(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "tracked.txt").write_text("x")
    store = DirectoryStore(tmp_path / "artifacts")
    store.put("proj", "run-1", WORKSPACE, pauseartifacts.workspace_bundle("proj", "run-1", repo))
    dest = tmp_path / "dest"
    dest.mkdir()

    assert pauseartifacts.restore_workspace("proj", "run-1", dest, store) is True
    assert (dest / "tracked.txt").read_text() == "x"
    assert not (dest / ".git").exists()


def test_restore_skips_dangerous_archive_members(tmp_path):
    ok = b"ok"
    members = [
        tarfile.TarInfo(".git/config"),
        tarfile.TarInfo("../evil"),
        tarfile.TarInfo("ok.txt"),
    ]
    members[-1].size = len(ok)
    raw = _tar_bundle(members, {"ok.txt": ok})
    store = DirectoryStore(tmp_path / "artifacts")
    store.put("proj", "run-1", WORKSPACE, raw)
    dest = tmp_path / "dest"
    dest.mkdir()

    assert pauseartifacts.restore_workspace("proj", "run-1", dest, store) is True
    assert (dest / "ok.txt").read_text() == "ok"
    assert not (dest / ".git").exists()
    assert not (tmp_path / "evil").exists()


def test_restore_rejects_archive_member_escaping_through_symlink(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    data = b"evil"
    link = tarfile.TarInfo("link")
    link.type = tarfile.SYMTYPE
    link.linkname = str(outside)
    evil = tarfile.TarInfo("link/evil.txt")
    evil.size = len(data)
    raw = _tar_bundle([link, evil], {"link/evil.txt": data})
    store = DirectoryStore(tmp_path / "artifacts")
    store.put("proj", "run-1", WORKSPACE, raw)
    dest = tmp_path / "dest"
    dest.mkdir()

    with pytest.raises(ArtifactStoreError, match=re.escape(t("pauseartifacts.workspace_path_escape"))):
        pauseartifacts.restore_workspace("proj", "run-1", dest, store)
    assert not (outside / "evil.txt").exists()


def test_record_pause_fields_handles_empty_and_store_errors(tmp_path, monkeypatch):
    from fabrikant import engine_checkpoint

    messages: list[str] = []
    rn = SimpleNamespace(project="proj", run_id="run-1", record={}, emit=messages.append)
    store = DirectoryStore(tmp_path / "artifacts")
    assert engine_checkpoint._record_pause_fields(rn, store, {}) is True  # type: ignore[arg-type]

    def boom(*_a, **_k):
        raise RuntimeError("record down")

    monkeypatch.setattr(engine_checkpoint, "STORE", SimpleNamespace(update_fields=boom))
    assert engine_checkpoint._record_pause_fields(rn, store, {pauseartifacts.STORE_FIELD: "directory"}) is False  # type: ignore[arg-type]
    assert messages == [t("engine.pause_artifacts_failed", error="record down")]
    assert rn.record == {}


def test_reject_paused_run_deletes_pause_artifacts(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    from fabrikant.engine import reject_run

    name = _setup(
        projects_dir, tmp_path, monkeypatch, "- {name: gate, type: shell, cmd: 'true', approval: true}", name="rej_art"
    )
    paused = run_loop(name, "s")
    assert paused["status"] == "needs_approval"
    assert store.exists(name, paused["id"], WORKSPACE)
    assert store.exists(name, paused["id"], AGENT_STATE)

    lines: list[str] = []
    rejected = reject_run(name, stored_run(paused["id"], name), "tester", lines.append, note="no")

    assert rejected["status"] == "rejected"
    assert not store.exists(name, paused["id"], WORKSPACE)
    assert not store.exists(name, paused["id"], AGENT_STATE)
    assert rejected["pause_store"] == "" and rejected["pause_digest"] == ""
    assert rejected["agent_state_digest"] == ""
    stored = stored_run(paused["id"], name)
    assert stored["pause_store"] == "" and stored["pause_digest"] == ""
    assert stored["agent_state_digest"] == ""


def test_cancel_paused_run_deletes_pause_artifacts(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    from fabrikant import cancellation

    name = _setup(
        projects_dir, tmp_path, monkeypatch, "- {name: gate, type: shell, cmd: 'true', approval: true}", name="can_art"
    )
    paused = run_loop(name, "s")
    assert paused["status"] == "needs_approval"
    assert store.exists(name, paused["id"], WORKSPACE)
    assert store.exists(name, paused["id"], AGENT_STATE)

    canceled = cancellation.request_cancel(name, paused["id"], actor="ann")

    assert canceled["status"] == "canceled"
    assert not store.exists(name, paused["id"], WORKSPACE)
    assert not store.exists(name, paused["id"], AGENT_STATE)
    stored = stored_run(paused["id"], name)
    assert stored["pause_store"] == "" and stored["pause_digest"] == ""
    assert stored["agent_state_digest"] == ""


def test_orphan_sweep_removes_pause_artifacts_of_finished_run(runs_dir, projects_dir, tmp_path, monkeypatch, store):
    from fabrikant.scheduler import Scheduler

    name = _setup(
        projects_dir,
        tmp_path,
        monkeypatch,
        "- {name: gate, type: shell, cmd: 'true', approval: true}",
        name="sweep_run",
    )
    paused = run_loop(name, "s")
    approve_gate(name, paused["id"])
    resumed = run_loop(name, "s", resume_id=paused["id"])
    assert resumed["status"] == "pass", _log(runs_dir, name, resumed)
    assert store.exists(name, paused["id"], WORKSPACE)
    assert store.exists(name, paused["id"], AGENT_STATE)

    Scheduler._sweep_orphan_artifacts()

    assert not store.exists(name, paused["id"], WORKSPACE)
    assert not store.exists(name, paused["id"], AGENT_STATE)
    stored = stored_run(paused["id"], name)
    assert stored["pause_store"] == "" and stored["pause_digest"] == ""
    assert stored["agent_state_digest"] == ""


def test_orphan_sweep_keeps_active_and_failed_checkpoints_and_cleans_terminal_artifacts(runs_dir, monkeypatch, store):
    from fabrikant.runstore import STORE
    from fabrikant.scheduler import Scheduler

    put_run("p", {"id": "wait", "project": "p", "loop": "l", "status": "needs_approval"})
    put_run(
        "p",
        {
            "id": "done",
            "project": "p",
            "loop": "l",
            "status": "pass",
            "pause_store": store.name.value,
            "pause_digest": "d",
            "agent_state_digest": "a",
        },
    )
    put_run("p", {"id": "failed", "project": "p", "loop": "l", "status": "fail"})
    for run_id in ("wait", "done", "failed"):
        store.put("p", run_id, WORKSPACE, b"ws")
        store.put("p", run_id, AGENT_STATE, b"state")
        store.put("p", run_id, runartifacts.ArtifactKind.CHECKPOINT, b"ckpt")
        store.put("p", run_id, runartifacts.step_kind("coverage"), b"cov")

    Scheduler._sweep_orphan_artifacts()

    for kind in (WORKSPACE, AGENT_STATE, runartifacts.ArtifactKind.CHECKPOINT, runartifacts.step_kind("coverage")):
        assert store.exists("p", "wait", kind)  # still waiting at a gate: not an orphan
        assert not store.exists("p", "done", kind)  # terminal, non-failed: all artifacts gone
    assert not store.exists("p", "failed", WORKSPACE)
    assert not store.exists("p", "failed", AGENT_STATE)
    assert not store.exists("p", "failed", runartifacts.step_kind("coverage"))
    assert store.exists("p", "failed", runartifacts.ArtifactKind.CHECKPOINT)  # retry resumes from it
    done = STORE.get_record("done", "p")
    assert done is not None and done["pause_store"] == "" and done["pause_digest"] == ""


def test_pause_cleanup_error_is_logged_and_does_not_stop_reject(monkeypatch):
    from fabrikant import engine_checkpoint

    monkeypatch.setattr(
        runartifacts,
        "configured_store",
        lambda *a, **k: (_ for _ in ()).throw(runartifacts.ArtifactStoreError("store down")),
    )
    lines: list[str] = []
    engine_checkpoint._drop_pause_artifacts("p", "r1", {}, lines.append)
    assert t("engine.pause_artifacts_cleanup_failed", run_id="r1", e="store down") in lines


def test_pause_cleanup_logs_record_update_failure(monkeypatch, tmp_path):
    from fabrikant import engine_checkpoint

    store = DirectoryStore(tmp_path / "artifacts")
    monkeypatch.setattr(runartifacts, "configured_store", lambda *a, **k: store)
    monkeypatch.setattr(
        engine_checkpoint,
        "STORE",
        SimpleNamespace(
            update_fields=lambda *a, **k: (_ for _ in ()).throw(engine_checkpoint.RunStoreError("write failed"))
        ),
    )
    lines: list[str] = []
    record = {pauseartifacts.STORE_FIELD: "directory", pauseartifacts.DIGEST_FIELD: "d"}
    engine_checkpoint._drop_pause_artifacts("p", "r1", record, lines.append)
    assert t("engine.pause_artifacts_cleanup_failed", run_id="r1", e="write failed") in lines


def test_orphan_sweep_logs_store_errors_and_continues(monkeypatch, logs):
    from fabrikant import scheduler
    from fabrikant.scheduler import Scheduler

    class _BoomStore:
        name = runartifacts.StoreName.DIRECTORY

        def delete(self, *a, **k):
            raise runartifacts.ArtifactStoreError("boom")

    monkeypatch.setattr(runartifacts, "configured_store", lambda *a, **k: _BoomStore())
    monkeypatch.setattr(
        scheduler,
        "STORE",
        SimpleNamespace(load_records=lambda: [{"id": "r1", "project": "p", "status": "pass"}]),
    )
    Scheduler._sweep_orphan_artifacts()
    assert "boom" in logs()

    monkeypatch.setattr(
        runartifacts,
        "configured_store",
        lambda *a, **k: (_ for _ in ()).throw(runartifacts.ArtifactStoreError("configured down")),
    )
    Scheduler._sweep_orphan_artifacts()
    assert "configured down" in logs()


# ── pause/resume on an already-published branch (issue #850) ──────────────────


def _git_out(repo, *args: str, env: dict | None = None) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _published_change_repo(tmp_path):
    """A repo whose branch ``work`` is published on a bare origin with a change commit, plus the SHA of a
    re-commit of the same change (same tree, different SHA — what a pause artifact can hold, #850)."""
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for key, value in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        _git_out(repo, "config", key, value)
    _git_out(repo, "remote", "add", "origin", str(origin))
    (repo / "base.txt").write_text("base\n")
    _git_out(repo, "add", "-A")
    _git_out(repo, "commit", "-qm", "base")
    main_sha = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git_out(repo, "checkout", "-q", "-b", "work")
    (repo / "a.txt").write_text("change\n")
    _git_out(repo, "add", "-A")
    _git_out(repo, "commit", "-qm", "change")
    published = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "push", "-q", "origin", "work")
    # the re-commit: the same tree on the same base, a fixed (older) date — a different SHA, guaranteed.
    tree = _git_out(repo, "rev-parse", "HEAD^{tree}")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "GIT_AUTHOR_DATE": "20260101T000000+0000",
        "GIT_COMMITTER_DATE": "20260101T000000+0000",
    }
    recommit = _git_out(repo, "commit-tree", tree, "-p", main_sha, "-m", "change", env=env)
    assert recommit != published
    return repo, published, recommit


def _clone(dest: Path, origin: Path, *, identity: bool = True) -> Path:
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, capture_output=True, text=True)
    if identity:
        for key, value in (("user.email", "t@t"), ("user.name", "t")):
            _git_out(dest, "config", key, value)
    return dest


def test_pause_resume_on_a_published_branch_reuses_the_remote_head(tmp_path):
    """#850: the worktree branch stands on a re-commit of the change the branch already carries on origin (same
    tree, different SHA). Saving the re-commit would diverge from the remote by SHA with the same tree, and every
    later squash push would refuse. The pause saves the published head instead, so the resumed run's work pushes
    after all."""
    from fabrikant import pushpolicy

    store = DirectoryStore(tmp_path / "artifacts")
    repo, published, recommit = _published_change_repo(tmp_path)
    # the paused state: the local branch stands on the re-commit — diverged from origin/work, same tree.
    _git_out(repo, "checkout", "-q", "-B", "work", recommit)
    store.put("proj", "run-1", WORKSPACE, pauseartifacts.workspace_bundle("proj", "run-1", repo))

    # the artifact carries the published head, not the re-commit: no second commit of the same change.
    meta, bundle, _tar = pauseartifacts._parse_workspace(store.get("proj", "run-1", WORKSPACE))
    assert meta["head"] == published and meta["branch"] == "work" and not bundle

    dest = _clone(tmp_path / "dest", tmp_path / "origin.git")
    assert pauseartifacts.restore_workspace("proj", "run-1", dest, store) is True

    # the resume re-attaches the branch at the saved commit — the published head.
    assert _git_out(dest, "rev-parse", "refs/heads/work") == published
    assert _git_out(dest, "rev-parse", "refs/remotes/origin/work") == published
    assert _git_out(dest, "rev-parse", "--abbrev-ref", "HEAD") == "work"
    assert (dest / "a.txt").read_text() == "change\n"

    # the resumed run pushes its later work through the squash path (the ancestor check holds).
    (dest / "fix.txt").write_text("fix\n")
    _git_out(dest, "add", "-A")
    _git_out(dest, "commit", "-qm", "fix")
    plan = pushpolicy.plan_push(dest, "work", tracked=True)
    assert plan.base == published
    squashed = pushpolicy.squash(plan)
    assert _git_out(dest, "rev-parse", "refs/heads/work") == squashed
    assert _git_out(dest, "rev-list", "--parents", "-n", "1", squashed).split()[1:] == [published]


def test_resume_keeps_a_pause_commit_that_descends_from_the_remote_head(tmp_path):
    """The pause holds a commit on top of the published head (normal case): the reset stands as before."""
    store = DirectoryStore(tmp_path / "artifacts")
    repo, _published, _recommit = _published_change_repo(tmp_path)
    (repo / "more.txt").write_text("more\n")
    _git_out(repo, "add", "-A")
    _git_out(repo, "commit", "-qm", "more")
    descendant = _git_out(repo, "rev-parse", "HEAD")
    store.put("proj", "run-1", WORKSPACE, pauseartifacts.workspace_bundle("proj", "run-1", repo))

    dest = _clone(tmp_path / "dest", tmp_path / "origin.git", identity=False)
    assert pauseartifacts.restore_workspace("proj", "run-1", dest, store) is True
    assert _git_out(dest, "rev-parse", "refs/heads/work") == descendant


def test_resume_keeps_a_diverged_pause_commit_with_different_content(tmp_path):
    """The pause commit carries a change the remote does not have (a different tree): keeping it stays the
    behaviour — a real divergence is for the push to refuse (with its diagnostics), not for the pause to rewrite."""
    store = DirectoryStore(tmp_path / "artifacts")
    repo, _published, _recommit = _published_change_repo(tmp_path)
    _git_out(repo, "checkout", "-q", "-B", "work", "origin/main")
    (repo / "a.txt").write_text("other\n")
    _git_out(repo, "add", "-A")
    _git_out(repo, "commit", "-qm", "other change")
    other = _git_out(repo, "rev-parse", "HEAD")
    store.put("proj", "run-1", WORKSPACE, pauseartifacts.workspace_bundle("proj", "run-1", repo))

    dest = _clone(tmp_path / "dest", tmp_path / "origin.git", identity=False)
    assert pauseartifacts.restore_workspace("proj", "run-1", dest, store) is True
    assert _git_out(dest, "rev-parse", "refs/heads/work") == other


def test_resume_of_a_fully_published_head_keeps_it(tmp_path):
    """Nothing local beyond the remote (no bundle): the saved head is the remote head and stands as it is."""
    store = DirectoryStore(tmp_path / "artifacts")
    repo, published, _recommit = _published_change_repo(tmp_path)
    store.put("proj", "run-1", WORKSPACE, pauseartifacts.workspace_bundle("proj", "run-1", repo))

    dest = _clone(tmp_path / "dest", tmp_path / "origin.git", identity=False)
    assert pauseartifacts.restore_workspace("proj", "run-1", dest, store) is True
    assert _git_out(dest, "rev-parse", "refs/heads/work") == published


def test_saved_head_keeps_a_commit_when_trees_cannot_be_read(tmp_path, monkeypatch):
    """A tree lookup that cannot run (a broken object store) never rewrites the saved head."""
    repo, _published, recommit = _published_change_repo(tmp_path)
    real_git = pauseartifacts.git

    def fake_git(root, *args, **kw):
        if args[0] == "rev-parse" and args[-1].endswith("^{tree}"):
            raise pauseartifacts.GitError("no tree", "")
        return real_git(root, *args, **kw)

    monkeypatch.setattr(pauseartifacts, "git", fake_git)
    assert pauseartifacts._saved_head(repo, "work", recommit) == recommit


# ── resumed workspace after an approved push (#339) ──────────────────────────


def test_restore_reconciles_a_detached_workspace_to_the_pushed_commit(tmp_path):
    """A paused detached worktree (branch unset in the bundle) stays detached, at the pushed commit.
    The restored HEAD has the pushed SHA (not the bundle's old intermediate commit); files are the pushed tree."""
    store = DirectoryStore(tmp_path / "artifacts")
    repo, published, recommit = _published_change_repo(tmp_path)
    _git_out(repo, "checkout", "-q", "--detach", recommit)
    store.put("proj", "run-1", WORKSPACE, pauseartifacts.workspace_bundle("proj", "run-1", repo))

    dest = _clone(tmp_path / "dest", tmp_path / "origin.git")
    assert pauseartifacts.restore_workspace(
        "proj", "run-1", dest, store, pushed_sha=published, pushed_branch="work", run_head=recommit
    )
    assert _git_out(dest, "rev-parse", "HEAD") == published
    assert _git_out(dest, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _git_out(dest, "branch", "--list", "work") == ""
    assert (dest / "a.txt").read_text() == "change\n"


def test_restore_reconciles_an_attached_workspace_to_the_pushed_commit(tmp_path):
    store = DirectoryStore(tmp_path / "artifacts")
    repo, published, recommit = _published_change_repo(tmp_path)
    _git_out(repo, "checkout", "-q", "-B", "work", recommit)
    store.put("proj", "run-1", WORKSPACE, pauseartifacts.workspace_bundle("proj", "run-1", repo))

    dest = _clone(tmp_path / "dest", tmp_path / "origin.git")
    assert pauseartifacts.restore_workspace(
        "proj", "run-1", dest, store, pushed_sha=published, pushed_branch="work", run_head=recommit
    )
    assert _git_out(dest, "rev-parse", "refs/heads/work") == published
    assert _git_out(dest, "rev-parse", "--abbrev-ref", "HEAD") == "work"
    assert _git_out(dest, "rev-parse", "HEAD") == published


def test_restore_refuses_a_pushed_tree_mismatch_without_overwriting(tmp_path):
    """An approved pushed commit with another tree stops the resume, naming both commits, and leaves the
    worktree files and git state untouched."""
    store = DirectoryStore(tmp_path / "artifacts")
    repo, published, _recommit = _published_change_repo(tmp_path)
    _git_out(repo, "checkout", "-q", "-B", "work", "origin/main")
    (repo / "other.txt").write_text("other\n")
    _git_out(repo, "add", "-A")
    _git_out(repo, "commit", "-qm", "other change")
    run_commit = _git_out(repo, "rev-parse", "HEAD")
    store.put("proj", "run-1", WORKSPACE, pauseartifacts.workspace_bundle("proj", "run-1", repo))
    dest = _clone(tmp_path / "dest", tmp_path / "origin.git")
    before_head = _git_out(dest, "rev-parse", "HEAD")
    before_files = sorted(p.name for p in dest.iterdir() if p.name != ".git")

    with pytest.raises(pauseartifacts.WorkspaceReconcileError) as caught:
        pauseartifacts.restore_workspace(
            "proj", "run-1", dest, store, pushed_sha=published, pushed_branch="work", run_head=run_commit
        )

    message = str(caught.value)
    assert published in message and run_commit in message
    assert _git_out(dest, "rev-parse", "HEAD") == before_head
    assert _git_out(dest, "branch", "--list", "work") == ""
    assert sorted(p.name for p in dest.iterdir() if p.name != ".git") == before_files
    assert not (dest / "a.txt").exists() and not (dest / "other.txt").exists()


def test_restore_fetches_a_pushed_commit_missing_from_the_restored_clone(tmp_path):
    """The pushed commit may exist only on origin (a fresh clone of the base branch): restore fetches it before
    checking the tree and resetting the workspace."""
    store = DirectoryStore(tmp_path / "artifacts")
    repo, published, recommit = _published_change_repo(tmp_path)
    _git_out(repo, "checkout", "-q", "--detach", recommit)
    store.put("proj", "run-1", WORKSPACE, pauseartifacts.workspace_bundle("proj", "run-1", repo))
    dest = tmp_path / "dest"
    subprocess.run(["git", "init", "-q", "-b", "main", str(dest)], check=True)
    _git_out(dest, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git_out(dest, "fetch", "-q", "origin", "main")
    _git_out(dest, "checkout", "-q", "main")
    missing = subprocess.run(["git", "-C", str(dest), "cat-file", "-e", f"{published}^{{commit}}"], capture_output=True)
    assert missing.returncode != 0

    assert pauseartifacts.restore_workspace(
        "proj", "run-1", dest, store, pushed_sha=published, pushed_branch="work", run_head=recommit
    )

    assert _git_out(dest, "rev-parse", "HEAD") == published


def test_reconcile_pushed_workspace_moves_detached_head_and_refuses_mismatch(tmp_path):
    """Fallback for an existing worktree (no restored bundle): moves a detached HEAD to the pushed commit and
    verifies the tree first."""
    store = DirectoryStore(tmp_path / "artifacts")
    repo, published, recommit = _published_change_repo(tmp_path)
    _git_out(repo, "checkout", "-q", "--detach", recommit)
    store.put("proj", "run-1", WORKSPACE, pauseartifacts.workspace_bundle("proj", "run-1", repo))
    dest = _clone(tmp_path / "dest", tmp_path / "origin.git")
    assert pauseartifacts.restore_workspace("proj", "run-1", dest, store)
    before_head = _git_out(dest, "rev-parse", "HEAD")

    main_sha = _git_out(dest, "rev-parse", "origin/main")
    with pytest.raises(pauseartifacts.WorkspaceReconcileError) as caught:
        pauseartifacts.reconcile_pushed_workspace("proj", "run-1", dest, "work", main_sha, run_head=recommit)
    assert main_sha in str(caught.value) and before_head in str(caught.value)
    assert _git_out(dest, "rev-parse", "HEAD") == before_head

    pauseartifacts.reconcile_pushed_workspace("proj", "run-1", dest, "work", published, run_head=recommit)

    assert _git_out(dest, "rev-parse", "HEAD") == published
    assert _git_out(dest, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _git_out(dest, "branch", "--list", "work") == ""


def test_saved_head_syncs_a_missing_tracking_ref_before_yielding_to_the_remote(tmp_path):
    """A pause can outlive the last fetch: the tracking ref may be missing while origin carries the branch.
    The best-effort sync brings it back, so the published head is not hidden and the re-commit still yields."""
    repo, published, recommit = _published_change_repo(tmp_path)
    _git_out(repo, "update-ref", "-d", "refs/remotes/origin/work")
    assert pauseartifacts._saved_head(repo, "work", recommit) == published


def test_saved_head_syncs_a_stale_tracking_ref_before_yielding_to_the_remote(tmp_path):
    """Another run can push the branch after this repo's last fetch (ADR 0106): a stale tracking ref must not
    hide the published head — the duplicate check compares against the synced head, not the stale one."""
    repo, published, recommit = _published_change_repo(tmp_path)
    _git_out(repo, "update-ref", "refs/remotes/origin/work", _git_out(repo, "rev-parse", "main"))
    assert pauseartifacts._saved_head(repo, "work", recommit) == published


def test_restore_helper_reconciles_pushed_workspace_when_no_bundle_is_restored(tmp_path, monkeypatch):
    """With an approved push and no restored bundle, the existing worktree is reconciled to the pushed commit;
    any reconciliation failure stops the resume (#339)."""
    from fabrikant import engine_checkpoint

    monkeypatch.setattr(runartifacts, "configured_store", lambda: DirectoryStore(tmp_path / "artifacts"))
    monkeypatch.setattr(engine_checkpoint, "_pushed_workspace_target", lambda run: ("work", "pushed", "head"))
    calls: list[tuple[tuple, dict]] = []

    def reconcile(*args, **kwargs):
        calls.append((args, kwargs))
        raise RuntimeError("git unavailable")

    monkeypatch.setattr(pauseartifacts, "reconcile_pushed_workspace", reconcile)
    messages: list[str] = []
    rn = SimpleNamespace(
        project="proj",
        run_id="run-1",
        base=tmp_path,
        record={},
        worktree=False,
        spec={},
        emit=messages.append,
        agent_sessions=[],
    )

    with pytest.raises(RuntimeError, match="git unavailable"):
        engine._restore_pause_artifacts(rn)  # type: ignore[arg-type]
    assert calls == [(("proj", "run-1", tmp_path, "work", "pushed"), {"run_head": "head"})]
    assert messages == []

    calls.clear()
    monkeypatch.setattr(
        pauseartifacts,
        "reconcile_pushed_workspace",
        lambda *a, **k: (_ for _ in ()).throw(pauseartifacts.WorkspaceReconcileError("stale tree")),
    )
    with pytest.raises(pauseartifacts.WorkspaceReconcileError, match="stale tree"):
        engine._restore_pause_artifacts(rn)  # type: ignore[arg-type]


def test_verify_pushed_tree_requires_and_reads_both_commits(tmp_path):
    """A missing run commit or an unreadable commit stops reconciliation with a named error."""
    pushed = "a" * 40
    with pytest.raises(
        pauseartifacts.WorkspaceReconcileError,
        match=re.escape(t("pauseartifacts.workspace_commit_unknown", pushed=pushed)),
    ):
        pauseartifacts._verify_pushed_tree(tmp_path, pushed, "")
    with pytest.raises(pauseartifacts.WorkspaceReconcileError) as caught:
        pauseartifacts._verify_pushed_tree(tmp_path, pushed, "b" * 40)
    assert str(caught.value).startswith(t("pauseartifacts.workspace_commit_unreadable", error=""))
    assert isinstance(caught.value.__cause__, pauseartifacts.GitError)


def test_ensure_pushed_commit_without_a_branch_fetches_origin(tmp_path):
    """Without a branch refspec, the missing pushed commit is fetched from all origin branches."""
    _repo, published, _recommit = _published_change_repo(tmp_path)
    dest = tmp_path / "dest"
    subprocess.run(["git", "init", "-q", "-b", "main", str(dest)], check=True)
    _git_out(dest, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git_out(dest, "fetch", "-q", "origin", "main")
    missing = subprocess.run(["git", "-C", str(dest), "cat-file", "-e", f"{published}^{{commit}}"], capture_output=True)
    assert missing.returncode != 0

    pauseartifacts._ensure_pushed_commit(dest, published, "")

    assert _git_out(dest, "cat-file", "-e", f"{published}^{{commit}}") == ""


def test_ensure_pushed_commit_converts_a_fetch_failure_to_a_reconcile_error(tmp_path, monkeypatch):
    """A failed fetch (network, credential, deleted branch) stops the resume as a reconcile error."""
    dest = tmp_path / "dest"
    subprocess.run(["git", "init", "-q", "-b", "main", str(dest)], check=True)

    def fail_fetch(*_args, **_kwargs):
        raise pauseartifacts.GitError("origin unreachable", "fatal: unable to access remote")

    monkeypatch.setattr(pauseartifacts, "_git_fetch", fail_fetch)
    with pytest.raises(pauseartifacts.WorkspaceReconcileError) as caught:
        pauseartifacts._ensure_pushed_commit(dest, "a" * 40, "work")

    assert "origin unreachable" in str(caught.value)
    assert isinstance(caught.value.__cause__, pauseartifacts.GitError)


def test_ensure_pushed_commit_missing_after_fetch_is_a_reconcile_error(tmp_path):
    """A push whose commit cannot be found on origin after fetching stops the resume."""
    _repo, _published, _recommit = _published_change_repo(tmp_path)
    dest = tmp_path / "dest"
    subprocess.run(["git", "init", "-q", "-b", "main", str(dest)], check=True)
    _git_out(dest, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git_out(dest, "fetch", "-q", "origin", "main")
    missing_sha = "f" * 40

    with pytest.raises(
        pauseartifacts.WorkspaceReconcileError,
        match=re.escape(t("pauseartifacts.workspace_commit_unreadable", error="")),
    ):
        pauseartifacts._ensure_pushed_commit(dest, missing_sha, "work")


def test_reconcile_pushed_workspace_refuses_a_head_that_is_neither_run_nor_pushed(tmp_path):
    """When the existing worktree is neither the run's commit nor the pushed commit, restore failed: stop naming
    HEAD, the run's commit and the pushed commit."""
    _repo, published, recommit = _published_change_repo(tmp_path)
    dest = _clone(tmp_path / "dest", tmp_path / "origin.git")
    head = _git_out(dest, "rev-parse", "HEAD")
    assert head not in (published, recommit)

    with pytest.raises(pauseartifacts.WorkspaceReconcileError) as caught:
        pauseartifacts.reconcile_pushed_workspace("proj", "run-1", dest, "work", published, run_head=recommit)

    assert str(caught.value) == t("pauseartifacts.workspace_not_restored", head=head, run=recommit, pushed=published)
    assert _git_out(dest, "rev-parse", "HEAD") == head


def test_reconcile_pushed_workspace_uses_run_head_when_head_is_unreadable(tmp_path, monkeypatch):
    """When HEAD cannot be resolved, reconciliation verifies the pushed tree against the recorded run head."""
    _repo, published, _recommit = _published_change_repo(tmp_path)
    dest = _clone(tmp_path / "dest", tmp_path / "origin.git")
    real_git = pauseartifacts.git

    def fake_git(root, *args, **kwargs):
        if args[:3] == ("rev-parse", "--verify", "HEAD^{commit}"):
            raise pauseartifacts.GitError("unborn", "")
        return real_git(root, *args, **kwargs)

    monkeypatch.setattr(pauseartifacts, "git", fake_git)

    pauseartifacts.reconcile_pushed_workspace("proj", "run-1", dest, "work", published, run_head=published)

    assert _git_out(dest, "rev-parse", "HEAD") == published
