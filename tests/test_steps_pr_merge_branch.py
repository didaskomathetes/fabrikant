"""Step pr_merge: the work branch is deleted after a confirmed merge (issue #558)."""

from __future__ import annotations

import subprocess

from helpers import http_error

from fabrikant import gitops
from fabrikant.failures import GitError
from fabrikant.i18n import t
from fabrikant.steps import pr_merge

BRANCH = "fabrikant/k8s/86"
DELETE_URL = "https://api.github.com/repos/o/r/git/refs/heads/fabrikant/k8s/86"


def _pr(head_ref: str = BRANCH, head_repo: str = "o/r", merged: bool = False) -> dict:
    return {
        "state": "closed" if merged else "open",
        "merged": merged,
        "head": {"sha": "a" * 40, "ref": head_ref, "repo": {"full_name": head_repo}},
        "base": {"ref": "main", "repo": {"full_name": "o/r"}},
    }


def _patch(monkeypatch, pr: dict | None = None, delete_exc: Exception | None = None) -> list[tuple[str, str]]:
    """Fake GitHub: GET returns ``pr``, the merge succeeds, DELETE raises ``delete_exc``; returns the calls."""
    calls: list[tuple[str, str]] = []

    def _api(method, url, token, payload=None, accept=None):
        calls.append((method, url))
        if method == "GET":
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


def test_failed_merge_keeps_the_branch(monkeypatch):
    calls: list[str] = []

    def _api(method, url, token, payload=None, accept=None):
        calls.append(method)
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


def _git_checkout(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


def test_deletion_prunes_the_stale_tracking_ref(monkeypatch, tmp_path):
    _patch(monkeypatch)
    root = _git_checkout(tmp_path)
    synced: list[str] = []
    monkeypatch.setattr(pr_merge, "origin_url", lambda r: "https://github.com/o/r.git")
    monkeypatch.setattr(gitops, "sync_tracking_ref", lambda r, b: synced.append(b) or False)
    assert _run(ctx={"workdir": str(root)})["ok"] is True
    assert synced == [BRANCH]


def test_no_prune_without_origin_or_checkout(monkeypatch, tmp_path):
    _patch(monkeypatch)
    root = _git_checkout(tmp_path)
    synced: list[str] = []
    monkeypatch.setattr(pr_merge, "origin_url", lambda r: "")
    monkeypatch.setattr(gitops, "sync_tracking_ref", lambda r, b: synced.append(b) or False)
    assert _run(ctx={"workdir": str(root)})["ok"] is True
    assert _run(ctx={"workdir": str(tmp_path / "missing")})["ok"] is True
    assert synced == []


def test_failed_prune_is_a_warning(monkeypatch, tmp_path):
    _patch(monkeypatch)
    root = _git_checkout(tmp_path)

    def _boom(r, b):
        raise GitError("git update-ref -d failed", "")

    monkeypatch.setattr(pr_merge, "origin_url", lambda r: "https://github.com/o/r.git")
    monkeypatch.setattr(gitops, "sync_tracking_ref", _boom)
    res = _run(ctx={"workdir": str(root)})
    assert res["ok"] is True
    assert t("steps.pr_merge.branch_kept", branch=BRANCH, detail="git update-ref -d failed") in res["summary"]
