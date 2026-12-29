"""Shipped dogfood coverage wiring: develop publishes report + stamp, sonar-pr consumes them."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import yaml
from test_sandbox import _run_container
from test_sonar_scan import _serve, _sonar_stub, _stub

from fabrikant import runartifacts, sandbox, spec_expand, step_artifacts
from fabrikant.engine_checkpoint import _drop_step_artifacts
from fabrikant.steps import _step_shell

ROOT = Path(__file__).resolve().parent.parent
SPEC_PATH = ROOT / "projects" / "fabrikant.fabrikant.yaml"
PROJECT = "proj"
BRANCH = "feature/branch"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text("coverage.xml\n.fabrikant/\n")
    (repo / "main.py").write_text("print('v1')\n")
    scripts = repo / "scripts"
    scripts.mkdir()
    (scripts / "sonar-scan.sh").write_text("exit 99\n")  # the worktree's copy must never run on the host
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "-u", "origin", "main")
    _git(repo, "checkout", "-q", "-b", BRANCH)
    _git(repo, "push", "-q", "-u", "origin", BRANCH)
    _git(repo, "checkout", "-q", "main")
    return repo, _git(repo, "rev-parse", BRANCH)


def _steps() -> dict[str, dict]:
    spec = spec_expand.expand_spec(yaml.safe_load(SPEC_PATH.read_text()), SPEC_PATH)
    develop = spec["loops"]["develop"]["steps"]
    test_i = next(i for i, st in enumerate(develop) if st["name"] == "test")
    sonar = {st["name"]: st for st in spec["loops"]["sonar-pr"]["steps"]}
    return {"test": develop[test_i], "producer": develop[test_i + 1], "scan": sonar["scan"]}


def _consumer_env(monkeypatch, tmp_path: Path, url: str, head: str) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    _stub(bindir, "scanner", "exit 1")
    _stub(bindir, "gh", f"printf '7\\t{BRANCH}\\tmain\\t{head}\\n'")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SONAR_HOST_URL", url)
    monkeypatch.setenv("SONAR_TOKEN", "tok")
    monkeypatch.setenv("SONAR_READY_TIMEOUT", "1")
    monkeypatch.setenv("SONAR_TEST_CMD", "echo ran > tests-ran; echo '<coverage/>' > coverage.xml")
    monkeypatch.setenv("SONAR_SCANNER", "scanner")
    monkeypatch.setenv("SONAR_LINT_CMD", "")


def _consume(repo: Path, step: dict, run_id: str, head: str, logs: list[str]) -> dict:
    ctx = {
        "workdir": str(repo),
        "project": PROJECT,
        "run_id": run_id,
        "repo": "o/r",
        "pr_number": "7",
        "pr_head_ref": BRANCH,
        "pr_head_sha": head,
    }
    return _step_shell(ctx, step, logs.append)


def _store_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv(runartifacts.STORE_ENV, "directory")
    monkeypatch.setenv(runartifacts.DIR_ENV, str(tmp_path / "artifacts"))


def test_same_run_producer_and_consumer_wiring(tmp_path, monkeypatch):
    """The shipped producer stores both artifacts; the scan inputs restore them in the same run."""
    _store_env(monkeypatch, tmp_path)
    repo, _ = _repo(tmp_path)
    steps = _steps()
    _git(repo, "checkout", "-q", BRANCH)
    (repo / "coverage.xml").write_text("<coverage/>")
    logs: list[str] = []
    res = _step_shell({"workdir": str(repo), "project": PROJECT, "run_id": "run-1"}, steps["producer"], logs.append)
    assert res["ok"] is True, res
    assert (repo / ".fabrikant" / "coverage.tree").is_file()
    store = runartifacts.configured_store()
    assert store.exists(PROJECT, "run-1", runartifacts.step_kind("coverage"))
    assert store.exists(PROJECT, "run-1", runartifacts.step_kind("coverage-tree"))

    (repo / "coverage.xml").unlink()
    shutil.rmtree(repo / ".fabrikant")
    probe = {
        "type": "shell",
        "cmd": "cat coverage.xml; echo; cat .fabrikant/coverage.tree",
        "inputs": steps["scan"]["inputs"],
    }
    res = _step_shell({"workdir": str(repo), "project": PROJECT, "run_id": "run-1"}, probe, logs.append)
    assert res["ok"] is True, res
    assert "<coverage/>" in res["output"]
    assert step_artifacts.tree_hash(str(repo), ["coverage.xml", ".fabrikant/coverage.tree"]) in res["output"]


def test_coverage_of_a_sandboxed_test_step_reaches_the_store(tmp_path, monkeypatch):
    """coverage.xml is ignored and stays in the container; the test command's copy in the session directory leaves it."""
    _store_env(monkeypatch, tmp_path)
    repo, _ = _repo(tmp_path)
    steps = _steps()
    _git(repo, "checkout", "-q", BRANCH)
    pytest_cmd, separator, copy_cmd = steps["test"]["cmd"].partition(" && ")
    assert steps["test"]["sandboxed"] is True
    assert separator and pytest_cmd.endswith("--cov-report=xml:coverage.xml")
    exchange = sandbox.prepare_exchange("cov-1", str(repo))
    done = _run_container(exchange, tmp_path, f"echo '<coverage/>' > coverage.xml && {copy_cmd}")
    assert done.returncode == 0, done.stderr
    assert sandbox.finish_exchange(exchange, str(repo)) is None
    assert not (repo / "coverage.xml").exists()

    logs: list[str] = []
    res = _step_shell({"workdir": str(repo), "project": PROJECT, "run_id": "run-1"}, steps["producer"], logs.append)
    assert res["ok"] is True, res
    assert runartifacts.configured_store().exists(PROJECT, "run-1", runartifacts.step_kind("coverage")), logs
    assert not (repo / ".fabrikant-session" / "coverage.xml").exists()


