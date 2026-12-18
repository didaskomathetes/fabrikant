"""Step pr_merge: the work branch is deleted after a confirmed merge (issue #558)."""

from __future__ import annotations

import subprocess

import pytest
from helpers import http_error

from fabrikant import gitops
from fabrikant.hosting import HostingNotSupported, spec_context
from fabrikant.hosting.github import GitHubProvider
from fabrikant.i18n import t
from fabrikant.steps import git, pr_merge

BRANCH = "fabrikant/k8s/86"
DELETE_URL = "https://api.github.com/repos/o/r/git/refs/heads/fabrikant/k8s/86"


def _pr(head_ref: str = BRANCH, head_repo: str = "o/r", merged: bool = False, base_ref: str = "main") -> dict:
    return {
        "state": "closed" if merged else "open",
        "merged": merged,
        "head": {"sha": "a" * 40, "ref": head_ref, "repo": {"full_name": head_repo}},
        "base": {"ref": base_ref, "repo": {"full_name": "o/r"}},
    }


def _patch(
    monkeypatch, pr: dict | None = None, delete_exc: Exception | None = None, default_branch: str = ""
) -> list[tuple[str, str]]:
    """Fake GitHub: GET returns ``pr`` (``GET /repos/o/r``: ``{"default_branch": ...}``), the merge succeeds,
    DELETE raises ``delete_exc``; returns the calls."""
    calls: list[tuple[str, str]] = []

    def _api(method, url, token, payload=None, accept=None):
        calls.append((method, url))
        if url.endswith("/graphql"):
            return {"data": {"repository": {"pullRequest": {}}}}
        if method == "GET":
            if default_branch and url.rstrip("/").endswith("/repos/o/r"):
                return {"default_branch": default_branch}
            return pr or _pr()
        if method == "DELETE" and delete_exc is not None:
            raise delete_exc
        return {"merged": True, "html_url": "https://gh/pull/7"}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": f"tok-{role}")
    monkeypatch.setattr(gitops, "_gh_api", _api)
    return calls


def _run(ctx: dict | None = None, step: dict | None = None, emitted: list[str] | None = None) -> dict:
    sink = emitted.append if emitted is not None else None
    return pr_merge._step_pr_merge(
        {"pr_number": "7", "branch": BRANCH, **(ctx or {})}, {"repo": "o/r", **(step or {})}, sink
    )


def test_direct_merge_deletes_the_work_branch(monkeypatch):
    calls = _patch(monkeypatch)
    res = _run()
    assert res["ok"] is True
    assert ("DELETE", DELETE_URL) in calls
    assert t("steps.pr_merge.branch_deleted", branch=BRANCH) in res["summary"]


def test_already_merged_pr_deletes_the_leftover_branch(monkeypatch):
    calls = _patch(monkeypatch, pr=_pr(merged=True))
    res = _run()
    assert res["ok"] is True and res["verdict"] == pr_merge.VERDICT_MERGED
    assert ("DELETE", DELETE_URL) in calls


def test_delete_branch_false_keeps_the_branch(monkeypatch):
    calls = _patch(monkeypatch)
    res = _run(step={"delete_branch": False})
    assert res["ok"] is True
    assert all(method != "DELETE" for method, _ in calls)


def test_no_branch_in_context_deletes_nothing(monkeypatch):
    calls = _patch(monkeypatch)
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r"})
    assert res["ok"] is True
    assert all(method != "DELETE" for method, _ in calls)


def test_another_head_or_a_fork_is_never_deleted(monkeypatch):
    for pr in (_pr(head_ref="someone-else"), _pr(head_repo="fork/r")):
        calls = _patch(monkeypatch, pr=pr)
        assert _run()["ok"] is True
        assert all(method != "DELETE" for method, _ in calls)


def _protected_note(branch: str) -> str:
    return t("steps.pr_merge.branch_kept", branch=branch, detail=t("steps.pr_merge.branch_protected"))


def test_default_branch_head_is_never_deleted(monkeypatch):
    """Issue #602: a release PR ``main → release/0.4.0`` merged by a manual run (``branch=main``) must not delete
    the repository's default branch, even though the run's branch matches the PR head."""
    calls = _patch(monkeypatch, pr=_pr(head_ref="main", base_ref="release/0.4.0"), default_branch="main")
    emitted: list[str] = []
    res = _run(ctx={"branch": "main"}, emitted=emitted)
    assert res["ok"] is True
    assert all(method != "DELETE" for method, _ in calls)
    assert _protected_note("main") in res["summary"]
    assert any(_protected_note("main") in line for line in emitted)


