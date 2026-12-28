"""Workflow files need the `workflows` permission: early outcome failure in the agent step and
`environment` classification of a push the host refuses for the missing permission (ADR 0035)."""

from __future__ import annotations

import contextlib
import email.message
import io
import subprocess
import urllib.error
from pathlib import Path

import pytest
from test_apicommit import commit, git, remote  # noqa: F401

from fabrikant import apicommit, gitops, pushpolicy
from fabrikant.engine import run_loop
from fabrikant.failures import FailureKind, GitError
from fabrikant.hosting import spec_context
from fabrikant.steps import agent as agent_step
from fabrikant.steps import git as git_step

WORKFLOW = ".github/workflows/ci.yml"
REFUSAL = (
    "! [remote rejected] feat -> feat (refusing to allow a GitHub App to create or update workflow "
    f"'{WORKFLOW}' without 'workflows' permission)"
)


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


def _repo(tmp_path: Path, branch: str = "main") -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", branch, str(repo)], check=True)
    git(repo, "config", "user.email", "t@e")
    git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("a\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "origin", branch)
    return repo, origin


def test_workflow_paths_are_unwritable_unless_routed_through_push_identity():
    plain = pushpolicy.PushPolicy()
    assert plain.unwritable_workflow_paths(["a.txt", WORKFLOW, ".github/workflows"]) == (
        ".github/workflows",
        WORKFLOW,
    )
    assert plain.unwritable_workflow_paths(["a.txt"]) == ()
    decide_workflow = pushpolicy.PushPolicy.from_spec(
        {"push_identity": "p", "protected_paths": [{"paths": [".github/workflows/"], "action": "decide"}]}
    )
    assert decide_workflow.unwritable_workflow_paths([WORKFLOW]) == ()
    decide_other = pushpolicy.PushPolicy.from_spec(
        {"push_identity": "p", "protected_paths": [{"paths": ["docs/"], "action": "decide"}]}
    )
    assert decide_other.unwritable_workflow_paths([WORKFLOW]) == (WORKFLOW,)
    block_workflow = pushpolicy.PushPolicy.from_spec(
        {"protected_paths": [{"paths": [".github/workflows/"], "action": "block"}]}
    )
    assert block_workflow.unwritable_workflow_paths([WORKFLOW]) == (WORKFLOW,)
    block_wins = pushpolicy.PushPolicy.from_spec(
        {
            "push_identity": "p",
            "protected_paths": [
                {"paths": [".github/workflows/"], "action": "decide"},
                {"paths": [WORKFLOW], "action": "block"},
            ],
        }
    )
    assert block_wins.unwritable_workflow_paths([WORKFLOW, ".github/workflows/other.yml"]) == (WORKFLOW,)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (REFUSAL, (WORKFLOW, "workflows")),
        (
            "error: refusing to allow an OAuth App to update workflow "
            "'docs/ci/my workflow.yml' without 'workflows' permission",
            ("docs/ci/my workflow.yml", "workflows"),
        ),
        (
            "refusing to allow a GitHub App to update workflow .github/workflows/x.yml without contents permission",
            (".github/workflows/x.yml", "contents"),
        ),
        ("fatal: something odd", None),
    ],
)
def test_git_permission_refusal_parses_refused_path_and_permission(text, expected):
    from fabrikant.failures import classify_git_output, git_permission_refusal

    assert git_permission_refusal(text) == expected
    if expected:
        assert classify_git_output(text) is FailureKind.ENVIRONMENT


