"""Step: git (fetch/branch/commit/push, protected branches) + pr (GitHub PR)."""

from __future__ import annotations

import re
import subprocess
import urllib.error

import pytest
from helpers import http_error, not_none

from fabrikant import gitops, validation
from fabrikant.engine import run_loop
from fabrikant.hosting import CompareResult, HostingNotSupported, MergeQueueEntry, MergeQueueStatus, PullRequest
from fabrikant.steps import git, pr, pr_merge


def _make_repo(tmp_path):
    """Local git repo with origin (bare) + one commit on main."""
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


def _ctx(tmp_path):
    return {"project": "p", "loop": "l", "run_id": "r1", "workdir": str(tmp_path)}


# ---------------------------------------------------------------- _git
def test_git_raises_on_error(tmp_path):
    with pytest.raises(RuntimeError, match="git"):
        git._git(_ctx(tmp_path), tmp_path, "rev-parse", "--verify", "missing/ref")


def test_git_returns_stdout_only(tmp_path, monkeypatch):
    """A warning on stderr of a successful command is not output (empty stdout stays empty)."""
    done = subprocess.CompletedProcess([], 0, stdout="", stderr="warning: could not open directory 'x/'")
    monkeypatch.setattr(git, "_run_git", lambda *a, **k: done)
    assert git._git(_ctx(tmp_path), tmp_path, "status", "--porcelain") == ""


# ---------------------------------------------------------------- _step_git
def test_branch_check_reports_a_git_failure(tmp_path):
    """Not "the branch exists" followed by a misleading checkout error (issue #156)."""
    with pytest.raises(RuntimeError, match=r"git rev-parse .*not a git repository"):
        git._step_git(_ctx(tmp_path), {"branch": "fix/7"})


def test_ref_exists(tmp_path):
    repo = _make_repo(tmp_path)

    assert git._ref_exists(repo, "HEAD")
    assert not git._ref_exists(repo, "refs/heads/nope")


@pytest.mark.parametrize(
    ("ref", "content"),
    [("refs/remotes/origin/work", "garbage\n"), ("refs/heads/work", "ref: refs/heads/gone\n")],
    ids=["broken", "dangling"],
)
def test_corrupt_ref_is_not_a_missing_one(tmp_path, ref, content):
    repo = _make_repo(tmp_path)
    path = repo / ".git" / ref
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)

    with pytest.raises(RuntimeError, match="warning: ignoring"):
        git._step_git(_ctx(repo), {"branch": "work"})


def test_config_warning_does_not_make_a_missing_ref_a_failure(tmp_path):
    repo = _make_repo(tmp_path)
    with (repo / ".git" / "config").open("a") as config_file:
        config_file.write("[core]\n\tfsync = bogus\n")

    assert not git._ref_exists(repo, "refs/heads/nope")


def test_step_git_noop(tmp_path):
    res = git._step_git(_ctx(tmp_path), {})
    assert res["ok"] is True
    assert res["summary"] == "kein-op"


def test_step_git_branch_and_commit(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "new.txt").write_text("y")
    res = git._step_git(
        _ctx(repo),
        {"branch": "dev", "commit": {"message": "msg {run_id}"}},
    )
    assert res["ok"] is True
    assert "branch dev" in res["summary"]
    assert "commit" in res["summary"]
    cur = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    assert cur == "dev"
    log = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%s"], capture_output=True, text=True
    ).stdout.strip()
    assert log == "msg r1"


def test_step_git_commit_does_not_run_tracked_hooks(tmp_path):
    """A hook in a ``core.hooksPath`` inside the worktree, which an agent can edit, must not run on the commit."""
    repo = _make_repo(tmp_path)
    hooks = repo / "hooks"
    hooks.mkdir()
    marker = repo / "hook_ran"
    (hooks / "pre-commit").write_text(f"#!/bin/sh\ntouch {marker}\n")
    (hooks / "pre-commit").chmod(0o755)
    subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", "hooks"], check=True)
    (repo / "new.txt").write_text("y")
    res = git._step_git(_ctx(repo), {"commit": {"message": "m"}})
    assert res["ok"] is True
    assert not marker.exists(), "a tracked pre-commit hook ran with fabrikant's rights"


def test_step_git_branch_substitutes_variables(tmp_path):
    # Regression (issue #70): `branch: fabrikant/auto/{issue_number}` was created literally
    # as a branch name — variables must be substituted.
    repo = _make_repo(tmp_path)
    ctx = {**_ctx(repo), "issue_number": "70"}
    res = git._step_git(ctx, {"branch": "fabrikant/auto/{issue_number}"})
    assert res["ok"] is True
    assert "branch fabrikant/auto/70" in res["summary"]
    cur = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    assert cur == "fabrikant/auto/70"


def test_step_git_branch_names_missing_variable(tmp_path):
    # Manual run without --var issue_number: clear message instead of "invalid characters".
    repo = _make_repo(tmp_path)
    with pytest.raises(ValueError, match=r"variable\(s\) missing: issue_number \(manual: --var issue_number=…\)"):
        git._step_git(_ctx(repo), {"branch": "fabrikant/relay/{issue_number}"})


def _subdir_repo(tmp_path):
    """Monorepo case: workdir is a subpath, the change lies at the repo root."""
    repo = _make_repo(tmp_path)
    sub = repo / "proj"
    sub.mkdir()
    (sub / "a.txt").write_text("a")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("on: push")
    return repo, sub


def _committed_files(repo):
    return subprocess.run(
        ["git", "-C", str(repo), "show", "--name-only", "--format=", "HEAD"], capture_output=True, text=True
    ).stdout.split()


def test_step_git_commit_default_stages_repo_root_from_subdir(tmp_path):
    # Regression (issue #83 / PR #201): `.github/` outside the subpath was missing from the commit
    repo, sub = _subdir_repo(tmp_path)
    res = git._step_git(_ctx(sub), {"commit": {"message": "m"}})
    assert res["ok"] is True
    assert sorted(_committed_files(repo)) == [".github/workflows/ci.yml", "proj/a.txt"]