def test_spec_repo_branch_is_never_deleted(monkeypatch):
    """Issue #602: the spec's configured base (``repo.branch``, here the non-default ``develop``) is never deleted,
    also when it is not the host's default branch and not the PR's base."""
    calls = _patch(monkeypatch, pr=_pr(head_ref="develop", base_ref="release/1"), default_branch="main")
    with spec_context({"repo": {"branch": "develop"}}):
        res = _run(ctx={"branch": "develop"})
    assert res["ok"] is True
    assert all(method != "DELETE" for method, _ in calls)
    assert _protected_note("develop") in res["summary"]


def test_pr_base_branch_is_never_deleted(monkeypatch):
    """Issue #602: a head that is the merged PR's base branch is never deleted."""
    calls = _patch(monkeypatch, pr=_pr(head_ref="release/1", base_ref="release/1"), default_branch="main")
    res = _run(ctx={"branch": "release/1"})
    assert res["ok"] is True
    assert all(method != "DELETE" for method, _ in calls)
    assert _protected_note("release/1") in res["summary"]


def test_base_start_variable_is_never_deleted(monkeypatch):
    """Issue #602: a ``base`` start variable naming the head branch protects it too."""
    calls = _patch(monkeypatch, pr=_pr(head_ref="integration", base_ref="release/1"), default_branch="main")
    res = _run(ctx={"branch": "integration", "base": "integration"})
    assert res["ok"] is True
    assert all(method != "DELETE" for method, _ in calls)
    assert _protected_note("integration") in res["summary"]


def test_host_without_default_branch_still_protects_the_spec_branch(monkeypatch):
    """Issue #602: a host that does not report a default branch (GitLab) contributes nothing, but the spec's
    ``repo.branch`` still guards — and a host failure to report it must not break the deletion of a work branch."""

    def _unsupported(self, ref):
        raise HostingNotSupported("github: default_branch")

    monkeypatch.setattr(GitHubProvider, "default_branch", _unsupported)
    calls = _patch(monkeypatch, pr=_pr(head_ref="develop", base_ref="release/1"))
    with spec_context({"repo": {"branch": "develop"}}):
        res = _run(ctx={"branch": "develop"})
    assert res["ok"] is True
    assert all(method != "DELETE" for method, _ in calls)
    assert _protected_note("develop") in res["summary"]


def test_failed_merge_keeps_the_branch(monkeypatch):
    calls: list[str] = []

    def _api(method, url, token, payload=None, accept=None):
        calls.append(method)
        if url.endswith("/graphql"):
            return {"data": {"repository": {"pullRequest": {}}}}
        if method == "GET":
            return _pr()
        return {"merged": False, "message": "nope"}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _api)
    assert _run()["ok"] is False
    assert "DELETE" not in calls


def test_failed_deletion_is_a_warning_not_a_failure(monkeypatch):
    _patch(monkeypatch, delete_exc=http_error(403, DELETE_URL, "Forbidden"))
    emitted: list[str] = []
    res = _run(emitted=emitted)
    assert res["ok"] is True
    kept = t("steps.pr_merge.branch_kept", branch=BRANCH, detail="")
    assert kept in res["summary"]
    assert any(kept in line for line in emitted)