def test_push_refused_for_missing_workflows_permission_is_environment_with_path_and_permission(tmp_path):
    repo, origin = _repo(tmp_path, "feat")
    hook = origin / "hooks" / "pre-receive"
    hook.write_text(f'#!/bin/sh\necho "{REFUSAL}" >&2\nexit 1\n')
    hook.chmod(0o755)
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / WORKFLOW).write_text("on: push\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "wf")

    with spec_context({}):
        res = git_step._step_git({"workdir": str(repo), "project": "p", "run_id": "r"}, {"push": True})

    assert res["ok"] is False and res["failure_kind"] == FailureKind.ENVIRONMENT.value
    assert WORKFLOW in res["summary"] and "workflows" in res["summary"]
    assert "missing 'workflows' permission" in res["summary"]


def test_remote_git_error_keeps_failure_classifications(tmp_path):
    repo, origin = _repo(tmp_path, "feat")
    hook = origin / "hooks" / "pre-receive"
    hook.write_text(f'#!/bin/sh\necho "{REFUSAL}" >&2\nexit 1\n')
    hook.chmod(0o755)
    (repo / "b.txt").write_text("b\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "b")
    with spec_context({}), pytest.raises(GitError) as exc:
        apicommit.push_branch(repo, "feat")
    assert exc.value.failure.kind is FailureKind.ENVIRONMENT
    assert WORKFLOW in str(exc.value) and "workflows" in str(exc.value)

    hook.write_text("#!/bin/sh\necho 'fatal: something odd' >&2\nexit 1\n")
    with spec_context({}), pytest.raises(GitError) as exc2:
        apicommit.push_branch(repo, "feat")
    assert exc2.value.failure.kind is FailureKind.UNKNOWN


def test_remote_git_error_token_retry_names_refusal(tmp_path, monkeypatch):
    repo, _origin = _repo(tmp_path, "feat")
    git(repo, "remote", "set-url", "origin", "https://github.com/o/r.git")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.delenv("FABRIKANT_ENV_FILE", raising=False)

    def failing_git(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", REFUSAL)

    monkeypatch.setattr(gitops.netretry, "run_git", failing_git)
    with spec_context({}), pytest.raises(GitError) as exc:
        apicommit.push_branch(repo, "feat")
    assert exc.value.failure.kind is FailureKind.ENVIRONMENT
    assert str(exc.value) == f"push refused: missing 'workflows' permission for {WORKFLOW}"


def test_api_push_refusal_missing_workflows_permission_is_environment(remote, monkeypatch):  # noqa: F811
    repo, _bare, fake = remote  # noqa: F811
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    commit(repo, "wf", **{".github__workflows__ci.yml": "on: push\n"})

    def refuse(method, url, token, payload=None, accept=None):
        if method == "POST" and url.endswith("/git/commits"):
            raise _http(
                403,
                "refusing to allow a GitHub App to create or update workflow "
                f"'{WORKFLOW}' without 'workflows' permission",
            )
        return fake(method, url, token, payload, accept)

    monkeypatch.setattr(gitops, "_gh_api", refuse)
    with spec_context({}), pytest.raises(GitError) as exc:
        gitops_commit_via_api(repo)
    assert exc.value.failure.kind is FailureKind.ENVIRONMENT
    assert WORKFLOW in str(exc.value) and "workflows" in str(exc.value)


def _http(code: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://api.github.com/x", code, "Forbidden", email.message.Message(), io.BytesIO(body.encode())
    )


def test_api_push_non_refusal_403_stays_http_error(remote, monkeypatch):  # noqa: F811
    repo, _bare, fake = remote  # noqa: F811
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    commit(repo, "wf", **{".github__workflows__ci.yml": "on: push\n"})

    def refuse(method, url, token, payload=None, accept=None):
        if method == "POST" and url.endswith("/git/commits"):
            raise _http(403, '{"message": "Resource not accessible by integration"}')
        return fake(method, url, token, payload, accept)

    monkeypatch.setattr(gitops, "_gh_api", refuse)
    with spec_context({}), pytest.raises(urllib.error.HTTPError) as exc:
        gitops_commit_via_api(repo)
    assert exc.value.code == 403
    assert b"Resource not accessible by integration" in exc.value.read()


def test_api_push_refusal_body_read_error_reraises_original(remote, monkeypatch):  # noqa: F811
    repo, _bare, fake = remote  # noqa: F811
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    commit(repo, "wf", **{".github__workflows__ci.yml": "on: push\n"})

    class BrokenBody(io.BytesIO):
        def read(self, *args):
            raise OSError("body gone")

    def refuse(method, url, token, payload=None, accept=None):
        if method == "POST" and url.endswith("/git/commits"):
            raise urllib.error.HTTPError(
                "https://api.github.com/x", 403, "Forbidden", email.message.Message(), BrokenBody()
            )
        return fake(method, url, token, payload, accept)

    monkeypatch.setattr(gitops, "_gh_api", refuse)
    with spec_context({}), pytest.raises(urllib.error.HTTPError) as exc:
        gitops_commit_via_api(repo)
    assert exc.value.code == 403


def gitops_commit_via_api(repo: Path) -> None:
    with gitops.project_github({gitops.SPEC_COMMIT_VIA_KEY: gitops.COMMIT_VIA_API}):
        apicommit.push_branch(repo, "feat", repo="o/r")


def _agent_spec(projects_dir: Path, root: Path, name: str, extra: str = "") -> None:
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {root}\n{extra}loops:\n  s:\n    steps:\n"
        "      - {name: changes, type: agent, backend: opencode, model: m, prompt: build}\n"
        f"      - {{name: lint, type: shell, cmd: 'echo ran > {root}/lint-ran.gz'}}\n"
        f"      - {{name: test, type: shell, cmd: 'echo ran > {root}/test-ran.gz'}}\n"
    )


def _write_workflow_agent(monkeypatch, *, commit_change: bool = False):
    def fake_agent(ctx, step, emit, prompt):
        target = Path(ctx["workdir"]) / WORKFLOW
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("on: push\n")
        if commit_change:
            git(Path(ctx["workdir"]), "add", ".")
            git(Path(ctx["workdir"]), "commit", "-q", "-m", "workflow")
        return {"ok": True, "summary": "done"}

    monkeypatch.setattr(agent_step, "_run_agent", fake_agent)
    monkeypatch.setattr(agent_step, "_memory_offered", lambda ctx, step: False)


@pytest.mark.parametrize("commit_change", [False, True])
def test_workflow_change_without_permission_fails_agent_step_before_lint_and_test(
    runs_dir, projects_dir, tmp_path, monkeypatch, commit_change
):
    root, _origin = _repo(tmp_path)
    _agent_spec(projects_dir, root, "wp_early")
    _write_workflow_agent(monkeypatch, commit_change=commit_change)

    rec = run_loop("wp_early", "s")

    assert rec["status"] == "fail"
    changes = next(s for s in rec["steps"] if s["name"] == "changes")
    assert changes["status"] == "fail" and changes["failure_kind"] == "outcome"
    assert WORKFLOW in changes["summary"] and "workflows" in changes["summary"]
    assert not (root / "lint-ran.gz").exists() and not (root / "test-ran.gz").exists()
    assert [s["name"] for s in rec["steps"]] == ["changes"]


@pytest.mark.parametrize(
    "error",
    [
        GitError("git push failed: Could not resolve host: github.com", "Could not resolve host: github.com"),
        pushpolicy.PushBlocked("push of feat refused: it touches blocked paths (secrets/key.txt) — nothing pushed", ""),
    ],
    ids=["network", "push-blocked"],
)
def test_step_git_push_reraises_non_refusal_git_errors(tmp_path, monkeypatch, error):
    repo, _origin = _repo(tmp_path, "feat")

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(git_step, "push_branch", fail)
    with spec_context({}), pytest.raises(type(error)) as exc:
        git_step._step_git({"workdir": str(repo), "project": "p", "run_id": "r"}, {"push": True})
    assert exc.value is error


def test_agent_early_check_takes_memory_proposals_before_returning(tmp_path, monkeypatch):
    root, _origin = _repo(tmp_path)
    _write_workflow_agent(monkeypatch)
    monkeypatch.setattr(agent_step, "_memory_offered", lambda ctx, step: True)
    monkeypatch.setattr(agent_step.memory_proposals, "prepare", lambda workdir: "")
    monkeypatch.setattr(agent_step.memory_gateway, "session", lambda *a, **k: contextlib.nullcontext(""))
    taken: list[tuple] = []
    monkeypatch.setattr(agent_step.memory_proposals, "take", lambda *args: taken.append(args))

    res = agent_step._step_agent(
        {"workdir": str(root), "project": "p", "run_id": "r"},
        {"name": "changes", "prompt": "build"},
        lambda *_a, **_k: None,
    )

    assert res["ok"] is False and res["failure_kind"] == FailureKind.OUTCOME.value
    assert len(taken) == 1
    assert taken[0][:3] == (str(root), "r", "changes")


def test_workflow_change_routed_to_push_identity_keeps_todays_behaviour(runs_dir, projects_dir, tmp_path, monkeypatch):
    root, _origin = _repo(tmp_path)
    rules = "push_identity: workflow_pusher\nprotected_paths:\n  - {paths: [.github/workflows/], action: decide}\n"
    _agent_spec(projects_dir, root, "wp_routed", rules)
    _write_workflow_agent(monkeypatch)

    rec = run_loop("wp_routed", "s")

    assert rec["status"] == "pass", rec
    assert (root / "lint-ran.gz").exists() and (root / "test-ran.gz").exists()


def test_changed_paths_excludes_published_commits_brought_in(tmp_path):
    repo, _origin = _repo(tmp_path, "main")
    base = pushpolicy.worktree_head(repo)
    assert base is not None
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / WORKFLOW).write_text("on: push\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "human workflow")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "-b", "feat", base)
    (repo / "own.txt").write_text("own\n")
    git(repo, "add", "own.txt")
    git(repo, "commit", "-q", "-m", "own")
    git(repo, "fetch", "-q", "origin")
    git(repo, "merge", "-q", "--no-edit", "origin/main")

    assert pushpolicy.changed_paths(repo, base) == ("own.txt",)
    (repo / WORKFLOW).write_text("on: [push, pull_request]\n")
    assert pushpolicy.changed_paths(repo, base) == (WORKFLOW, "own.txt")


def test_changed_paths_excludes_fast_forwarded_published_commit(tmp_path):
    repo, _origin = _repo(tmp_path, "main")
    base = pushpolicy.worktree_head(repo)
    assert base is not None
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / WORKFLOW).write_text("on: push\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "human workflow")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "-b", "feat", base)
    git(repo, "fetch", "-q", "origin")
    git(repo, "merge", "-q", "--ff-only", "origin/main")

    assert pushpolicy.changed_paths(repo, base) == ()
    (repo / "own.txt").write_text("own\n")
    assert pushpolicy.changed_paths(repo, base) == ("own.txt",)


def test_changed_paths_from_subpath_lists_repo_relative_untracked(tmp_path):
    repo, _origin = _repo(tmp_path)
    base = pushpolicy.worktree_head(repo)
    assert base is not None
    sub = repo / "sub"
    sub.mkdir()
    (sub / "own.txt").write_text("own\n")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / WORKFLOW).write_text("on: push\n")

    assert pushpolicy.changed_paths(sub, base) == (WORKFLOW, "sub/own.txt")
    with spec_context({}):
        assert pushpolicy.unwritable_change(sub, base) == ((WORKFLOW,), "workflows")


def test_early_check_infers_other_host_from_remote(tmp_path):
    repo, _origin = _repo(tmp_path)
    head = pushpolicy.worktree_head(repo)
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / WORKFLOW).write_text("on: push\n")
    with spec_context({}):
        assert pushpolicy.unwritable_change(repo, head) == ((WORKFLOW,), "workflows")
    git(repo, "remote", "set-url", "origin", "https://gitlab.example.com/o/r.git")
    with spec_context({}):
        assert pushpolicy.unwritable_change(repo, head) is None
    with spec_context({"hosting": "github"}):
        assert pushpolicy.unwritable_change(repo, head) == ((WORKFLOW,), "workflows")


