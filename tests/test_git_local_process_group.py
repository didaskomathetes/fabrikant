"""Local git calls in worktree helpers and the git step run through the process-group helper.

They keep their timeout, hardened environment, captured output and exit-code-as-data semantics while a
timeout also kills children the git command spawned.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from fabrikant import config, gitops, procs
from fabrikant.failures import GitError
from fabrikant.gitenv import GIT_CONFIG_COUNT, GIT_CONFIG_KEY, GIT_CONFIG_VALUE, HOOKS_PATH, NO_HOOKS
from fabrikant.steps import git as git_step


def _make_repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "f.txt").write_text("x")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c1"], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "HEAD:refs/heads/main"], check=True)
    return repo


def _hooks_off(env: dict[str, str]) -> bool:
    entries = [
        (env.get(GIT_CONFIG_KEY.format(i)), env.get(GIT_CONFIG_VALUE.format(i)))
        for i in range(int(env.get(GIT_CONFIG_COUNT, "0")))
    ]
    return (HOOKS_PATH, NO_HOOKS) in entries


def test_local_git_calls_keep_timeouts_and_hardened_environment(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    captured: list[tuple[list[str], float, dict[str, str]]] = []
    real_run_group = procs.run_group

    def wrapper(argv, *, timeout: float, **kwargs):
        env = dict(kwargs.get("env") or {})
        captured.append((list(argv), timeout, env))
        return real_run_group(argv, timeout=timeout, **kwargs)

    monkeypatch.setattr(procs, "run_group", wrapper)

    assert gitops._git_common_dir(repo) == repo / ".git"
    assert gitops._git_out(repo, "rev-parse", "HEAD")
    gitops._git_local(repo, "status", "--short")
    assert git_step._run_git(repo, ("diff", "--quiet")).returncode == 0
    assert git_step._configured(repo, "user.name", os.environ) is True
    assert git_step._configured(repo, "user.does-not-exist", os.environ) is False

    spec = {"name": "p", "root": str(repo), "repo": {"branch": "main"}}
    created = gitops.ensure_worktree(spec, "r1")
    assert created.is_dir()
    assert gitops.remove_worktree(repo, created)

    def find(predicate):
        matches = [(argv, timeout, env) for argv, timeout, env in captured if predicate(argv)]
        assert matches, captured
        return matches[0]

    calls = {
        "common": find(lambda a: "--git-common-dir" in a),
        "head": find(lambda a: a[0] == "git" and "rev-parse" in a and "HEAD" in a),
        "out": find(lambda a: a[0] == "git" and a[3:] == ["rev-parse", "HEAD"]),
        "local": find(lambda a: a[0] == "git" and a[3:] == ["status", "--short"]),
        "run_git": find(lambda a: a[0] == "git" and a[3:] == ["diff", "--quiet"]),
        "config": find(lambda a: "config" in a and "--get" in a and "user.name" in a),
        "add": find(lambda a: "worktree" in a and "add" in a),
        "remove": find(lambda a: "worktree" in a and "remove" in a),
    }
    for _name, (_argv, _timeout, env) in calls.items():
        assert _hooks_off(env), _name
    assert calls["common"][1] == 30
    assert calls["head"][1] == 30
    assert calls["out"][1] == 30
    assert calls["local"][1] == 30
    assert calls["run_git"][1] == 300
    assert calls["config"][1] == 60
    assert calls["add"][1] == 300
    assert calls["remove"][1] == 120


def test_local_git_exit_codes_remain_data_and_failures_raise(tmp_path):
    repo = _make_repo(tmp_path)

    assert gitops._git_out(repo, "rev-parse", "--verify", "--quiet", "HEAD")
    assert gitops._git_out(repo, "rev-parse", "--verify", "--quiet", "refs/heads/missing") is None
    assert git_step._resolve_ref(repo, "HEAD")
    assert git_step._resolve_ref(repo, "refs/heads/missing") is None
    (repo / ".git" / "refs/heads/broken").write_text("not a sha\n")
    with pytest.raises(GitError):
        git_step._resolve_ref(repo, "refs/heads/broken")

    gitops._git_local(repo, "status", "--short")
    with pytest.raises(GitError) as failed:
        gitops._git_local(repo, "rev-parse", "--verify", "--quiet", "refs/heads/missing")
    assert "failed" in str(failed.value)

    assert git_step._nothing_staged(repo) is True
    (repo / "f.txt").write_text("changed\n")
    subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True)
    assert git_step._nothing_staged(repo) is False


def test_local_git_timeout_kills_spawned_grandchild(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "grandchild.pid"
    fake_git = bin_dir / "git"
    fake_git.write_text(f'#!/bin/sh\nsleep 60 &\necho $! > "{pid_file}"\nsleep 60\n')
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    real_run_group = procs.run_group

    def short_timeout(argv, *, timeout: float, **kwargs):
        return real_run_group(argv, timeout=0.3, **kwargs)

    monkeypatch.setattr(procs, "run_group", short_timeout)

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        gitops._git_out(tmp_path, "status")
    assert time.monotonic() - started < 5

    pid = int(pid_file.read_text().strip())

    def alive() -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        stat = Path(f"/proc/{pid}/stat")
        return not stat.exists() or stat.read_text().split()[2] != "Z"

    deadline = time.monotonic() + 5
    while alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not alive(), f"background child {pid} survived the timeout"