def test_step_git_commit_blocks_on_unstaged_leftovers(tmp_path):
    # Narrow pathspec leaves changes behind → fail instead of silently discarding them
    repo, sub = _subdir_repo(tmp_path)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
    res = git._step_git(_ctx(sub), {"commit": {"add": ["."], "message": "m"}, "push": True})
    assert res["ok"] is False
    assert ".github/workflows/ci.yml" in res["summary"]
    after = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
    assert after == head  # no commit, no push


def test_step_git_commit_clean_tree_is_noop(tmp_path, monkeypatch):
    # Mock git call that returns 'nothing to commit' → successful no-op
    repo = _make_repo(tmp_path)
    real_git = git._git

    def _fake_git(ctx, base, *args):
        if args[:2] == ("commit", "-m"):
            raise RuntimeError(f"git {' '.join(args)}: On branch main\nnothing to commit, working tree clean")
        return real_git(ctx, base, *args)

    monkeypatch.setattr(git, "_git", _fake_git)
    res = git._step_git(_ctx(repo), {"commit": {"message": "msg"}})
    assert res["ok"] is True
    assert "no-op" in res["summary"]


def test_step_git_commit_clean_tree_noop_real_repo(tmp_path):
    # Real integration: repo without changes → no-op, no raise
    repo = _make_repo(tmp_path)
    res = git._step_git(_ctx(repo), {"commit": {"message": "msg"}})
    assert res["ok"] is True
    assert "no-op" in res["summary"]


def test_step_git_noop_commit_clears_unconsumed_merge_state(tmp_path):
    repo = _make_repo(tmp_path)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
        (repo / ".git" / name).write_text(f"{head}\n" if name == "MERGE_HEAD" else "stale\n")
    res = git._step_git(_ctx(repo), {"commit": {"message": "msg"}})
    assert res["ok"] is True
    assert not any((repo / ".git" / name).exists() for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"))


def test_step_git_commit_real_error_still_raises(tmp_path, monkeypatch):
    # Other commit errors stay fatal (behavior unchanged)
    repo = _make_repo(tmp_path)
    (repo / "new.txt").write_text("x")  # staged change → commit path is reached
    real_git = git._git

    def _fake_git(ctx, base, *args):
        if args[:2] == ("commit", "-m"):
            raise RuntimeError("git commit -m msg: some other failure")
        return real_git(ctx, base, *args)

    monkeypatch.setattr(git, "_git", _fake_git)
    with pytest.raises(RuntimeError, match="some other failure"):
        git._step_git(_ctx(repo), {"commit": {"message": "msg"}})


def test_step_git_push(tmp_path):
    repo = _make_repo(tmp_path)
    res = git._step_git(_ctx(repo), {"branch": "dev", "push": True})
    assert res["ok"] is True
    assert "push dev" in res["summary"]


def test_step_git_fetch_uses_authenticated_fetch(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    calls = []
    monkeypatch.setattr(git, "_git_fetch", lambda base, ref=None: calls.append((base, ref)))

    res = git._step_git(_ctx(repo), {"fetch": True})

    assert res["summary"] == "fetch"
    assert calls == [(repo, None)]


def test_step_git_push_protected(tmp_path):
    repo = _make_repo(tmp_path)
    res = git._step_git(_ctx(repo), {"push": True})  # HEAD = main (protected)
    assert res["ok"] is False
    assert "BLOCKED" in res["summary"]


def test_step_git_push_custom_protected(tmp_path):
    from fabrikant.hosting import spec_context

    repo = _make_repo(tmp_path)
    with spec_context({"protected_branches": ["dev"]}):  # the project key; the step-level key is deprecated
        res = git._step_git(_ctx(repo), {"branch": "dev", "push": True})
    assert res["ok"] is False
    assert "dev" in res["summary"]


def test_run_loop_continues_after_clean_tree_commit(runs_dir, projects_dir, tmp_path):
    # run_loop does not abort on a no-op commit and continues with the
    # next step (regression: issue #62).
    root = tmp_path / "root"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "t"], check=True)
    (root / "f.txt").write_text("x")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "c1"], check=True)

    (projects_dir / "gitnoop.fabrikant.yaml").write_text(
        f"name: gitnoop\n"
        f"root: {root}\n"
        "loops:\n"
        "  s:\n"
        "    steps:\n"
        "      - name: commit\n"
        "        type: git\n"
        '        commit: {message: "msg"}\n'
        "      - name: after\n"
        "        type: shell\n"
        '        cmd: "echo done"\n'
    )
    rec = run_loop("gitnoop", "s", trigger="test")
    assert rec["status"] == "pass"
    by_name = {s["name"]: s for s in rec["steps"]}
    assert by_name["commit"]["status"] == "pass"
    assert "no-op" in by_name["commit"]["summary"]
    assert by_name["after"]["status"] == "pass"


# ---------------------------------------------------------------- _step_pr
def test_pr_missing_repo():
    with pytest.raises(ValueError, match="repo"):
        pr._step_pr(_ctx("/tmp"), {})


def test_pr_creates(monkeypatch, tmp_path):
    repo = _make_repo(tmp_path)
    seen = {}

    def _fake(method, url, token, payload=None):
        seen.update(method=method, url=url, token=token, payload=payload)
        return {"number": 7, "html_url": "https://gh/pr/7"}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _fake)
    ctx = _ctx(repo)
    res = pr._step_pr(ctx, {"repo": "o/r", "head": "dev"})
    assert res["ok"] is True
    assert "PR #7" in res["summary"]
    assert seen["method"] == "POST"
    assert seen["url"] == "https://api.github.com/repos/o/r/pulls"
    assert seen["payload"]["head"] == "dev"
    assert seen["payload"]["base"] == "main"
    assert "r1" in seen["payload"]["title"]  # {run_id} substituted
    assert "labels" not in seen["payload"]  # labels never in the create payload (GitHub ignores them)
    # Follow-up steps (pr_review, pr_merge, human_gate) need {pr_number}/{pr_url}
    assert ctx["pr_number"] == "7"
    assert ctx["pr_url"] == "https://gh/pr/7"


