"""Step artifacts: producer/consumer binding to the worktree tree hash, sandbox capture, validation."""

from __future__ import annotations

import contextlib
import logging
import subprocess
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from fabrikant import config, hosting, pushtarget, runartifacts, step_artifacts
from fabrikant.engine_checkpoint import _drop_step_artifacts
from fabrikant.i18n import t
from fabrikant.runs.store import RunStoreError
from fabrikant.step_artifacts import StepArtifact
from fabrikant.steps import _step_shell

PROJECT = "proj"
RUN_ID = "run-1"


@pytest.fixture(autouse=True)
def _egress_proxy_running(monkeypatch):
    """Step tests mock the sandbox runtime; the egress preflight is covered in test_egress_ensure.py."""
    monkeypatch.setattr("fabrikant.egress.ensure_running", lambda *a, **k: "running")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init", "-q")
    _git(work, "config", "user.email", "t@example.invalid")
    _git(work, "config", "user.name", "t")
    (work / ".gitignore").write_text("coverage.xml\n.fabrikant-session/\n")
    (work / "main.py").write_text("print('v1')\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "init")
    monkeypatch.setenv(runartifacts.STORE_ENV, "directory")
    monkeypatch.setenv(runartifacts.DIR_ENV, str(tmp_path / "artifacts"))
    return work


def _ctx(repo: Path, **extra):
    return {"workdir": str(repo), "project": PROJECT, "run_id": RUN_ID, **extra}


def _produce(repo: Path, body: str = "coverage-v1") -> tuple[dict, list[str]]:
    logs: list[str] = []
    step = {
        "type": "shell",
        "cmd": f"printf '{body}' > coverage.xml",
        "artifacts": [{"kind": "coverage", "path": "coverage.xml"}],
    }
    return _step_shell(_ctx(repo), step, logs.append), logs


def _consume(repo: Path, run_id: str = RUN_ID, **extra) -> tuple[dict, list[str]]:
    logs: list[str] = []
    step = {
        "type": "shell",
        "cmd": "if [ -f coverage.xml ]; then cat coverage.xml; else echo ABSENT; fi",
        "inputs": [{"kind": "coverage", "path": "coverage.xml"}],
        **extra,
    }
    return _step_shell(_ctx(repo, run_id=run_id), step, logs.append), logs


def _put_branch(repo: Path, branch: str, data: bytes, *, created_at=None) -> None:
    tree = step_artifacts.tree_hash(str(repo), ["coverage.xml"])
    runartifacts.configured_store().put_branch(
        PROJECT, branch, runartifacts.step_kind("coverage"), step_artifacts._encode(tree, data), created_at=created_at
    )


def test_producer_stores_with_tree_hash_and_consumer_gets_file(repo):
    res, logs = _produce(repo)
    assert res["ok"] is True
    assert any("coverage" in line for line in logs)
    store = runartifacts.configured_store()
    assert store.exists(PROJECT, RUN_ID, runartifacts.step_kind("coverage"))
    raw = store.get(PROJECT, RUN_ID, runartifacts.step_kind("coverage"))
    decoded = step_artifacts._decode(raw)
    assert decoded is not None
    tree, data = decoded
    assert data == b"coverage-v1"
    assert tree == step_artifacts.tree_hash(str(repo), ["coverage.xml"])
    (repo / "coverage.xml").unlink()
    res, logs = _consume(repo)
    assert res["ok"] is True
    assert "coverage-v1" in res["output"]
    assert any(t("steps.shell.input_restored", kind="coverage", path="coverage.xml") in line for line in logs)


def test_consumer_stays_matching_after_commit_with_same_tree(repo):
    (repo / "main.py").write_text("print('v2')\n")
    _produce(repo)
    _git(repo, "add", "main.py")
    _git(repo, "commit", "-q", "-m", "ship")
    res, _ = _consume(repo)
    assert "coverage-v1" in res["output"]


def test_consumer_absent_after_code_change(repo):
    _produce(repo)
    (repo / "main.py").write_text("print('changed')\n")
    res, logs = _consume(repo)
    assert "ABSENT" in res["output"]
    assert not (repo / "coverage.xml").exists()
    assert any("tree-changed" in line for line in logs)


def test_consumer_removes_stale_existing_file_and_logs_missing(repo):
    _produce(repo)
    (repo / "main.py").write_text("print('changed')\n")
    (repo / "coverage.xml").write_text("old")
    res, logs = _consume(repo)
    assert "ABSENT" in res["output"]
    assert any("tree-changed" in line for line in logs)
    res, logs = _consume(repo)
    assert "ABSENT" in res["output"]


def test_consumer_absent_when_never_stored(repo):
    res, logs = _consume(repo)
    assert "ABSENT" in res["output"]
    assert any("not-stored" in line for line in logs)


def test_consumer_invalid_payload_absent(repo):
    store = runartifacts.configured_store()
    store.put(PROJECT, RUN_ID, runartifacts.step_kind("coverage"), b"garbage")
    res, logs = _consume(repo)
    assert "ABSENT" in res["output"]
    assert any("invalid" in line for line in logs)


def test_missing_output_file_warns_and_step_passes(repo):
    logs: list[str] = []
    step = {"type": "shell", "cmd": "true", "artifacts": [{"kind": "coverage", "path": "coverage.xml"}]}
    res = _step_shell(_ctx(repo), step, logs.append)
    assert res["ok"] is True
    assert any(t("steps.shell.artifact_missing", kind="coverage", path="coverage.xml") in line for line in logs)


def test_size_cap_applies(repo, monkeypatch):
    monkeypatch.setattr(runartifacts, "MAX_BYTES", 8)
    logs: list[str] = []
    step = {"type": "shell", "cmd": "printf 'too large' > big.txt", "artifacts": [{"kind": "big", "path": "big.txt"}]}
    res = _step_shell(_ctx(repo), step, logs.append)
    assert res["ok"] is True  # best effort: the step itself passed
    assert not runartifacts.configured_store().exists(PROJECT, RUN_ID, runartifacts.step_kind("big"))
    assert any(t("steps.shell.artifact_not_stored", kind="big", error="")[:15] in line for line in logs)


def test_non_git_workdir_warns(tmp_path, monkeypatch):
    monkeypatch.setenv(runartifacts.STORE_ENV, "directory")
    monkeypatch.setenv(runartifacts.DIR_ENV, str(tmp_path / "store"))
    work = tmp_path / "plain"
    work.mkdir()
    logs: list[str] = []
    res = _step_shell(
        {"workdir": str(work), "project": PROJECT, "run_id": RUN_ID},
        {"type": "shell", "cmd": "echo x > a.txt", "artifacts": [{"kind": "a", "path": "a.txt"}]},
        logs.append,
    )
    assert res["ok"] is True
    assert any(t("steps.shell.artifact_not_stored", kind="a", error="").rstrip(": ") in line for line in logs)


def test_artifacts_need_run_context_warns(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    logs: list[str] = []
    monkeypatch.setattr(
        "fabrikant.sandbox.run_shell",
        lambda *a, **k: subprocess.CompletedProcess([], 0, "", ""),
    )
    res = _step_shell(
        {"workdir": str(tmp_path)},
        {"type": "shell", "cmd": "true", "sandboxed": True, "artifacts": [{"kind": "a", "path": "a.txt"}]},
        logs.append,
    )
    assert res["ok"] is True
    assert any(t("steps.shell.artifact_needs_run_context") in line for line in logs)


def test_artifacts_need_run_context_warns_without_sandbox(tmp_path):
    logs: list[str] = []
    res = _step_shell(
        {"workdir": str(tmp_path)},
        {"type": "shell", "cmd": "true", "inputs": [{"kind": "a", "path": "a.txt"}]},
        logs.append,
    )
    assert res["ok"] is True
    assert any(t("steps.shell.artifact_needs_run_context") in line for line in logs)


def test_sandboxed_producer_captures_ignored_artifact(repo, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    seen: list[str] = []

    def fake(session_id, cmd, workdir, env, timeout, helper_files=(), cancel=None, progress=None, output=None):
        seen.append(cmd)
        proc = subprocess.run(["sh", "-c", cmd], cwd=workdir, capture_output=True, text=True)
        return proc

    monkeypatch.setattr("fabrikant.sandbox.run_shell", fake)
    logs: list[str] = []
    step = {
        "type": "shell",
        "cmd": "printf 'from-sandbox' > coverage.xml",
        "sandboxed": True,
        "artifacts": [{"kind": "coverage", "path": "coverage.xml"}],
    }
    res = _step_shell(_ctx(repo), step, logs.append)
    assert res["ok"] is True
    assert "step-exchange" in seen[0] and "EXIT" in seen[0]
    store = runartifacts.configured_store()
    decoded = step_artifacts._decode(store.get(PROJECT, RUN_ID, runartifacts.step_kind("coverage")))
    assert decoded is not None
    assert decoded[1] == b"from-sandbox"
    assert (
        not list((repo / ".fabrikant-session" / "step-exchange").glob("*"))
        if (repo / ".fabrikant-session" / "step-exchange").exists()
        else True
    )


def test_sandboxed_consumer_receives_input_inside_container(repo, monkeypatch):
    _produce(repo)
    (repo / "coverage.xml").unlink()
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")

    def fake(session_id, cmd, workdir, env, timeout, helper_files=(), cancel=None, progress=None, output=None):
        return subprocess.run(["sh", "-c", cmd], cwd=workdir, capture_output=True, text=True)

    monkeypatch.setattr("fabrikant.sandbox.run_shell", fake)
    res, logs = _consume(repo, sandboxed=True)
    assert res["ok"] is True
    assert "coverage-v1" in res["output"]
    assert any(t("steps.shell.input_restored", kind="coverage", path="coverage.xml") in line for line in logs)


def test_sandbox_staging_failure_is_logged(repo, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    _produce(repo)
    monkeypatch.setattr(
        step_artifacts, "stage_sandbox_exchange", lambda *a, **k: (_ for _ in ()).throw(OSError("disk"))
    )
    monkeypatch.setattr(
        "fabrikant.sandbox.run_shell",
        lambda *a, **k: subprocess.CompletedProcess([], 0, "ok", ""),
    )
    res, logs = _consume(repo, sandboxed=True)
    assert res["ok"] is True
    assert any(t("steps.shell.artifact_not_staged", error="")[:15] in line for line in logs)


def test_sandboxed_failure_cleans_stage(repo, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    _produce(repo)
    monkeypatch.setattr(
        "fabrikant.sandbox.run_shell",
        lambda *a, **k: subprocess.CompletedProcess([], 1, "", "red"),
    )
    res, logs = _consume(repo, sandboxed=True)
    assert res["ok"] is False
    exchange = repo / config.HARNESS_DIR / "step-exchange"
    assert not exchange.exists() or not list(exchange.glob("*"))


def test_sandbox_command_without_outputs_and_inputs():
    assert step_artifacts.sandbox_command("echo hi", "tok", [], []) == "echo hi"
    wrapped = step_artifacts.sandbox_command("true", "tok", [("in/0", "a.txt")], [])
    assert "cp -f" in wrapped and "a.txt" in wrapped


def test_validation_entries():
    errs = step_artifacts.validate_step_artifacts({"artifacts": "nope"}, "w")
    assert len(errs) == 1
    errs = step_artifacts.validate_step_artifacts(
        {
            "artifacts": [
                "bad",
                {"kind": "BAD", "path": "a"},
                {"kind": "ok", "path": "/abs"},
                {"kind": "dup", "path": "a"},
                {"kind": "dup", "path": "b"},
                {"kind": "good", "path": "a/b.txt"},
            ],
            "inputs": [{"kind": "good", "path": "../escape"}],
        },
        "w",
    )
    assert len(errs) == 5


def test_runartifacts_accepts_free_step_kind_and_rejects_bad(tmp_path):
    store = runartifacts.DirectoryStore(tmp_path)
    kind = runartifacts.step_kind("sarif")
    store.put(PROJECT, RUN_ID, kind, b"data")
    assert store.get(PROJECT, RUN_ID, kind) == b"data"
    assert store.exists(PROJECT, RUN_ID, kind)
    store.delete(PROJECT, RUN_ID, kind)
    assert not store.exists(PROJECT, RUN_ID, kind)
    with pytest.raises(runartifacts.ArtifactStoreError):
        store.put(PROJECT, RUN_ID, "not-a-kind", b"x")
    assert runartifacts.kind_name(runartifacts.ArtifactKind.CHECKPOINT) == "checkpoint"


def test_parse_returns_valid_entries():
    entries = step_artifacts.parse({"inputs": [{"kind": "coverage", "path": "coverage.xml"}]}, "inputs")
    assert entries == [StepArtifact(kind="coverage", path="coverage.xml")]
    assert step_artifacts.parse({}, "inputs") == []


def test_top_and_relative_rejects_escape(repo):
    with pytest.raises(OSError):
        step_artifacts._top_and_relative(str(repo), ["../outside"])
    assert step_artifacts._top_and_relative(str(repo), ["sub/a.txt"])[1] == ["sub/a.txt"]


def test_store_and_load_store_errors_are_logged(repo, monkeypatch):
    monkeypatch.setattr(
        runartifacts, "configured_store", lambda *a, **k: (_ for _ in ()).throw(runartifacts.ArtifactStoreError("boom"))
    )
    logs: list[str] = []
    entries = [StepArtifact(kind="coverage", path="coverage.xml")]
    step_artifacts.store_outputs(PROJECT, RUN_ID, str(repo), entries, logs.append)
    assert logs
    logs.clear()
    assert step_artifacts.load_inputs(PROJECT, RUN_ID, str(repo), entries, logs.append) == []
    assert logs


def test_load_inputs_store_failure_and_write_error(repo, monkeypatch):
    _produce(repo)
    (repo / "coverage.xml").unlink()
    entries = [StepArtifact(kind="coverage", path="coverage.xml")]
    store = runartifacts.configured_store()
    original_get = store.get
    monkeypatch.setattr(
        store, "get", lambda *a, **k: (_ for _ in ()).throw(runartifacts.ArtifactStoreError("store down"))
    )
    monkeypatch.setattr(runartifacts, "configured_store", lambda *a, **k: store)
    logs: list[str] = []
    assert step_artifacts.load_inputs(PROJECT, RUN_ID, str(repo), entries, logs.append) == []
    assert any(t("steps.shell.input_absent", kind="coverage", reason="")[:15] in line for line in logs)
    monkeypatch.setattr(store, "get", original_get)
    logs.clear()
    (repo / "coverage.xml").mkdir()  # destination is a directory, so write_bytes fails
    assert step_artifacts.load_inputs(PROJECT, RUN_ID, str(repo), entries, logs.append) == []
    assert logs


def test_stage_sandbox_exchange_cleans_up_partial_stage_on_error(repo, monkeypatch):
    original = Path.write_bytes
    calls = 0

    def fail_second(self, data):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk full")
        return original(self, data)

    monkeypatch.setattr(Path, "write_bytes", fail_second)
    stage = repo / config.HARNESS_DIR / "step-exchange" / "tok"
    with pytest.raises(OSError, match="disk full"):
        step_artifacts.stage_sandbox_exchange(
            str(repo), [("a.txt", b"a"), ("b.txt", b"b")], [StepArtifact(kind="x", path="x")], "tok"
        )
    assert not stage.exists()
    assert calls == 2


def test_collect_outputs_ignores_missing_file(tmp_path):
    stage = tmp_path / "stage"
    (stage / "out").mkdir(parents=True)
    entries = [StepArtifact(kind="coverage", path="coverage.xml")]
    assert step_artifacts.collect_sandbox_outputs(stage, entries) == {}
    step_artifacts.cleanup_stage(None)


def test_validation_rejects_git_path():
    for path in (".git/config", "sub/.git/config", ".GIT/config", "sub/.Git/config"):
        errs = step_artifacts.validate_step_artifacts({"artifacts": [{"kind": "cfg", "path": path}]}, "w")
        assert len(errs) == 1
        assert step_artifacts.parse({"inputs": [{"kind": "cfg", "path": path}]}, "inputs") == []


def test_artifact_paths_cannot_escape_through_symlinked_parent(repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_text("outside-secret")
    (repo / "linked").symlink_to(outside, target_is_directory=True)
    entries = [StepArtifact(kind="leak", path="linked/secret.txt")]
    logs: list[str] = []
    step_artifacts.store_outputs(PROJECT, RUN_ID, str(repo), entries, logs.append)
    assert not runartifacts.configured_store().exists(PROJECT, RUN_ID, runartifacts.step_kind("leak"))
    assert any(t("steps.shell.artifact_outside_worktree", path="linked/secret.txt") in line for line in logs)

    store = runartifacts.configured_store()
    tree = step_artifacts.tree_hash(str(repo), ["linked/secret.txt"])
    store.put(PROJECT, RUN_ID, runartifacts.step_kind("leak"), step_artifacts._encode(tree, b"new"))
    logs.clear()
    assert step_artifacts.load_inputs(PROJECT, RUN_ID, str(repo), entries, logs.append) == []
    assert outside_file.read_text() == "outside-secret"
    assert any(t("steps.shell.artifact_outside_worktree", path="linked/secret.txt") in line for line in logs)


def test_artifact_paths_cannot_escape_through_broken_symlink(repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "broken.txt").symlink_to(outside / "created.txt")
    entries = [StepArtifact(kind="leak", path="broken.txt")]
    store = runartifacts.configured_store()
    tree = step_artifacts.tree_hash(str(repo), ["broken.txt"])
    store.put(PROJECT, RUN_ID, runartifacts.step_kind("leak"), step_artifacts._encode(tree, b"new"))
    logs: list[str] = []
    assert step_artifacts.load_inputs(PROJECT, RUN_ID, str(repo), entries, logs.append) == []
    assert not (outside / "created.txt").exists()
    assert any(t("steps.shell.artifact_outside_worktree", path="broken.txt") in line for line in logs)


@pytest.mark.parametrize("staged", [{}, None], ids=["staged-empty", "staged-none"])
def test_sandboxed_store_outputs_never_reads_host_file(repo, staged):
    (repo / "coverage.xml").write_text("stale-host")
    logs: list[str] = []
    entries = [StepArtifact(kind="coverage", path="coverage.xml")]
    step_artifacts.store_outputs(PROJECT, RUN_ID, str(repo), entries, logs.append, staged=staged, sandboxed=True)
    assert not runartifacts.configured_store().exists(PROJECT, RUN_ID, runartifacts.step_kind("coverage"))
    assert any(t("steps.shell.artifact_missing", kind="coverage", path="coverage.xml") in line for line in logs)


def test_sandboxed_producer_with_empty_stage_ignores_host_file(repo, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    (repo / "coverage.xml").write_text("stale-host")
    monkeypatch.setattr(
        "fabrikant.sandbox.run_shell",
        lambda *a, **k: subprocess.CompletedProcess([], 0, "ok", ""),
    )
    logs: list[str] = []
    step = {
        "type": "shell",
        "cmd": "true",
        "sandboxed": True,
        "artifacts": [{"kind": "coverage", "path": "coverage.xml"}],
    }
    res = _step_shell(_ctx(repo), step, logs.append)
    assert res["ok"] is True
    assert not runartifacts.configured_store().exists(PROJECT, RUN_ID, runartifacts.step_kind("coverage"))
    assert any(t("steps.shell.artifact_missing", kind="coverage", path="coverage.xml") in line for line in logs)


def test_tree_hash_ignores_tracked_artifact_paths(repo):
    (repo / "coverage.xml").write_text("v1")
    _git(repo, "add", "-f", "coverage.xml")
    _git(repo, "commit", "-q", "-m", "track coverage")
    base = step_artifacts.tree_hash(str(repo), ["coverage.xml"])
    (repo / "coverage.xml").write_text("v2")
    assert step_artifacts.tree_hash(str(repo), ["coverage.xml"]) == base


def test_tree_hash_ignores_nested_repo_without_commits(repo, caplog):
    """A nested `git init` without commit is skipped and reported (#66)."""
    base = step_artifacts.tree_hash(str(repo))
    nested = repo / "scratch"
    nested.mkdir()
    _git(nested, "init", "-q")
    (nested / "x.txt").write_text("x\n")
    with caplog.at_level(logging.WARNING):
        assert step_artifacts.tree_hash(str(repo)) == base
    assert "scratch" in caplog.text


def test_tree_hash_ignores_harness_and_step_exchange_dirs(repo):
    """The sandbox carries .fabrikant-session (force-added) and per-step step-exchange files; they must not
    change the binding hash, whether tracked in the container clone or untracked on the host."""
    base = step_artifacts.tree_hash(str(repo))
    session = repo / config.HARNESS_DIR
    exchange = session / "step-exchange" / "tok"
    (exchange / "out").mkdir(parents=True)
    (exchange / "out" / "0").write_bytes(b"coverage")
    (exchange / "in").mkdir(parents=True)
    (exchange / "in" / "0").write_bytes(b"tree")
    (session / "BRIEF.md").write_text("brief")
    _git(repo, "add", "-f", str(session))
    _git(repo, "commit", "-q", "-m", "sandbox base with carried harness")
    private = repo / config.HARNESS_PRIVATE_DIR
    private.mkdir()
    (private / "plan.json").write_text("{}")
    (session / "BRIEF.md").write_text("changed after commit")
    assert step_artifacts.tree_hash(str(repo)) == base


def test_sandbox_style_harness_changes_do_not_break_consumer_binding(repo):
    session = repo / config.HARNESS_DIR
    session.mkdir()
    (session / "BRIEF.md").write_text("brief")
    _git(repo, "add", "-f", str(session))
    _git(repo, "commit", "-q", "-m", "carried harness")
    _produce(repo)
    (repo / "coverage.xml").unlink()  # sandboxed output travels back via the harness, not the host file
    exchange = session / "step-exchange" / "next"
    (exchange / "out").mkdir(parents=True)
    (exchange / "out" / "0").write_bytes(b"staged")
    (session / "BRIEF.md").write_text("changed by the next step")
    res, _ = _consume(repo)
    assert "coverage-v1" in res["output"]


def test_sandboxed_producer_staging_failure_ignores_host_file(repo, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    (repo / "coverage.xml").write_text("stale-host")
    monkeypatch.setattr(
        step_artifacts, "stage_sandbox_exchange", lambda *a, **k: (_ for _ in ()).throw(OSError("disk"))
    )
    monkeypatch.setattr(
        "fabrikant.sandbox.run_shell",
        lambda *a, **k: subprocess.CompletedProcess([], 0, "ok", ""),
    )
    logs: list[str] = []
    step = {
        "type": "shell",
        "cmd": "true",
        "sandboxed": True,
        "artifacts": [{"kind": "coverage", "path": "coverage.xml"}],
    }
    res = _step_shell(_ctx(repo), step, logs.append)
    assert res["ok"] is True
    assert not runartifacts.configured_store().exists(PROJECT, RUN_ID, runartifacts.step_kind("coverage"))
    assert any(t("steps.shell.artifact_not_staged", error="")[:15] in line for line in logs)
    assert any(t("steps.shell.artifact_missing", kind="coverage", path="coverage.xml") in line for line in logs)


def _bound(run_id: str, branch: str):
    """The run bound to its push branch, as the engine binds it; no binding without ``branch``."""
    if not branch:
        return contextlib.nullcontext()
    return pushtarget.run_context(pushtarget.RunTarget(PROJECT, run_id, "{branch}", {"push_branch": branch}))


def _consume_with_ctx(repo: Path, run_id: str, ctx_extra: dict | None = None, *, bound: str = "", **step_extra):
    logs: list[str] = []
    step = {
        "type": "shell",
        "cmd": "if [ -f coverage.xml ]; then cat coverage.xml; else echo ABSENT; fi",
        "inputs": [{"kind": "coverage", "path": "coverage.xml"}],
        **step_extra,
    }
    with _bound(run_id, bound):
        return _step_shell(_ctx(repo, run_id=run_id, **(ctx_extra or {})), step, logs.append), logs


def test_consumer_falls_back_to_what_another_run_promoted(repo):
    _produce(repo)
    _drop_step_artifacts(PROJECT, RUN_ID, lambda _m: None, branch="feature/branch")
    assert not runartifacts.configured_store().exists(PROJECT, RUN_ID, runartifacts.step_kind("coverage"))
    (repo / "coverage.xml").unlink()
    res, logs = _consume_with_ctx(repo, "run-2", bound="feature/branch")
    assert res["ok"] is True
    assert "coverage-v1" in res["output"]
    assert any(
        t("steps.shell.input_restored_branch", kind="coverage", path="coverage.xml", branch="feature/branch") in line
        for line in logs
    )


@pytest.mark.parametrize("method", ["get", "get_branch"])
def test_a_store_error_leaves_the_input_absent(repo, monkeypatch, method):
    def fail(*_a, **_k):
        raise RunStoreError("database is locked")

    monkeypatch.setattr(type(runartifacts.configured_store()), method, fail)
    res, logs = _consume_with_ctx(repo, "run-2", bound="feature/branch")
    assert res["ok"] is True
    assert "ABSENT" in res["output"]
    assert any("coverage" in line and "database is locked" in line for line in logs)


def test_a_context_variable_does_not_choose_the_bound_branch(repo):
    _put_branch(repo, "feature/branch", b"from-branch")
    res, _ = _consume_with_ctx(repo, "run-2", {"push_branch": "feature/branch"})
    assert "ABSENT" in res["output"]


def test_run_scoped_entry_wins_and_never_calls_provider(repo, monkeypatch):
    _put_branch(repo, "feature/branch", b"branch-data")
    tree = step_artifacts.tree_hash(str(repo), ["coverage.xml"])
    runartifacts.configured_store().put(
        PROJECT, "run-2", runartifacts.step_kind("coverage"), step_artifacts._encode(tree, b"run-data")
    )
    monkeypatch.setattr(hosting, "get_provider", lambda *a, **k: pytest.fail("provider must not be consulted"))
    res, logs = _consume_with_ctx(
        repo,
        "run-2",
        {
            "repository": "o/r",
            "pr_number": "7",
            "pr_head_ref": "feature/branch",
        },
        bound="feature/branch",
    )
    assert "run-data" in res["output"]
    assert any(t("steps.shell.input_restored", kind="coverage", path="coverage.xml") in line for line in logs)


def test_branch_scope_miss_logs_absent_and_step_succeeds(repo):
    res, logs = _consume_with_ctx(repo, "run-2", bound="feature/branch")
    assert res["ok"] is True
    assert "ABSENT" in res["output"]
    assert any(
        t(
            "steps.shell.input_absent_branch",
            kind="coverage",
            path="coverage.xml",
            branch="feature/branch",
            reason="not-stored",
        )
        in line
        for line in logs
    )


def test_branch_scope_tree_mismatch_and_invalid_and_expired(repo):
    store = runartifacts.configured_store()
    store.put_branch(
        PROJECT, "feature/branch", runartifacts.step_kind("coverage"), step_artifacts._encode("deadbeef", b"x")
    )
    res, logs = _consume_with_ctx(repo, "run-2", bound="feature/branch")
    assert "ABSENT" in res["output"]
    assert any(
        t(
            "steps.shell.input_absent_branch",
            kind="coverage",
            path="coverage.xml",
            branch="feature/branch",
            reason="tree-changed",
        )
        in line
        for line in logs
    )

    store.put_branch(PROJECT, "feature/branch", runartifacts.step_kind("coverage"), b"garbage")
    res, logs = _consume_with_ctx(repo, "run-2", bound="feature/branch")
    assert "ABSENT" in res["output"]
    assert any(
        t(
            "steps.shell.input_absent_branch",
            kind="coverage",
            path="coverage.xml",
            branch="feature/branch",
            reason="invalid",
        )
        in line
        for line in logs
    )

    store.delete_branch(PROJECT, "feature/branch", runartifacts.step_kind("coverage"))
    expired = config.utcnow() - runartifacts.BRANCH_ARTIFACT_TTL - timedelta(days=1)
    _put_branch(repo, "feature/branch", b"old", created_at=expired)
    res, logs = _consume_with_ctx(repo, "run-2", bound="feature/branch")
    assert "ABSENT" in res["output"]
    assert any(
        t(
            "steps.shell.input_absent_branch",
            kind="coverage",
            path="coverage.xml",
            branch="feature/branch",
            reason="expired",
        )
        in line
        for line in logs
    )


def test_branch_unresolved_and_provider_failure_leave_absent(repo, monkeypatch):
    res, logs = _consume_with_ctx(repo, "run-2", {"pr_number": "7"})
    assert res["ok"] is True
    assert "ABSENT" in res["output"]
    assert any(t("steps.shell.branch_no_repository") in line for line in logs)

    def boom(*a, **k):
        raise RuntimeError("host down")

    monkeypatch.setattr(hosting, "get_provider", boom)
    res, logs = _consume_with_ctx(repo, "run-2", {"repository": "o/r", "pr_number": "7"})
    assert res["ok"] is True
    assert "ABSENT" in res["output"]
    assert any(t("steps.shell.branch_lookup_failed", error="host down") in line for line in logs)
    assert not (repo / "coverage.xml").exists()


def test_provider_resolves_pr_head_and_hits_branch_scope(repo, monkeypatch):
    _put_branch(repo, "pr-head", b"provider-data")
    calls: list[tuple] = []

    class Host:
        def get_pr(self, ref, number):
            calls.append((ref, number))
            return SimpleNamespace(head_ref="pr-head")

    monkeypatch.setattr(hosting, "get_provider", lambda *a, **k: Host())
    res, logs = _consume_with_ctx(repo, "run-2", {"repository": "o/r", "pr_number": "7"})
    assert "provider-data" in res["output"]
    assert calls == [("o/r", 7)]
    assert any(
        t("steps.shell.input_restored_branch", kind="coverage", path="coverage.xml", branch="pr-head") in line
        for line in logs
    )

    (repo / "coverage.xml").unlink()
    step = {
        "type": "shell",
        "cmd": "if [ -f coverage.xml ]; then cat coverage.xml; else echo ABSENT; fi",
        "inputs": [{"kind": "coverage", "path": "coverage.xml"}],
        "repo": "o/r",
        "pr": "7",
    }
    res = _step_shell(_ctx(repo, run_id="run-3"), step, logs.append)
    assert "provider-data" in res["output"]


def test_pr_head_in_context_beats_provider_and_bound_branch_beats_both(repo, monkeypatch):
    _put_branch(repo, "pr-head", b"pr-data")
    _put_branch(repo, "bound-branch", b"bound-data")
    monkeypatch.setattr(hosting, "get_provider", lambda *a, **k: pytest.fail("provider must not be consulted"))
    res, logs = _consume_with_ctx(
        repo,
        "run-2",
        {"repository": "o/r", "pr_number": "7", "pr_head_ref": "pr-head"},
    )
    assert "pr-data" in res["output"]

    (repo / "coverage.xml").unlink()
    target = pushtarget.RunTarget(PROJECT, "run-2", "{branch}", {"push_branch": "bound-branch"})
    with pushtarget.run_context(target):
        res, logs = _consume_with_ctx(
            repo,
            "run-2",
            {"repository": "o/r", "pr_number": "7", "pr_head_ref": "pr-head"},
        )
    assert "bound-data" in res["output"]
    assert any(
        t("steps.shell.input_restored_branch", kind="coverage", path="coverage.xml", branch="bound-branch") in line
        for line in logs
    )


def test_branch_scope_sandboxed_consumer_receives_input(repo, monkeypatch):
    _put_branch(repo, "feature/branch", b"sandbox-branch")
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")

    def fake(session_id, cmd, workdir, env, timeout, helper_files=(), cancel=None, progress=None, output=None):
        return subprocess.run(["sh", "-c", cmd], cwd=workdir, capture_output=True, text=True)

    monkeypatch.setattr("fabrikant.sandbox.run_shell", fake)
    res, logs = _consume_with_ctx(repo, "run-2", bound="feature/branch", sandboxed=True)
    assert res["ok"] is True
    assert "sandbox-branch" in res["output"]
    assert any(
        t("steps.shell.input_restored_branch", kind="coverage", path="coverage.xml", branch="feature/branch") in line
        for line in logs
    )


@pytest.mark.parametrize(
    ("ctx", "step", "expected"),
    [
        ({"pr_number": "7"}, {}, ("no_repository", {})),
        ({}, {"repo": "o/r"}, ("no_pr_number", {})),
        ({"pr_number": "abc"}, {"repo": "o/r"}, ("bad_pr_number", {"number": "abc"})),
        ({}, {"repo": "o/r", "pr": "7"}, ("no_head", {"repo": "o/r", "number": "7"})),
        ({"repository": "o/r", "pr_number": 7}, {}, ("no_head", {"repo": "o/r", "number": "7"})),
        ({"repository": "o/r", "pr_number": True}, {}, ("no_pr_number", {})),
        ({"pr_url": "https://x/pull/9"}, {"repo": "o/r"}, ("no_head", {"repo": "o/r", "number": "9"})),
    ],
)
def test_unresolved_branch_names_the_reason(monkeypatch, ctx, step, expected):
    host = SimpleNamespace(get_pr=lambda _repo, _number: SimpleNamespace(head_ref=""))
    monkeypatch.setattr(hosting, "get_provider", lambda *a, **k: host)
    name, values = expected
    assert step_artifacts.resolve_branch(ctx, step) == ("", t(f"steps.shell.branch_{name}", **values))


def test_no_inputs_need_no_store(repo):
    assert step_artifacts.load_inputs(PROJECT, RUN_ID, str(repo), [], lambda _m: None) == []


def test_a_store_error_does_not_fail_the_producer(repo, monkeypatch):
    def fail(*_a, **_k):
        raise RunStoreError("database is locked")

    monkeypatch.setattr(type(runartifacts.configured_store()), "put", fail)
    res, logs = _produce(repo)
    assert res["ok"] is True
    assert any(
        t("steps.shell.artifact_not_stored", kind="coverage", error="database is locked") in line for line in logs
    )
