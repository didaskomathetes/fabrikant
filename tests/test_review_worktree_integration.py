"""What a review session changes must not reach the pull request (``fabrikant.review_worktree``).

Integration tests: real engine, git (with a bare ``origin``), run worktree, review and fix round and
the real ``claude_code`` backend. Only the ``claude`` program (``tests/sandbox_stub/claude``) and the
GitHub API are stand-ins.

``host`` runs the stand-in as a host process. ``docker`` runs it in a real agent container, so the
changes travel back through the sandbox exchange; it needs the image from ``tests/sandbox_stub``::

    docker build -t fabrikant-sandbox-stub tests/sandbox_stub
    FABRIKANT_TEST_SANDBOX_IMAGE=fabrikant-sandbox-stub uv run pytest -m docker
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from fabrikant import config, engine, gitops, sandbox
from fabrikant.i18n import t
from fabrikant.steps import pr_review

STUB_DIR = Path(__file__).parent / "sandbox_stub"
IMAGE_ENV = "FABRIKANT_TEST_SANDBOX_IMAGE"
PROJECT = "guard"
BRANCH = "feature/answer"
PR_NUMBER = 7
# What the stand-in reviewer changes in both runtimes (the container never sends its hidden file back).
LEFT_BEHIND = ("uv.lock", ".gitignore", "README.md", "app.py")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@dataclass
class _Repos:
    origin: Path  # bare repository standing in for GitHub
    root: Path  # the project's checkout
    reviews: list[str] = field(default_factory=list)  # events posted by the reviewer


@pytest.fixture(params=["host", pytest.param("docker", marks=pytest.mark.docker)])
def agent_runtime(request, monkeypatch) -> str:
    # The backend wants `claude` on the host PATH even when it runs in the container.
    monkeypatch.setenv("PATH", f"{STUB_DIR}{os.pathsep}{os.environ['PATH']}")
    if request.param == "host":
        return "host"
    image = os.environ.get(IMAGE_ENV)
    if not image:
        pytest.skip(f"{IMAGE_ENV} is not set (see the module docstring)")
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv(sandbox.IMAGE_VAR, image)
    monkeypatch.setenv(sandbox.NETWORK_VAR, "none")  # the stand-in needs no network
    return "docker"


@pytest.fixture
def repos(tmp_path, monkeypatch) -> _Repos:
    origin, root = tmp_path / "origin.git", tmp_path / "checkout"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(root))
    for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
        _git(root, "config", key, value)
    (root / "README.md").write_text("readme\n")
    (root / ".gitignore").write_text("*.log\n")
    (root / "app.py").write_text("answer = 0\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    _git(root, "push", "-q", "origin", "HEAD:main")
    repos = _Repos(origin, root)
    _fake_github(monkeypatch, repos)
    return repos


def _fake_github(monkeypatch, repos: _Repos) -> None:
    """The pull request is whatever ``origin`` holds on ``BRANCH``."""

    def api(method, url, token, payload=None, accept=None):
        if method == "GET" and url.endswith(f"/pulls/{PR_NUMBER}"):
            return {"head": {"sha": _git(repos.origin, "rev-parse", BRANCH).strip()}}
        if method == "POST" and url.endswith(f"/pulls/{PR_NUMBER}/reviews"):
            repos.reviews.append(payload["event"])
        return {}

    monkeypatch.setattr(gitops, "_gh_api", api)
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "token")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "token")
    monkeypatch.setattr(gitops, "_gh_diff", lambda *_: _git(repos.origin, "diff", f"main...{BRANCH}"))
    monkeypatch.setattr(pr_review, "_HEAD_SYNC_INTERVAL_S", 0)


def _run(projects_dir, repos: _Repos, *steps: dict, with_repo: bool = True) -> dict:
    spec = {"name": PROJECT, "root": str(repos.root), "loops": {"t": {"steps": list(steps)}}}
    if with_repo:
        spec["repo"] = {"branch": "main"}
    (projects_dir / f"{PROJECT}.fabrikant.yaml").write_text(json.dumps(spec))  # JSON is valid YAML
    return engine.run_loop(PROJECT, "t")


def _log(record: dict) -> str:
    return (config.RUNS_DIR / PROJECT / f"{record['id']}.log").read_text(encoding="utf-8")


BUILD = {
    "type": "shell",
    "name": "build",
    "cmd": f"git checkout -q -b {BRANCH} && echo 'answer = 41' > app.py && git commit -qam build "
    f"&& git push -q origin {BRANCH}",
}
PR_REVIEW = {
    "type": "pr_review",
    "name": "review",
    "repo": "o/r",
    "pr": str(PR_NUMBER),
    "backend": "claude_code",
    "model": "reviewer-model",
    "fix_backend": "claude_code",
    "fix_model": "builder-model",
    "max_rounds": 1,
}


def test_fix_round_pushes_only_the_developers_changes(agent_runtime, projects_dir, runs_dir, repos):
    record = _run(projects_dir, repos, BUILD, PR_REVIEW)

    assert record["status"] == "pass", _log(record)
    assert repos.reviews == ["REQUEST_CHANGES", "APPROVE"]
    assert _git(repos.origin, "diff", "--name-only", f"{BRANCH}~1", BRANCH).split() == ["app.py"]
    assert _git(repos.origin, "show", f"{BRANCH}:app.py") == "answer = 42\n"
    assert _git(repos.origin, "ls-tree", "--name-only", BRANCH).split() == [".gitignore", "README.md", "app.py"]
    discarded = [line for line in _log(record).splitlines() if t("review_worktree.discarded", paths="") in line]
    assert len(discarded) == 2  # one per review round
    assert all(path in discarded[0] for path in LEFT_BEHIND)
    # Only a host session leaves the hidden file behind, so this also proves where the stand-in ran.
    assert ("hidden.txt" in discarded[0]) is (agent_runtime == "host")


def test_review_step_leaves_the_run_worktree_unchanged(agent_runtime, projects_dir, runs_dir, repos):
    record = _run(
        projects_dir,
        repos,
        {"type": "review", "name": "critique", "backend": "claude_code", "model": "m", "target": "+answer = 42"},
        {"type": "shell", "name": "check", "cmd": 'test -z "$(git status --porcelain --untracked-files=all)"'},
    )

    assert record["status"] == "pass", _log(record)


def test_checkout_not_created_by_fabrikant_is_only_reported(agent_runtime, projects_dir, runs_dir, repos):
    """No ``repo`` block: the run works in ``root`` itself, where somebody else may be editing."""
    record = _run(
        projects_dir,
        repos,
        {"type": "review", "name": "critique", "backend": "claude_code", "model": "m", "target": "+answer = 42"},
        with_repo=False,
    )

    assert record["status"] == "pass", _log(record)
    assert (repos.root / "uv.lock").exists()
    assert "uv.lock" in _log(record)