def test_pr_title_neutralizes_slice_reference(monkeypatch, tmp_path):
    """Issue #719: a slice title after `fix:` must not close the parent issue on merge."""
    repo = _make_repo(tmp_path)
    seen = {}

    def _fake(method, url, token, payload=None):
        seen.update(payload=payload)
        return {"number": 8, "html_url": "https://gh/pr/8"}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _fake)
    ctx = {**_ctx(repo), "issue_title": "#165.6 Kubernetes run Job manifest"}
    res = pr._step_pr(ctx, {"repo": "o/r", "head": "dev", "title": "fix: {issue_title} (auto)"})
    assert res["ok"] is True
    assert seen["payload"]["title"] == "fix: 165.6 Kubernetes run Job manifest (auto)"


def test_pr_head_and_base_substitute_variables(monkeypatch, tmp_path):
    # Regression (issue #70): `head: fabrikant/auto/{issue_number}` must be substituted,
    # otherwise the PR points at a non-existent branch.
    repo = _make_repo(tmp_path)
    seen = {}

    def _fake(method, url, token, payload=None):
        seen.update(payload=payload)
        return {"number": 8, "html_url": "https://gh/pr/8"}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _fake)
    ctx = {**_ctx(repo), "issue_number": "70"}
    res = pr._step_pr(ctx, {"repo": "o/r", "head": "fabrikant/auto/{issue_number}", "base": "main"})
    assert res["ok"] is True
    assert seen["payload"]["head"] == "fabrikant/auto/70"
    assert seen["payload"]["base"] == "main"


def _get_answer(url: str, listing: list[dict]):
    """Fake GitHub GET: PR list (reuse lookup); ``/pulls/{n}`` (get_pr of the reuse check) → the listed PR;
    ``/compare/`` → not behind the base (no update-branch)."""
    if "/compare/" in url:
        return {"ahead_by": 1, "behind_by": 0}
    if re.search(r"/pulls/\d+$", url):
        return listing[0] if listing else {}
    return listing


def test_pr_reuses_existing_open_pr(monkeypatch, tmp_path):
    """Idempotence: open PR with the same head branch → reused, no create."""
    repo = _make_repo(tmp_path)
    calls: list[tuple[str, str]] = []

    def _fake(method, url, token, payload=None):
        calls.append((method, url))
        if method == "GET":
            return _get_answer(url, [{"number": 42, "html_url": "https://gh/pr/42"}])
        return {"number": 43, "html_url": "https://gh/pr/43"}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _fake)
    ctx = _ctx(repo)
    res = pr._step_pr(ctx, {"repo": "o/r", "head": "dev"})
    assert res["ok"] is True
    assert "PR #42" in res["summary"]
    assert "wiederverwendet" in res["summary"]
    # Read calls only (lookup head=owner:branch, reuse check), no create call
    assert {m for m, _ in calls} == {"GET"}
    assert "head=o%3Adev" in calls[0][1]
    assert "state=open" in calls[0][1]
    # Follow-up steps (pr_review, pr_merge) get the EXISTING PR
    assert ctx["pr_number"] == "42"
    assert ctx["pr_url"] == "https://gh/pr/42"
    assert "pr_title" not in ctx  # API response without a title → no empty value


_OLD_HEAD, _NEW_HEAD = "abc123def0000", "fff999eee0000"


def _pr(*, head=_OLD_HEAD, mergeable=None, state=None):
    raw = {} if state is None else {"mergeable_state": state}
    return PullRequest(
        number=42,
        title="",
        body="",
        state="open",
        labels=[],
        url="https://gh/pr/42",
        head_ref="dev",
        head_sha=head,
        base_ref="main",
        mergeable=mergeable,
        raw=raw,
    )


class _ReuseHost:
    """Fake host: open PR #42 whose list entry lacks mergeability (like GitHub's list payload); ``get_pr`` answers
    from ``reads`` (the last one repeats), ``compare`` reports ``behind_by``; ``update_error`` makes update-branch
    fail; ``queued`` puts the PR into the merge queue (``None``: host without merge queues)."""

    def __init__(self, reads, *, behind_by=3, update_error=None, queued: bool | None = False, parents=None):
        self.reads, self.behind_by, self.update_error, self.queued = list(reads), behind_by, update_error, queued
        self.updates: list[str | None] = []
        self.parents = parents

    def list_prs(self, ref, *, state="open", labels=None, head=None, page=1, per_page=100):
        return [_pr()]

    def add_pr_labels(self, ref, number, labels):
        pass

    def get_pr(self, ref, number):
        return self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]

    def compare(self, ref, base, head):
        return CompareResult(ahead_by=1, behind_by=self.behind_by)

    def merge_queue_status(self, ref, number):
        if self.queued is None:
            raise HostingNotSupported("gitlab: merge_queue_status")
        return MergeQueueStatus(entry=MergeQueueEntry(position=1, state="QUEUED") if self.queued else None)

    def update_branch(self, ref, number, *, expected_head_sha=None):
        self.updates.append(expected_head_sha)
        if self.update_error is not None:
            raise self.update_error

    def commit_parents(self, ref, sha):
        if self.parents is not None:
            return list(self.parents)
        return [str(self.updates[-1]), "base"] if self.updates else []


def _run_reuse(monkeypatch, tmp_path, host, ctx=None):
    monkeypatch.setattr(pr, "get_provider", lambda repo: host)
    monkeypatch.setattr(pr_merge, "_UPDATE_POLL_INTERVAL_S", 0)
    ctx = ctx if ctx is not None else _ctx(tmp_path)
    return pr._step_pr(ctx, {"repo": "o/r", "head": "dev"}), ctx


def test_pr_reused_pr_behind_base_updates_and_records_new_head(monkeypatch, tmp_path):
    """Issue case: the base moved while the run waited (mergeable, ``behind``; the list entry has no mergeability) →
    update-branch bound to the read head, wait for the new head, record it for later steps."""
    host = _ReuseHost(
        [
            _pr(mergeable=True, state="behind"),
            _pr(mergeable=None),  # GitHub has not moved the branch yet
            _pr(head=_NEW_HEAD, mergeable=True, state="clean"),
        ]
    )
    res, ctx = _run_reuse(monkeypatch, tmp_path, host)
    assert res["ok"] is True
    assert "PR #42" in res["summary"] and "update-branch" in res["summary"]
    assert _NEW_HEAD[:12] in res["summary"]
    assert host.updates == [_OLD_HEAD]  # bound to the head read
    assert ctx["pr_number"] == "42"
    assert ctx[pr_merge.VERIFIED_HEAD_CTX] == _NEW_HEAD  # pr_merge's queue binding sees the updated head
    assert pr_merge.update_branch_edges(ctx.get(pr_merge.UPDATE_BRANCH_EDGES_CTX)) == [(_OLD_HEAD, _NEW_HEAD)]