def _sh(repo, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _server_repo(tmp_path):
    """A shared server repo with a bare origin; the merged work branch is pushed and checked out (like the run's
    worktree), its tracking ref present. Returns (repo, origin, head sha of the work branch)."""
    origin = tmp_path / "origin.git"
    _sh(tmp_path, "init", "--bare", "-q", "-b", "main", str(origin))
    repo = tmp_path / "repo"
    _sh(tmp_path, "init", "-q", "-b", "main", str(repo))
    _sh(repo, "config", "user.email", "t@t")
    _sh(repo, "config", "user.name", "t")
    (repo / "sub").mkdir()
    (repo / "sub" / "f.txt").write_text("x")
    _sh(repo, "add", ".")
    _sh(repo, "commit", "-q", "-m", "c1")
    _sh(repo, "remote", "add", "origin", str(origin))
    _sh(repo, "push", "-q", "origin", "main")
    _sh(repo, "checkout", "-q", "-b", BRANCH)
    (repo / "work.txt").write_text("merged work")
    _sh(repo, "add", ".")
    _sh(repo, "commit", "-q", "-m", "merged work")
    _sh(repo, "push", "-q", "-u", "origin", BRANCH)
    return repo, origin, _sh(repo, "rev-parse", "HEAD")


def _patch_host(monkeypatch, origin, head_sha: str) -> list[tuple[str, str]]:
    """Fake GitHub whose DELETE really deletes the branch on the bare ``origin``."""
    pr = _pr()
    pr["head"]["sha"] = head_sha
    calls = _patch(monkeypatch, pr=pr)
    api = gitops._gh_api

    def _api(method, url, token, payload=None, accept=None):
        if method == "DELETE":
            _sh(origin, "update-ref", "-d", f"refs/heads/{BRANCH}")
        return api(method, url, token, payload, accept)

    monkeypatch.setattr(gitops, "_gh_api", _api)
    return calls


def _refs(repo) -> str:
    return _sh(repo, "for-each-ref", f"refs/heads/{BRANCH}", f"refs/remotes/origin/{BRANCH}")


def test_merge_removes_the_local_branch_so_a_refeed_starts_from_the_base(monkeypatch, tmp_path):
    """Issue #558/#323: the shared repo keeps neither the local branch nor its tracking ref; the git step of the next
    feed starts the work branch from the base instead of continuing the merged one."""
    repo, origin, head = _server_repo(tmp_path)
    _patch_host(monkeypatch, origin, head)

    res = _run(ctx={"workdir": str(repo)})

    assert res["ok"] is True and t("steps.pr_merge.branch_deleted", branch=BRANCH) in res["summary"]
    assert _refs(repo) == ""
    assert _sh(repo, "rev-parse", "HEAD") == head  # this worktree was detached, its files untouched
    assert (repo / "work.txt").exists()
    _sh(repo, "checkout", "-q", "main")
    refeed = {"project": "p", "loop": "l", "run_id": "r2", "workdir": str(repo)}
    git._step_git(refeed, {"branch": BRANCH, "base": "main"})
    assert _sh(repo, "log", "-1", "--format=%s") == "c1"


def test_subpath_workdir_still_cleans_the_repo(monkeypatch, tmp_path):
    repo, origin, head = _server_repo(tmp_path)
    _patch_host(monkeypatch, origin, head)

    assert _run(ctx={"workdir": str(repo / "sub")})["ok"] is True
    assert _refs(repo) == ""


def test_a_branch_pushed_again_since_the_merge_is_kept(monkeypatch, tmp_path):
    repo, origin, _head = _server_repo(tmp_path)
    calls = _patch_host(monkeypatch, origin, "b" * 40)  # the merged head is not the branch's head any more

    res = _run(ctx={"workdir": str(repo)})

    assert res["ok"] is True
    assert all(method != "DELETE" for method, _ in calls)
    moved = t("steps.pr_merge.branch_kept", branch=BRANCH, detail=t("steps.pr_merge.branch_moved"))
    assert moved in res["summary"]
    assert _refs(repo) != ""


def test_failed_local_deletion_is_its_own_warning(monkeypatch, tmp_path):
    """The host branch is gone (reported so); a local branch checked out in another worktree only warns."""
    repo, origin, head = _server_repo(tmp_path)
    _sh(repo, "checkout", "-q", "--detach")
    _sh(repo, "worktree", "add", "-q", str(tmp_path / "other"), BRANCH)
    _patch_host(monkeypatch, origin, head)
    emitted: list[str] = []

    res = _run(ctx={"workdir": str(repo)}, emitted=emitted)

    assert res["ok"] is True
    assert t("steps.pr_merge.branch_deleted", branch=BRANCH) in res["summary"]
    kept = t("steps.pr_merge.local_branch_kept", branch=BRANCH, detail="")
    assert kept in res["summary"] and any(kept in line for line in emitted)
    assert _sh(repo, "for-each-ref", f"refs/remotes/origin/{BRANCH}") == ""  # the tracking ref is pruned anyway


def test_no_local_cleanup_without_origin_or_checkout(monkeypatch, tmp_path):
    calls = _patch(monkeypatch)
    root = tmp_path / "plain"
    _sh(tmp_path, "init", "-q", str(root))
    monkeypatch.setattr(gitops, "sync_tracking_ref", lambda r, b: pytest.fail("no origin: nothing to sync"))
    assert _run(ctx={"workdir": str(root)})["ok"] is True
    assert _run(ctx={"workdir": str(tmp_path / "missing")})["ok"] is True
    assert [method for method, _ in calls].count("DELETE") == 2
