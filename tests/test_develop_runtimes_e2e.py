"""The bundled ``develop`` loop end to end, on the host, in the Docker sandbox and on Kubernetes (ADR 0075 12.2).

Real engine, real template (``use: develop``), real git with a bare ``origin``, the real ``claude_code``
backend and the real shell steps. Stand-ins: the ``claude`` program (``tests/sandbox_stub/claude``), the
GitHub API and the human gate's LLM opinion. No LLM is called and no credential is used.

Where the builder agent, the sandboxed ``lint``/``test`` steps, the reviewer and the fix checks run is
chosen by the ``agent_runtime`` fixture (``host``, ``docker`` with the stub image, ``kubernetes``).
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from fabrikant import config, engine, gitops
from fabrikant.steps import human_gate, pr_review

PROJECT = "develop-e2e"
REPO = "o/r"
ISSUE = 42
PR_NUMBER = 7
BRANCH = f"fabrikant/auto/{ISSUE}"
# The stand-in builder writes this line (tests/sandbox_stub/claude); the stand-in reviewer approves it.
ANSWER = "answer = 42"
LINT_CMD = f"grep -q '{ANSWER}' app.py && echo lint-ok"
TEST_CMD = 'test "$(cat app.py)" = "answer = 42" && echo test-ok'


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@dataclass
class _GitHub:
    """What the loop did on the stand-in GitHub."""

    origin: Path
    created: list[dict] = field(default_factory=list)
    reviews: list[str] = field(default_factory=list)
    merged: list[dict] = field(default_factory=list)

    def api(self, method, url, token, payload=None, accept=None):
        if url.endswith("/graphql"):
            return {"data": {"repository": {"pullRequest": {}}}}
        if method == "GET" and "/pulls?head=" in url:
            return []
        if method == "GET" and "/compare/" in url:
            return {"ahead_by": 1, "behind_by": 0}
        if method == "POST" and url.endswith("/pulls"):
            self.created.append(payload or {})
            return {"number": PR_NUMBER, "html_url": f"https://github.com/{REPO}/pull/{PR_NUMBER}"}
        if method == "GET" and url.endswith(f"/pulls/{PR_NUMBER}/files"):
            return [{"filename": "app.py", "additions": 1, "deletions": 1, "patch": f"+{ANSWER}"}]
        if method == "GET" and url.endswith(f"/pulls/{PR_NUMBER}"):
            head = _git(self.origin, "rev-parse", BRANCH).strip()
            return {"head": {"sha": head, "ref": BRANCH}, "base": {"ref": "main"}, "mergeable": True}
        if method == "POST" and url.endswith(f"/pulls/{PR_NUMBER}/reviews"):
            self.reviews.append(payload["event"])
        if method == "PUT" and url.endswith(f"/pulls/{PR_NUMBER}/merge"):
            self.merged.append(payload or {})
            return {"merged": True}
        return {}


@pytest.fixture
def github(tmp_path, monkeypatch) -> tuple[_GitHub, Path]:
    origin, root = tmp_path / "origin.git", tmp_path / "checkout"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(root))
    for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
        _git(root, "config", key, value)
    (root / "README.md").write_text("readme\n")
    (root / "app.py").write_text("answer = 0\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    _git(root, "push", "-q", "origin", "HEAD:main")
    hub = _GitHub(origin)
    monkeypatch.setattr(gitops, "_gh_api", hub.api)
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "token")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "token")
    monkeypatch.setattr(gitops, "_gh_diff", lambda *_: _git(origin, "diff", f"main...{BRANCH}"))
    monkeypatch.setattr(pr_review, "_HEAD_SYNC_INTERVAL_S", 0)

    def opinion(ctx, step, emit):  # the gate's LLM opinion: not critical
        ctx.update(gate_critical=False, gate_reason="not critical")
        return {"ok": True, "summary": "gate_critical=False"}

    monkeypatch.setattr(human_gate, "_step_llm", opinion)
    return hub, root


def _spec(projects_dir: Path, root: Path) -> None:
    # Next to the spec: an absolute prompt_file outside the spec directory cannot be part of the
    # run's spec snapshot and load_spec refuses it (ADR 0075 stage 2).
    (projects_dir / "builder.md").write_text("You are the developer. Make the answer right.\n")
    develop = {
        "use": "develop",
        "with": {
            "repo": REPO,
            "prompt_file": "builder.md",
            "lint_cmd": LINT_CMD,
            "test_cmd": TEST_CMD,
            "builder_backend": "claude_code",
            "builder_model": "builder-model",
            "reviewer_backend": "claude_code",
            "reviewer_model": "reviewer-model",
            "review_rounds": 1,
        },
    }
    spec = {"name": PROJECT, "root": str(root), "repo": {"branch": "main"}, "loops": {"develop": develop}}
    (projects_dir / f"{PROJECT}.fabrikant.yaml").write_text(json.dumps(spec))  # JSON is valid YAML


def test_develop_loop_runs_end_to_end(agent_runtime, projects_dir, runs_dir, github):
    hub, root = github
    _spec(projects_dir, root)
    issue = {"issue_number": str(ISSUE), "issue_title": "Fix the answer", "issue_body": "", "issue_commit_type": "fix"}

    rec = engine.run_loop(PROJECT, "develop", trigger=f"on_issue:#{ISSUE}", initial_vars=issue)

    log = (config.RUNS_DIR / PROJECT / f"{rec['id']}.log").read_text(encoding="utf-8")
    # Tier 2: every step passed, the run ends only after the operator's approval (the template's tier gate).
    assert rec["status"] == "needs_approval" and rec["waiting_step"] == "tier-approval", log
    steps = {s["name"]: s for s in rec["steps"]}
    assert list(steps) == [
        "prepare",
        "changes",
        "autofix",
        "lint",
        "test",
        "ship",
        "pr",
        "review",
        "gate",
        "merge",
        "tier-approval",
    ]
    assert all(s["status"] == "pass" for s in rec["steps"][:-1]), log
    assert steps["lint"]["summary"] == "lint-ok" and steps["test"]["summary"] == "test-ok"
    # The builder's change was committed and pushed, the PR created, approved and merged.
    assert _git(hub.origin, "show", f"{BRANCH}:app.py").strip() == ANSWER
    assert hub.created and hub.created[0]["head"] == BRANCH
    assert hub.reviews == ["APPROVE"] and len(hub.merged) == 1
    sandboxed = agent_runtime != "host"
    assert (", sandbox)" in log) is sandboxed