def test_pr_reused_pr_update_keeps_foreign_head_unrecorded(monkeypatch, tmp_path):
    """The run is bound to the trigger's head and someone else pushed since: the update's head is not recorded."""
    host = _ReuseHost([_pr(mergeable=True, state="behind"), _pr(head=_NEW_HEAD, mergeable=True)])
    ctx = _ctx(tmp_path) | {"pr_head_sha": "0ther0head"}
    res, ctx = _run_reuse(monkeypatch, tmp_path, host, ctx)
    assert res["ok"] is True and host.updates == [_OLD_HEAD]
    assert pr_merge.VERIFIED_HEAD_CTX not in ctx
    assert pr_merge.update_branch_edges(ctx.get(pr_merge.UPDATE_BRANCH_EDGES_CTX)) == []


def test_pr_reused_pr_update_foreign_push_during_wait_records_no_edge(monkeypatch, tmp_path):
    """A foreign head observed while waiting for update-branch is not the update merge: neither verified nor an edge."""
    foreign = "foreign999"
    host = _ReuseHost(
        [_pr(mergeable=True, state="behind"), _pr(head=foreign, mergeable=True)], parents=["other", "base"]
    )
    res, ctx = _run_reuse(monkeypatch, tmp_path, host)
    assert res["ok"] is True and host.updates == [_OLD_HEAD]
    assert foreign[:12] in res["summary"]
    assert pr_merge.VERIFIED_HEAD_CTX not in ctx
    assert pr_merge.update_branch_edges(ctx.get(pr_merge.UPDATE_BRANCH_EDGES_CTX)) == []


def _git_out(repo, *args) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo_with_pr_branch(tmp_path):
    """Worktree on ``dev`` (pushed); origin's ``dev`` then gains a merge-like commit (what update-branch makes).
    Returns (repo, old head, new head)."""
    repo = _make_repo(tmp_path)
    _git_out(repo, "checkout", "-q", "-b", "dev")
    _git_out(repo, "commit", "-q", "--allow-empty", "-m", "work")
    _git_out(repo, "push", "-q", "origin", "dev")
    old = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "commit", "-q", "--allow-empty", "-m", "merge base")
    _git_out(repo, "push", "-q", "origin", "dev")
    new = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "reset", "-q", "--hard", old)
    return repo, old, new


def test_pr_reused_pr_update_fast_forwards_worktree(monkeypatch, tmp_path):
    """Regression: after update-branch the worktree moves to the new head, so a later push (pr_review fix round,
    git push step) is a fast-forward of the remote branch."""
    repo, old, new = _repo_with_pr_branch(tmp_path)
    host = _ReuseHost([_pr(head=old, mergeable=True, state="behind"), _pr(head=new, mergeable=True)])
    res, ctx = _run_reuse(monkeypatch, tmp_path, host, {**_ctx(tmp_path), "workdir": str(repo)})
    assert res["ok"] is True and host.updates == [old]
    assert _git_out(repo, "rev-parse", "HEAD") == new
    assert ctx[pr_merge.VERIFIED_HEAD_CTX] == new


@pytest.mark.parametrize("local_change", ["commit", "dirty"])
def test_pr_reused_pr_worktree_off_head_skips_update(monkeypatch, tmp_path, local_change):
    """A worktree with unpushed commits or changes → no update-branch (its push would no longer fast-forward)."""
    repo, old, _ = _repo_with_pr_branch(tmp_path)
    if local_change == "commit":
        _git_out(repo, "commit", "-q", "--allow-empty", "-m", "unpushed")
    else:
        (repo / "f.txt").write_text("changed")
    host = _ReuseHost([_pr(head=old, mergeable=True, state="behind")])
    res, ctx = _run_reuse(monkeypatch, tmp_path, host, {**_ctx(tmp_path), "workdir": str(repo)})
    assert res["ok"] is True and host.updates == []
    assert pr_merge.VERIFIED_HEAD_CTX not in ctx


def test_pr_reused_pr_update_head_timeout_is_transient(monkeypatch, tmp_path):
    """update-branch accepted, but the host never reports a new head → transient failure (a retry reads it)."""
    host = _ReuseHost([_pr(mergeable=True, state="behind")])
    monkeypatch.setattr(pr_merge, "_UPDATE_WAIT_TIMEOUT_S", 0)
    res, ctx = _run_reuse(monkeypatch, tmp_path, host)
    assert res["ok"] is False
    assert res["failure_kind"] == "transient"
    assert pr_merge.VERIFIED_HEAD_CTX not in ctx


@pytest.mark.parametrize("behind_by", [0, None])
def test_pr_reused_pr_up_to_date_skips_update_branch(monkeypatch, tmp_path, behind_by):
    """Not behind (or unknown) → no update-branch, no note."""
    host = _ReuseHost([_pr(mergeable=True, state="clean")], behind_by=behind_by)
    res, _ = _run_reuse(monkeypatch, tmp_path, host)
    assert res["ok"] is True
    assert host.updates == []
    assert "update-branch" not in res["summary"]


@pytest.mark.parametrize(("mergeable", "state"), [(False, None), (None, "dirty")])
def test_pr_reused_pr_conflict_is_noted_without_update(monkeypatch, tmp_path, mergeable, state):
    """A conflict with the base (``mergeable: false`` or ``dirty``) → no update-branch (GitHub rejects it), a note."""
    host = _ReuseHost([_pr(mergeable=mergeable, state=state)])
    res, _ = _run_reuse(monkeypatch, tmp_path, host)
    assert res["ok"] is True
    assert host.updates == []
    assert "Konflikt" in res["summary"]  # German catalog (conftest: FABRIKANT_LANG=de)


