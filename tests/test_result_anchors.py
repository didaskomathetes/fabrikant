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

from fabrikant import sandbox, specs
from fabrikant.backends import AgentBackend, OneShotCliBackend
from fabrikant.i18n import t as _t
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
    """The issue's scenario: with `result_branches: ["{pr_head_ref}"]` the result is applied."""
    _configure_host_exchange(monkeypatch)
    be = _CheckoutBackend(pr_repo)
    step = {agent_step.RESULT_BRANCHES_KEY: ["{pr_head_ref}"]}
    ctx = {"pr_head_ref": _PR_BRANCH}  # the runtime PR context key (`scheduler.pr_vars`, `RESERVED_VARS`)
    assert agent_step._apply_result_anchors(cast(AgentBackend, be), ctx, step) is None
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
        (["{pr_head_ref}", " ", "main"], {}, ("refs/remotes/origin/main",)),  # unresolved/empty skipped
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


@pytest.mark.parametrize("step_type", ["shell", "review", "pr_review"])
def test_result_branches_rejected_on_other_step_types(step_type):
    (err,) = specs._validate_step_common({"type": step_type, agent_step.RESULT_BRANCHES_KEY: ["main"]}, "s")
    assert err == _t("specs.result_branches_only_for_agent", where="s")


def test_result_branches_allowed_on_agent_steps():
    assert specs._validate_step_common({"type": "agent", agent_step.RESULT_BRANCHES_KEY: ["main"]}, "s") == []


def test_rejection_with_github_identity_is_not_restarted(pr_repo, monkeypatch):
    """#595: with a GitHub identity the agent pushes and replies itself — a rejected result fails the step
    as an `outcome` instead of restarting a session that would repeat those effects."""
    _configure_host_exchange(monkeypatch)
    monkeypatch.setattr(agent_step, "github_env", lambda role: {"GH_TOKEN": ""})
    be = _CheckoutBackend(pr_repo)
    assert agent_step._apply_github_identity(cast(AgentBackend, be), {"github_identity": "dev"}) is None
    assert be.retry_rejected_result is False
    res = _run(be, pr_repo)
    assert res["status"] == "failed" and not res.get("retryable")
    assert res["failure_kind"] == "outcome"
    assert not (pr_repo / "fix.txt").exists()


def test_rejection_without_github_identity_is_still_restarted(monkeypatch):
    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda *a: True)
    be = _CheckoutBackend(Path("."))
    assert agent_step._apply_github_identity(cast(AgentBackend, be), {}) is None
    assert be.retry_rejected_result is True


def _anchor_warnings(step: dict, path: Path | None = None, **spec_extra) -> list[str]:
    spec: dict = {
        "repo": {"branch": "main"},
        "loops": {"reply": {"steps": [{"name": "reply", "type": "agent", **step}]}},
    }
    spec.update(spec_extra)
    if path is not None:
        spec["_path"] = str(path)
    return specs._result_anchor_warnings(spec)


