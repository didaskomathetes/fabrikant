"""A sandboxed agent session gets the remote default branch, like a sandboxed shell step.

End to end through the one-shot backend and `execution.exchange` (the host-exchange test runtime runs the
real sandbox entrypoint as a host process)."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest
from sandbox_runtimes import _configure_host_exchange

from fabrikant import sandbox
from fabrikant.backends import OneShotCliBackend

_ORIGIN_MAIN = "refs/remotes/origin/main"
_POLL_DEADLINE_S = 30.0


def _sh(cwd: Path, *cmd: str) -> str:
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(wt: Path, name: str) -> str:
    (wt / name).write_text(f"{name}\n")
    _sh(wt, "git", "add", "-A")
    _sh(wt, "git", "commit", "-q", "-m", name)
    return _sh(wt, "git", "rev-parse", "HEAD")


class _ScriptBackend(OneShotCliBackend):
    """An agent that runs a fixed shell script in its clone."""

    name = "script"

    def __init__(self, script: str):
        super().__init__()
        self.script = script

    def _cli(self) -> str:
        return "sh"

    def _build_cmd(self) -> list[str]:
        return ["sh", "-c", f"cat >/dev/null; set -e; {self.script}"]

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        return {"status": "done" if returncode == 0 else "failed", "text": out, "err": err}


def _run(script: str, workdir: Path) -> dict:
    be = _ScriptBackend(script)
    sid = be.create_task(str(workdir), "t")
    be.send_prompt(sid, "prompt", str(workdir))
    deadline = time.monotonic() + _POLL_DEADLINE_S
    while (res := be.poll(sid, str(workdir)))["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
    return res


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Host worktree on a branch with one commit; `origin/main` moved on by one commit since."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _sh(wt, "git", "init", "-q", "-b", "main")
    _sh(wt, "git", "config", "user.name", "t")
    _sh(wt, "git", "config", "user.email", "t@t")
    _commit(wt, "old.txt")
    _commit(wt, "base.txt")
    _sh(wt, "git", "checkout", "-q", "-b", "work")
    _commit(wt, "branch.txt")
    _sh(wt, "git", "checkout", "-q", "main")
    _sh(wt, "git", "update-ref", _ORIGIN_MAIN, _commit(wt, "upstream.txt"))
    _sh(wt, "git", "checkout", "-q", "work")
    return wt


def test_agent_can_diff_against_the_default_branch(repo, monkeypatch):
    """The repo's own checks run `git merge-base origin/main HEAD`; without the ref they exit with 128."""
    _configure_host_exchange(monkeypatch)
    (repo / "uncommitted.txt").write_text("u\n")
    res = _run("git diff --name-only $(git merge-base origin/main HEAD) HEAD; git rev-list --count HEAD", repo)
    assert res["status"] == "done", res
    # The branch's own change, not upstream's; and only the history above the merge-base (#148).
    assert res["text"].split() == ["branch.txt", "uncommitted.txt", "3"]


def test_merging_the_default_branch_keeps_the_published_commit_as_parent(repo, monkeypatch):
    """The container's `origin/main` is a rebuilt commit; a merge of it must still count as a merge of the
    published one, or the next commit carries all of upstream's changes as the run's own (#832)."""
    _configure_host_exchange(monkeypatch)
    ident = "git -c user.name=a -c user.email=a@a"
    res = _run(f"{ident} merge -q --no-edit origin/main; echo fix > fix.txt", repo)
    assert res["status"] == "done", res
    head, upstream = _sh(repo, "git", "rev-parse", "HEAD"), _sh(repo, "git", "rev-parse", _ORIGIN_MAIN)
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "result")
    assert _sh(repo, "git", "rev-list", "--parents", "-n", "1", "HEAD").split()[1:] == [head, upstream]
    assert _sh(repo, "git", "diff", "--name-only", f"{_ORIGIN_MAIN}...HEAD").split() == ["branch.txt", "fix.txt"]


def _take_over(repo: Path, script: str) -> tuple[list[str], list[str]]:
    """Run the agent script, commit its result; (parents of that commit, its three-dot diff against main)."""
    res = _run(script, repo)
    assert res["status"] == "done", res
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "result")
    parents = _sh(repo, "git", "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    return parents, _sh(repo, "git", "diff", "--name-only", f"{_ORIGIN_MAIN}...HEAD").split()


@pytest.mark.parametrize("command", ["merge -q --ff-only origin/main", "rebase -q origin/main"])
def test_fast_forward_to_the_default_branch_keeps_the_published_commit_as_parent(repo, monkeypatch, command):
    """A branch without own commits moves onto the rebuilt `origin/main` without a merge commit; upstream's
    changes must not count as the run's own there either (#832)."""
    _configure_host_exchange(monkeypatch)
    _sh(repo, "git", "reset", "-q", "--hard", "main~1")
    parents, changed = _take_over(repo, f"git {command}; echo fix > fix.txt")
    assert parents == [_sh(repo, "git", "rev-parse", _ORIGIN_MAIN)]  # git drops HEAD: main contains it
    assert changed == ["fix.txt"]


def test_merging_the_branch_into_the_default_branch_keeps_the_published_commit_as_parent(repo, monkeypatch):
    """The same merge the other way round: `origin/main` is the first parent."""
    _configure_host_exchange(monkeypatch)
    head, upstream = _sh(repo, "git", "rev-parse", "HEAD"), _sh(repo, "git", "rev-parse", _ORIGIN_MAIN)
    ident = "git -c user.name=a -c user.email=a@a"
    script = (
        f"b=$(git rev-parse HEAD); git checkout -q -b x origin/main; {ident} merge -q --no-edit $b; echo fix > fix.txt"
    )
    parents, changed = _take_over(repo, script)
    assert parents == [head, upstream]
    assert changed == ["branch.txt", "fix.txt"]


def test_agent_runs_in_a_shallow_clone_without_a_merge_base(repo, tmp_path, monkeypatch):
    """A clone that cuts off the merge-base cannot bundle its `origin/main` with history; the session must start
    and see the branch's files, not its history."""
    _configure_host_exchange(monkeypatch)
    clone = tmp_path / "clone"
    _sh(tmp_path, "git", "clone", "-q", "--depth", "1", "--branch", "main", f"file://{repo}", str(clone))
    _sh(clone, "git", "fetch", "-q", "--depth", "1", "origin", "+work:refs/remotes/origin/work")
    _sh(clone, "git", "checkout", "-q", "-b", "work", "origin/work")
    res = _run("git ls-tree --name-only origin/main; git rev-list --count origin/main; echo fix > fix.txt", clone)
    assert res["status"] == "done", res
    assert res["text"].split() == ["base.txt", "old.txt", "upstream.txt", "1"]
    assert (clone / "fix.txt").read_text() == "fix\n"


def test_agent_without_a_default_branch_still_runs(repo, monkeypatch):
    _configure_host_exchange(monkeypatch)
    _sh(repo, "git", "update-ref", "-d", _ORIGIN_MAIN)
    res = _run("git for-each-ref refs/remotes; git rev-list --count HEAD", repo)
    assert res["status"] == "done", res
    assert res["text"].split() == ["1"]


def test_host_session_does_not_resolve_the_default_branch(repo, monkeypatch):
    """Without the sandbox the agent works in the worktree itself, which has the ref."""
    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda *a: False)
    monkeypatch.setattr(sandbox, "default_branch_refs", lambda workdir: pytest.fail("not needed on the host"))
    assert _run("git rev-parse origin/main", repo)["status"] == "done"