def test_pr_reused_pr_in_merge_queue_is_not_updated(monkeypatch, tmp_path):
    """A queued PR is never updated: a new head would drop it from the queue (docs/steps.md)."""
    host = _ReuseHost([_pr(mergeable=True, state="behind")], queued=True)
    res, _ = _run_reuse(monkeypatch, tmp_path, host)
    assert res["ok"] is True
    assert host.updates == []
    assert "Merge-Queue" in res["summary"]


def test_pr_reused_pr_real_conflict_422_continues_with_note(monkeypatch, tmp_path):
    """update-branch answers 422 and the head is unchanged → a real conflict: step ok, conflict noted."""
    err = http_error(422, "u", "Merge conflict", body=b"{}")
    host = _ReuseHost([_pr(mergeable=True, state="behind")], update_error=err)
    res, ctx = _run_reuse(monkeypatch, tmp_path, host)
    assert res["ok"] is True
    assert "Konflikt" in res["summary"]
    assert pr_merge.VERIFIED_HEAD_CTX not in ctx


def test_pr_reused_pr_stale_head_422_is_no_conflict(monkeypatch, tmp_path):
    """422 because the head moved between the read and the PUT (stale expected_head_sha) → no conflict note."""
    err = http_error(422, "u", "expected head sha didn't match current head ref", body=b"{}")
    host = _ReuseHost([_pr(mergeable=True, state="behind"), _pr(head=_NEW_HEAD, mergeable=True)], update_error=err)
    res, ctx = _run_reuse(monkeypatch, tmp_path, host)
    assert res["ok"] is True
    assert "Konflikt" not in res["summary"] and "update-branch" not in res["summary"]
    assert pr_merge.VERIFIED_HEAD_CTX not in ctx


def test_pr_reused_pr_update_branch_transient_error_propagates(monkeypatch, tmp_path):
    """A 5xx from update-branch is no conflict → propagated (the engine classifies it as transient)."""
    host = _ReuseHost([_pr(mergeable=True, state="behind")], update_error=http_error(500, "u", "Server error"))
    with pytest.raises(urllib.error.HTTPError):
        _run_reuse(monkeypatch, tmp_path, host)


def test_pr_reused_pr_host_without_update_branch(monkeypatch, tmp_path):
    """GitLab (no merge queue status, no update-branch): skipped, the PR is reused without a note."""
    host = _ReuseHost(
        [_pr(mergeable=True, state="behind")],
        update_error=HostingNotSupported("gitlab: update_branch"),
        queued=None,
    )
    res, ctx = _run_reuse(monkeypatch, tmp_path, host)
    assert res["ok"] is True
    assert host.updates == [_OLD_HEAD]
    assert "PR #42" in res["summary"] and "update-branch" not in res["summary"]
    assert pr_merge.VERIFIED_HEAD_CTX not in ctx


@pytest.mark.parametrize("existing", [True, False])
def test_pr_exports_title_for_approval_context(monkeypatch, tmp_path, existing):
    """Issue #354: approval gates after the pr step show the PR title (ADR 0011)."""
    repo = _make_repo(tmp_path)

    def _fake(method, url, token, payload=None):
        if method == "GET":
            return _get_answer(url, [{"number": 42, "html_url": "u", "title": "Old title"}] if existing else [])
        return {"number": 43, "html_url": "u", "title": payload["title"]}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _fake)
    ctx = _ctx(repo)
    pr._step_pr(ctx, {"repo": "o/r", "head": "dev", "title": "New {run_id}"})
    assert ctx["pr_title"] == ("Old title" if existing else "New r1")


def test_pr_created_exports_head_sha(monkeypatch, tmp_path):
    """A newly created PR exports its head SHA for later gates and reviews."""
    repo = _make_repo(tmp_path)
    head = "abc123def456"

    def _fake(method, url, token, payload=None):
        if method == "GET":
            return []
        return {"number": 7, "html_url": "https://gh/pr/7", "head": {"sha": head}}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _fake)
    ctx = _ctx(repo)
    res = pr._step_pr(ctx, {"repo": "o/r", "head": "dev"})
    assert res["ok"] is True
    assert ctx["pr_head_sha"] == head


def test_pr_creates_when_lookup_empty(monkeypatch, tmp_path):
    """No open PR for the head branch → normal create path."""
    repo = _make_repo(tmp_path)
    calls: list[str] = []

    def _fake(method, url, token, payload=None):
        calls.append(method)
        if method == "GET":
            return []
        return {"number": 7, "html_url": "https://gh/pr/7"}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _fake)
    res = pr._step_pr(_ctx(repo), {"repo": "o/r", "head": "dev"})
    assert res["ok"] is True
    assert "PR #7" in res["summary"]
    assert calls == ["GET", "GET", "POST"]  # Lookup, Compare, Create


def _compare_fake(monkeypatch, compare: object) -> list[tuple[str, str]]:
    """Fake GitHub: no open PR, compare returns `compare`, create → PR #9."""
    calls: list[tuple[str, str]] = []

    def _fake(method, url, token, payload=None):
        calls.append((method, url))
        if "/compare/" in url:
            return compare
        if method == "GET":
            return []
        return {"number": 9, "html_url": "https://gh/pr/9"}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _fake)
    return calls


def test_pr_without_commits_ends_run_instead_of_create(monkeypatch, tmp_path):
    """Head without commits ahead of base (agent changed nothing) → no create (GitHub: 422), run ends."""
    calls = _compare_fake(monkeypatch, {"ahead_by": 0, "behind_by": 3})
    ctx = {**_ctx(_make_repo(tmp_path)), "issue_number": "181"}
    res = pr._step_pr(ctx, {"repo": "o/r", "base": "main", "head": "fabrikant/auto/{issue_number}"})
    assert res == {
        "ok": True,
        "done": True,
        "summary": "keine Commits auf fabrikant/auto/181 gegenüber main — kein PR",
    }
    # Branch names are fully percent-encoded in the compare path (`safe=""`).
    assert ("GET", "https://api.github.com/repos/o/r/compare/main...fabrikant%2Fauto%2F181") in calls
    assert all(m == "GET" for m, _ in calls)
    assert "pr_number" not in ctx