def test_later_run_restores_branch_coverage_and_scan_reuses_it(tmp_path, monkeypatch):
    """End to end through the shipped wiring: earlier develop run's report is reused on the same head;
    a changed tree misses and reruns the tests."""
    _store_env(monkeypatch, tmp_path)
    repo, head = _repo(tmp_path)
    steps = _steps()
    _git(repo, "checkout", "-q", BRANCH)
    (repo / "coverage.xml").write_text("<coverage/>")
    logs: list[str] = []
    res = _step_shell({"workdir": str(repo), "project": PROJECT, "run_id": "run-1"}, steps["producer"], logs.append)
    assert res["ok"] is True, res
    _drop_step_artifacts(PROJECT, "run-1", logs.append, branch=BRANCH)
    (repo / "coverage.xml").unlink()
    shutil.rmtree(repo / ".fabrikant")
    _git(repo, "checkout", "-q", "--detach", f"origin/{BRANCH}")

    with _serve(_sonar_stub()) as url:
        _consumer_env(monkeypatch, tmp_path, url, head)
        logs = []
        res = _consume(repo, steps["scan"], "run-2", head, logs)
        assert "stamped for the current tree" in res.get("output", ""), res
        assert "tests skipped" in res.get("output", "")
        assert not (repo / "tests-ran").exists()

        # Same branch, changed head: the old artifact is stale and the scan runs the tests again.
        (repo / "main.py").write_text("print('v2')\n")
        _git(repo, "commit", "-qam", "change")
        new_head = _git(repo, "rev-parse", "HEAD")
        _git(repo, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}")
        (repo / "coverage.xml").unlink()
        shutil.rmtree(repo / ".fabrikant")
        logs = []
        _consume(repo, steps["scan"], "run-3", new_head, logs)
        assert (repo / "tests-ran").exists()
        assert any("tree-changed" in line for line in logs)
