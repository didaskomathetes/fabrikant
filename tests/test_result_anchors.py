"""#581: an agent step names `result_branches`, the sandboxed agent checks that branch out and commits on it.

End to end through the agent step's anchor wiring, the one-shot backend and `execution.exchange` (the
host-exchange test runtime runs the real sandbox entrypoint as a host process)."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import cast

import pytest
from sandbox_runtimes import _configure_host_exchange

from fabrikant import sandbox
from fabrikant.backends import AgentBackend, OneShotCliBackend
from fabrikant.steps import agent as agent_step

_PR_BRANCH = "feat/flow-map"
_POLL_DEADLINE_S = 30.0


def _sh(cwd: Path, *cmd: str) -> str:
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class _CheckoutBackend(OneShotCliBackend):
    """The agent of the reply loop: fetch the PR branch from the host repo, check it out, commit a fix."""

    name = "checkout"

    def __init__(self, origin: Path):
        super().__init__()
        self.origin = origin

    def _cli(self) -> str:
        return "sh"

    def _build_cmd(self) -> list[str]:
        script = (
            "cat >/dev/null; set -e; "
            f"git fetch -q {self.origin} +refs/heads/{_PR_BRANCH}:refs/remotes/origin/{_PR_BRANCH}; "
            f"git checkout -q -b {_PR_BRANCH} origin/{_PR_BRANCH}; "
            "echo fix > fix.txt; git add -A; "
            "git -c user.name=a -c user.email=a@a commit -q -m 'fix: review fix'"
        )
        return ["sh", "-c", script]

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        return {"status": "done" if returncode == 0 else "failed", "text": out, "err": err}


@pytest.fixture
def pr_repo(tmp_path: Path) -> Path:
    """Host worktree on `main` with the PR branch one commit ahead, known as `origin/<branch>`."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _sh(wt, "git", "init", "-q", "-b", "main")
    _sh(wt, "git", "config", "user.name", "t")
    _sh(wt, "git", "config", "user.email", "t@t")
    (wt / "a.txt").write_text("a\n")
    _sh(wt, "git", "add", "-A")
    _sh(wt, "git", "commit", "-q", "-m", "init")
    _sh(wt, "git", "checkout", "-q", "-b", _PR_BRANCH)
    (wt / "pr.txt").write_text("pr\n")
    _sh(wt, "git", "add", "-A")
    _sh(wt, "git", "commit", "-q", "-m", "pr work")
    _sh(wt, "git", "update-ref", sandbox.origin_branch_ref(_PR_BRANCH), "HEAD")
    _sh(wt, "git", "checkout", "-q", "main")
    return wt


def _run(be: OneShotCliBackend, workdir: Path) -> dict:
    sid = be.create_task(str(workdir), "t")
    be.send_prompt(sid, "prompt", str(workdir))
    deadline = time.monotonic() + _POLL_DEADLINE_S
    while (res := be.poll(sid, str(workdir)))["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
    return res


def test_reply_result_on_named_pr_branch_is_accepted(pr_repo, monkeypatch):
    """The issue's scenario: with `result_branches: ["{pr_head_branch}"]` the result is applied."""
    _configure_host_exchange(monkeypatch)
    be = _CheckoutBackend(pr_repo)
    step = {agent_step.RESULT_BRANCHES_KEY: ["{pr_head_branch}"]}
    assert agent_step._apply_result_anchors(cast(AgentBackend, be), {"pr_head_branch": _PR_BRANCH}, step) is None
    res = _run(be, pr_repo)
    assert res["status"] == "done", res
    assert (pr_repo / "fix.txt").read_text() == "fix\n"
    assert (pr_repo / "pr.txt").read_text() == "pr\n"


def test_reply_result_without_anchor_is_rejected(pr_repo, monkeypatch):
    """Without `result_branches` the base alone counts, as before (#581's original rejection)."""
    _configure_host_exchange(monkeypatch)
    res = _run(_CheckoutBackend(pr_repo), pr_repo)
    assert res["status"] == "failed"
    assert not (pr_repo / "fix.txt").exists()


@pytest.mark.parametrize(
    ("raw", "ctx", "expected"),
    [
        (None, {}, ()),
        ("{pr_head_ref}", {"pr_head_ref": "feat/x"}, ("refs/remotes/origin/feat/x",)),
        (["{pr_head_branch}", " ", "main"], {}, ("refs/remotes/origin/main",)),  # unresolved/empty skipped
    ],
)
def test_result_branches_become_origin_refs(raw, ctx, expected):
    be = _CheckoutBackend(Path("."))
    step = {} if raw is None else {agent_step.RESULT_BRANCHES_KEY: raw}
    assert agent_step._apply_result_anchors(cast(AgentBackend, be), ctx, step) is None
    assert be.result_refs == expected


def test_invalid_result_branch_is_an_error():
    be = _CheckoutBackend(Path("."))
    err = agent_step._apply_result_anchors(
        cast(AgentBackend, be), {"b": "-x"}, {agent_step.RESULT_BRANCHES_KEY: ["{b}"]}
    )
    assert err is not None and err.startswith(agent_step.RESULT_BRANCHES_KEY)
    assert be.result_refs == ()


def test_result_branches_ignored_for_non_oneshot_backends():
    be = object()
    assert (
        agent_step._apply_result_anchors(cast(AgentBackend, be), {}, {agent_step.RESULT_BRANCHES_KEY: ["main"]}) is None
    )