@pytest.mark.parametrize("compare", [{"ahead_by": 2}, {}, [], {"ahead_by": "0"}])
def test_pr_creates_when_commits_ahead_or_unknown(monkeypatch, tmp_path, compare):
    """Commits ahead of base or unclear compare response → normal create path."""
    calls = _compare_fake(monkeypatch, compare)
    res = pr._step_pr(_ctx(_make_repo(tmp_path)), {"repo": "o/r", "head": "dev"})
    assert "done" not in res
    assert "PR #9" in res["summary"]
    assert calls[-1] == ("POST", "https://api.github.com/repos/o/r/pulls")


def test_pr_compare_url_encodes_slashed_branch_names(monkeypatch, tmp_path):
    """`/` in a branch name must be percent-encoded in the compare path (otherwise 404)."""
    calls = _compare_fake(monkeypatch, {"ahead_by": 0})
    res = pr._step_pr(_ctx(_make_repo(tmp_path)), {"repo": "o/r", "base": "release/1.0", "head": "feature/foo"})
    assert res["done"] is True
    assert ("GET", "https://api.github.com/repos/o/r/compare/release%2F1.0...feature%2Ffoo") in calls


def test_pr_compare_http_error_falls_back_to_create(monkeypatch, tmp_path):
    """Compare error (e.g. 404: head branch not on the remote) → create path,
    which yields the clearer GitHub error message."""
    calls: list[tuple[str, str]] = []

    def _fake(method, url, token, payload=None):
        calls.append((method, url))
        if "/compare/" in url:
            raise http_error(404, url, "Not Found")
        if method == "GET":
            return []
        return {"number": 9, "html_url": "https://gh/pr/9"}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _fake)
    res = pr._step_pr(_ctx(_make_repo(tmp_path)), {"repo": "o/r", "head": "dev"})
    assert "done" not in res
    assert "PR #9" in res["summary"]
    assert calls[-1] == ("POST", "https://api.github.com/repos/o/r/pulls")


def _label_calls(monkeypatch, *, existing: dict | None = None) -> list[tuple[str, str, dict | None]]:
    """Fake GitHub for label tests: logs (method, url, payload) of all calls.

    GET (lookup) → [existing] or []; POST /pulls → PR #8; otherwise {}."""
    calls: list[tuple[str, str, dict | None]] = []

    def _fake(method, url, token, payload=None):
        calls.append((method, url, payload))
        if method == "GET":
            return _get_answer(url, [existing] if existing else [])
        if url.endswith("/pulls"):
            return {"number": 8, "html_url": "https://gh/pr/8"}
        return {}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _fake)
    return calls


def _labels_posted(calls) -> list[str] | None:
    """Payload labels of the issue-labels call (None if there was none)."""
    for method, url, payload in calls:
        if method == "POST" and url.endswith("/labels"):
            return payload["labels"]
    return None


def test_pr_labels_set_via_issues_api(monkeypatch, tmp_path):
    """labels: [fabrikant] → after the create via issues/{n}/labels (POST /pulls ignores labels)."""
    calls = _label_calls(monkeypatch)
    res = pr._step_pr(_ctx(_make_repo(tmp_path)), {"repo": "o/r", "head": "dev", "labels": ["fabrikant"]})
    assert res["ok"] is True
    create = next(p for m, u, p in calls if u.endswith("/pulls") and m == "POST")
    assert "labels" not in not_none(create)
    assert ("POST", "https://api.github.com/repos/o/r/issues/8/labels", {"labels": ["fabrikant"]}) in calls


def test_pr_labels_added_to_reused_pr(monkeypatch, tmp_path):
    """A reused PR gets the labels too (heals PRs without a label)."""
    calls = _label_calls(monkeypatch, existing={"number": 42, "html_url": "https://gh/pr/42"})
    pr._step_pr(_ctx(_make_repo(tmp_path)), {"repo": "o/r", "head": "dev", "labels": ["fabrikant"]})
    assert [m for m, _, _ in calls if m != "GET"] == ["POST"]
    assert calls[1][1].endswith("/issues/42/labels")


def test_pr_labels_coerced_to_strings(monkeypatch, tmp_path):
    calls = _label_calls(monkeypatch)
    pr._step_pr(_ctx(_make_repo(tmp_path)), {"repo": "o/r", "head": "dev", "labels": ["a", 42]})
    assert _labels_posted(calls) == ["a", "42"]


def test_pr_labels_filtered_deduped(monkeypatch, tmp_path):
    """Empty/whitespace labels filtered, duplicates removed, order kept."""
    calls = _label_calls(monkeypatch)
    labels = ["fabrikant", "fabrikant", "", "  ", "ui"]
    pr._step_pr(_ctx(_make_repo(tmp_path)), {"repo": "o/r", "head": "dev", "labels": labels})
    assert _labels_posted(calls) == ["fabrikant", "ui"]


@pytest.mark.parametrize(("raw", "expected"), [("bug,p1", ["bug", "p1"]), ("bug", ["bug"]), (42, ["42"])])
def test_pr_labels_accept_string_and_scalar(monkeypatch, tmp_path, raw, expected):
    """Issue #1071: a string label field is split at commas, not into characters; scalars count as one label."""
    calls = _label_calls(monkeypatch)
    pr._step_pr(_ctx(_make_repo(tmp_path)), {"repo": "o/r", "head": "dev", "labels": raw})
    assert _labels_posted(calls) == expected


@pytest.mark.parametrize(("raw", "expected"), [("bug,p1", ["bug", "p1"]), (42, ["42"])])
def test_pr_labels_string_and_scalar_on_reused_pr(monkeypatch, tmp_path, raw, expected):
    calls = _label_calls(monkeypatch, existing={"number": 42, "html_url": "https://gh/pr/42"})
    pr._step_pr(_ctx(_make_repo(tmp_path)), {"repo": "o/r", "head": "dev", "labels": raw})
    assert _labels_posted(calls) == expected