@pytest.mark.parametrize(
    ("prompt", "warns"),
    [
        ("1. `git checkout <headRefName>` (PR branch)", True),
        ("git checkout {pr_head_branch}", True),
        ("git checkout feat/x", True),
        ("git checkout feat/v2.api", True),
        ("please run `gh pr checkout 42` first", True),
        ("git checkout --track origin/x", True),
        ("git checkout -t origin/x", True),
        ("git checkout -B feat origin/feat", True),
        ("git switch --detach origin/x", True),
        ("git -C repo checkout feat", True),
        ("git checkout -b fabrikant/x  # new branch from the base", False),
        ("git switch -c topic", False),
        ("git checkout -- src/a.py", False),
        ("git checkout main", False),
        ("git checkout origin/main", False),
        ("git checkout {base}", False),
        ("git checkout {branch}", False),
        ("git checkout HEAD", False),
        ("git checkout origin/HEAD", False),
        ("git checkout .", False),
        ("git checkout ..", False),
        ("git checkout ./src/a.py", False),
        ("git checkout ../a.py", False),
        ("git checkout HEAD -- a.py", False),
        ("git checkout <file>", True),
        ("git checkout master", True),
        ("don't run `git checkout feat/x`", False),
        ("never `git checkout feat/x`", False),
        ("do NOT git checkout main", False),
        ("do NOT run `git checkout feat/x`", False),
        ("do NOT `gh pr checkout 42`", False),
        ("Instead of `git checkout main`, run `git checkout feat/x`", True),
        ("commit and push", False),
    ],
)
def test_checkout_prompt_without_result_branches_warns(prompt, warns):
    """#595: a prompt that checks out another branch needs `result_branches`, else validate warns.

    Base/HEAD checkouts, explicit path restores, new-branch flags and negated prose are not result
    checkouts; base names come from the spec, not a hardcoded list."""
    expected = [
        _t("specs.result_branches_missing_warning", where="loop reply step 0", key=agent_step.RESULT_BRANCHES_KEY)
    ]
    assert _anchor_warnings({"prompt": prompt}) == (expected if warns else [])


def test_configured_base_branch_vars_and_placeholders_do_not_warn():
    for target in ("develop", "origin/develop"):
        assert _anchor_warnings({"prompt": f"git checkout {target}"}, repo={"branch": "develop"}) == []
    assert _anchor_warnings({"prompt": "git checkout main"}, repo={"branch": "develop"}) != []
    assert _anchor_warnings({"prompt": "git checkout trunk"}, vars={"base": "trunk"}) == []
    assert _anchor_warnings({"prompt": "git checkout release"}, vars={"branch": "release"}) == []
    assert _anchor_warnings({"prompt": "git checkout {base} {branch}"}) == []


def test_unconfigured_base_branch_name_is_not_assumed():
    for target in ("main", "master", "trunk", "develop"):
        assert _anchor_warnings({"prompt": f"git checkout {target}"}, repo={}) != []


def test_checkout_heuristic_is_linear_on_repeated_global_options():
    """CodeQL code-scanning/40: the old nested-quantifier regex backtracked exponentially on `git -C -C ...`."""
    prompt = "git " + "-C " * 2000 + "checkout feat/x"
    started = time.monotonic()
    assert _anchor_warnings({"prompt": prompt}) != []
    assert time.monotonic() - started < 1.0


def test_identity_warnings_wires_result_anchor_warning_to_sandbox_state(monkeypatch):
    spec = {
        "name": "p",
        "repo": {"branch": "main"},
        "loops": {"l": {"steps": [{"name": "reply", "type": "agent", "prompt": "git checkout feat/x"}]}},
    }
    expected = [_t("specs.result_branches_missing_warning", where="loop l step 0", key=agent_step.RESULT_BRANCHES_KEY)]
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    assert specs.identity_warnings(spec) == expected
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    assert specs.identity_warnings(spec) == []


def test_checkout_prompt_with_result_branches_does_not_warn():
    assert (
        _anchor_warnings(
            {"prompt": "git checkout {pr_head_branch}", agent_step.RESULT_BRANCHES_KEY: ["{pr_head_branch}"]}
        )
        == []
    )


def test_checkout_prompt_file_is_read_relative_to_the_spec(tmp_path):
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "reply.md").write_text("git checkout feat/x\n", encoding="utf-8")
    spec_path = tmp_path / "p.fabrikant.yaml"
    assert len(_anchor_warnings({"prompt_file": "prompts/reply.md"}, spec_path)) == 1
    assert _anchor_warnings({"prompt_file": "prompts/missing.md"}, spec_path) == []


def test_non_agent_steps_never_warn():
    spec = {"loops": {"l": {"steps": [{"name": "s", "type": "shell", "cmd": "git checkout main"}]}}}
    assert specs._result_anchor_warnings(spec) == []