def test_agent_early_check_skips_other_hosts_and_non_git_dirs(tmp_path, monkeypatch):
    root, _origin = _repo(tmp_path)
    head = pushpolicy.worktree_head(root)
    assert head is not None
    assert pushpolicy.changed_paths(root, head) == ()
    assert pushpolicy.changed_paths(root, None) == ()
    assert pushpolicy.worktree_head(tmp_path) is None
    assert pushpolicy.changed_paths(tmp_path, "HEAD") == ()
    with spec_context({}):
        assert pushpolicy.unwritable_change(root, head) is None
    with spec_context({"hosting": "gitlab"}):
        assert pushpolicy.unwritable_change(root, "HEAD") is None

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr(pushpolicy.subprocess, "run", timeout)
    assert pushpolicy.worktree_head(root) is None
    assert pushpolicy.changed_paths(root, "HEAD") == ()


@pytest.mark.parametrize(
    ("origin", "github"),
    [
        ("ssh://git@ssh.github.com:443/o/r.git", True),
        ("https://gitlab.example.org/g/p.git", False),
        ("codecommit::us-east-1://repo", False),
    ],
)
def test_unwritable_change_follows_the_host_of_origin(monkeypatch, tmp_path, origin, github):
    monkeypatch.setattr(pushpolicy, "changed_paths", lambda root, base: (WORKFLOW,))
    monkeypatch.setattr(pushpolicy, "_git_output", lambda root, *args: origin)
    monkeypatch.setattr(pushpolicy.PushPolicy, "unwritable_workflow_paths", lambda self, paths: tuple(paths))
    expected = ((WORKFLOW,), pushpolicy.WORKFLOWS_PERMISSION) if github else None
    assert pushpolicy.unwritable_change(tmp_path, None) == expected