def test_normalize_labels_rejects_bare_string():
    """Issue #1071: normalize_labels refuses a string so it cannot silently split into characters."""
    with pytest.raises(TypeError, match="parse_labels"):
        pr.normalize_labels("bug")


def test_parse_labels_reads_all_field_forms():
    assert pr.parse_labels(None) == []
    assert pr.parse_labels("bug, p1") == ["bug", " p1"]
    assert pr.parse_labels(["a", 1]) == ["a", 1]
    assert pr.parse_labels(("a", 1)) == ["a", 1]
    assert pr.parse_labels(42) == [42]
    assert pr.parse_labels({"a": 1}) == [{"a": 1}]
    assert pr.parse_labels(b"ab") == [b"ab"]


def test_pr_labels_all_empty_skips_call(monkeypatch, tmp_path):
    """Only empty labels → no labels call."""
    calls = _label_calls(monkeypatch)
    pr._step_pr(_ctx(_make_repo(tmp_path)), {"repo": "o/r", "head": "dev", "labels": ["", "  "]})
    assert _labels_posted(calls) is None


def test_pr_labels_none_and_dict_coerced(monkeypatch, tmp_path):
    """None/dict entries are coerced via str() (documented behavior)."""
    calls = _label_calls(monkeypatch)
    pr._step_pr(_ctx(_make_repo(tmp_path)), {"repo": "o/r", "head": "dev", "labels": [None, {"a": 1}]})
    assert _labels_posted(calls) == ["None", "{'a': 1}"]


# ---------------------------------------------------------------- validate_branch_name
@pytest.mark.parametrize("name", ["main", "fabrikant/auto/80", "feat/a_b-c.d", "a" * validation.MAX_BRANCH_NAME_LEN])
def test_validate_branch_name_accepts_valid(name):
    assert validation.validate_branch_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "a b",
        "a\nb",
        "a;rm -rf",
        "a$(x)",
        "a`x`",
        "a|b",
        "-delete",
        "../etc",
        "a/../b",
        "a//b",
        "/abs",
        "a/",
        "a/.hidden",
        "x.lock",
        "a.",
        "a" * (validation.MAX_BRANCH_NAME_LEN + 1),
        None,
    ],
)
def test_validate_branch_name_rejects_invalid(name):
    with pytest.raises(ValueError):
        validation.validate_branch_name(name)


def test_step_git_rejects_invalid_branch_before_git(tmp_path):
    repo = _make_repo(tmp_path)
    with pytest.raises(ValueError):
        git._step_git(_ctx(repo), {"branch": "bad branch"})


def test_step_git_push_protected_branch_blocked(tmp_path):
    repo = _make_repo(tmp_path)
    res = git._step_git(_ctx(repo), {"push": True})
    assert res["ok"] is False
    assert "BLOCKED" in res["summary"]


def test_step_git_commit_noop_independent_of_locale(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("LANGUAGE", "de")
    res = git._step_git(_ctx(repo), {"commit": {"message": "msg"}})
    assert res["ok"] is True
    assert "no-op" in res["summary"]


def test_step_pr_rejects_invalid_head(tmp_path, monkeypatch):
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "t")
    with pytest.raises(ValueError):
        pr._step_pr(_ctx(tmp_path), {"repo": "o/r", "head": "bad branch"})


# ---------------------------------------------------------------- _step_git: base (issue #144)
def _sh(repo, *args) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo_with_release(tmp_path):
    """``origin/release/1.0`` at c1; main (and the checkout) one commit ahead of it."""
    repo = _make_repo(tmp_path)
    _sh(repo, "push", "-q", "origin", "HEAD:refs/heads/release/1.0")
    (repo / "unreleased.txt").write_text("u")
    _sh(repo, "add", ".")
    _sh(repo, "commit", "-q", "-m", "unreleased")
    _sh(repo, "push", "-q", "origin", "main")
    return repo


def test_new_branch_starts_at_base_not_head(tmp_path):
    repo = _repo_with_release(tmp_path)
    # the local tracking ref is stale or missing: the step fetches the base itself
    _sh(repo, "update-ref", "-d", "refs/remotes/origin/release/1.0")

    res = git._step_git({**_ctx(repo), "line": "1.0"}, {"branch": "fix/7", "base": "release/{line}"})

    assert res["summary"] == "branch fix/7"
    assert _sh(repo, "log", "--format=%s") == "c1"
    # no upstream: a bare `git push` must never target the base branch
    assert _sh(repo, "for-each-ref", "--format=%(upstream)", "refs/heads/fix/7") == ""


def test_stale_local_branch_without_remote_starts_at_base(tmp_path):
    """Issue #808: a local branch with no remote counterpart is stale (merged and deleted) — cut from base."""
    repo = _repo_with_release(tmp_path)
    _sh(repo, "branch", "fix/7")  # e.g. left in the server cache by an earlier run of the same issue
    stale = _sh(repo, "rev-parse", "fix/7")

    res = git._step_git(_ctx(repo), {"branch": "fix/7", "base": "release/1.0"})

    assert res["ok"] is True
    assert _sh(repo, "log", "-1", "--format=%s") == "c1"
    assert _sh(repo, "rev-parse", "fix/7") != stale
    assert _sh(repo, "for-each-ref", "--format=%(upstream)", "refs/heads/fix/7") == ""


def test_stale_local_branch_checked_out_here_is_reset_from_base(tmp_path):
    """The stale branch held by this (and no other) worktree may be reset."""
    repo = _repo_with_release(tmp_path)
    _sh(repo, "checkout", "-q", "-b", "fix/7")

    git._step_git(_ctx(repo), {"branch": "fix/7", "base": "release/1.0"})

    assert _sh(repo, "log", "-1", "--format=%s") == "c1"


def test_existing_remote_branch_wins_over_a_stale_local_branch(tmp_path):
    """Reply rounds and retries: a remote branch that exists is continued even when a local ref exists."""
    repo = _previous_attempt(tmp_path)
    _sh(repo, "branch", "fabrikant/auto/7", "main")

    git._step_git(_ctx(repo), {"branch": "fabrikant/auto/7", "base": "main"})

    assert _sh(repo, "log", "-1", "--format=%s") == "previous attempt"


def test_stale_local_branch_held_by_another_worktree_fails_clearly(tmp_path):
    """A paused run's worktree keeps its branch: never reset it under that run, never reuse the stale tip."""
    repo = _make_repo(tmp_path)
    paused = tmp_path / "paused"
    _sh(repo, "worktree", "add", "-q", "-b", "fabrikant/auto/7", str(paused), "main")
    (paused / "stale.txt").write_text("stale\n")
    _sh(paused, "add", ".")
    _sh(paused, "commit", "-q", "-m", "stale attempt")
    stale = _sh(paused, "rev-parse", "HEAD")
    run_wt = tmp_path / "run"
    _sh(repo, "worktree", "add", "-q", "--detach", str(run_wt), "main")

    res = git._step_git(_ctx(run_wt), {"branch": "fabrikant/auto/7", "base": "main"})

    assert res["ok"] is False
    assert res["failure_kind"] == "environment"
    assert "fabrikant/auto/7" in res["summary"]
    assert str(paused.resolve()) in res["summary"]
    assert _sh(repo, "rev-parse", "refs/heads/fabrikant/auto/7") == stale
    assert _sh(paused, "rev-parse", "HEAD") == stale
    assert _sh(run_wt, "rev-parse", "HEAD") == _sh(repo, "rev-parse", "main")


def test_missing_base_branch_fails(tmp_path):
    repo = _make_repo(tmp_path)

    with pytest.raises(RuntimeError, match="git fetch"):
        git._step_git(_ctx(repo), {"branch": "fix/7", "base": "release/9.9"})
    assert _sh(repo, "branch", "--list", "fix/7") == ""


def test_invalid_base_name_is_rejected(tmp_path):
    repo = _make_repo(tmp_path)

    with pytest.raises(ValueError):
        git._step_git(_ctx(repo), {"branch": "fix/7", "base": "{unset}"})


# ---------------------------------------------------------------- _step_git: re-trigger (issue #323)
def _previous_attempt(tmp_path):
    """``origin/fabrikant/auto/7`` holds a pushed attempt; the checkout is on main and has no tracking ref,
    like the fresh worktree of a re-triggered run that only fetched the base."""
    repo = _make_repo(tmp_path)
    _sh(repo, "checkout", "-q", "-b", "fabrikant/auto/7")
    (repo / "attempt.txt").write_text("first attempt\n")
    _sh(repo, "add", ".")
    _sh(repo, "commit", "-q", "-m", "previous attempt")
    _sh(repo, "push", "-q", "origin", "fabrikant/auto/7")
    _sh(repo, "checkout", "-q", "main")
    _sh(repo, "branch", "-q", "-D", "fabrikant/auto/7")
    _sh(repo, "update-ref", "-d", "refs/remotes/origin/fabrikant/auto/7")
    return repo


def test_retrigger_continues_the_pushed_work_branch(tmp_path):
    repo = _previous_attempt(tmp_path)

    git._step_git(_ctx(repo), {"branch": "fabrikant/auto/7", "base": "main"})

    assert _sh(repo, "log", "-1", "--format=%s") == "previous attempt"


def test_retrigger_pushes_a_fast_forward(tmp_path):
    """The re-triggered run's commit lands on top of the previous attempt; no force-push is needed."""
    repo = _previous_attempt(tmp_path)
    origin = _sh(repo, "remote", "get-url", "origin")
    git._step_git(_ctx(repo), {"branch": "fabrikant/auto/7", "base": "main"})
    (repo / "fix.txt").write_text("fix\n")

    res = git._step_git(_ctx(repo), {"commit": {"message": "second attempt"}, "push": True})

    assert res["ok"] is True
    assert _sh(origin, "log", "--format=%s", "fabrikant/auto/7").splitlines()[:2] == [
        "second attempt",
        "previous attempt",
    ]


def test_stale_tracking_ref_of_a_deleted_branch_is_not_continued(tmp_path):
    """The remote branch was deleted (e.g. on merge): a new attempt starts at the base again."""
    repo = _previous_attempt(tmp_path)
    _sh(repo, "fetch", "-q", "origin", "+refs/heads/fabrikant/auto/7:refs/remotes/origin/fabrikant/auto/7")
    _sh(repo, "push", "-q", "origin", "--delete", "fabrikant/auto/7")

    git._step_git(_ctx(repo), {"branch": "fabrikant/auto/7", "base": "main"})

    assert _sh(repo, "log", "-1", "--format=%s") == "c1"
    assert _sh(repo, "for-each-ref", "refs/remotes/origin/fabrikant/auto/7") == ""


def test_unreachable_origin_fails_instead_of_starting_at_the_base(tmp_path, monkeypatch):
    """A remote failure must not pass for "no previous attempt" (that would discard it on the next push)."""
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.setenv("FABRIKANT_ENV_FILE", "/nonexistent/.env")
    _sh(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))

    with pytest.raises(RuntimeError, match="git ls-remote"):
        git._step_git(_ctx(repo), {"branch": "fabrikant/auto/7", "base": "main"})


def test_without_origin_the_local_tracking_ref_is_used(tmp_path):
    """A local project without an `origin` remote keeps working from the local tracking ref."""
    repo = _make_repo(tmp_path)
    _sh(repo, "remote", "remove", "origin")
    (repo / "later.txt").write_text("later")
    _sh(repo, "add", ".")
    _sh(repo, "commit", "-q", "-m", "later")
    _sh(repo, "update-ref", "refs/remotes/origin/work", "HEAD~1")

    res = git._step_git(_ctx(repo), {"branch": "work"})

    assert res["summary"] == "branch work"
    assert _sh(repo, "log", "-1", "--format=%s") == "c1"


def test_track_false_does_not_ask_the_remote(tmp_path, monkeypatch):
    repo = _previous_attempt(tmp_path)
    monkeypatch.setattr(git, "sync_tracking_ref", lambda *_args: pytest.fail("remote queried"))

    git._step_git(_ctx(repo), {"branch": "fabrikant/auto/7", "track": False, "base": "main"})

    assert _sh(repo, "log", "-1", "--format=%s") == "c1"
