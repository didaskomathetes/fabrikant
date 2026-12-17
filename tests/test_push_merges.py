"""The push policy judges the run's own change, not what it merged in from published commits (ADR proposal 0078,
decision 4), and squashing keeps such merges, the messages and the branch (review findings M1, L4, L5).

A ``pr-conflict`` loop merges the base branch into its PR branch. A human's workflow change on ``main`` then reached
the run's net patch and history: false ``block`` refusals, false ``git_push`` requests, and a squash that flattened
the merge onto ``origin/<branch>``, so the PR showed ``main``'s changes as its own. Real git repositories, no host.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fabrikant import pushpolicy
from fabrikant.decisions import git_push
from fabrikant.pushpolicy import PushContext, PushPolicy, PushSubject, Verdict

WORKFLOW = ".github/workflows/ci.yml"


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, message: str, **files: str | None) -> str:
    for path, text in files.items():
        target = repo / path.replace("__", "/")
        if text is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _merge(repo: Path, ref: str) -> None:
    _git(repo, "merge", "-q", "--no-edit", ref)


@pytest.fixture
def repo(tmp_path):
    """``main`` and ``feature`` (one commit beyond) on a bare origin; then a human changes the workflow on ``main``.
    The checkout is on ``feature``, which has not merged ``main`` yet."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    for key, value in (("user.email", "builder@example.com"), ("user.name", "builder"), ("commit.gpgsign", "false")):
        _git(work, "config", key, value)
    _git(work, "remote", "add", "origin", str(origin))
    _commit(work, "init", src__a="a\n", **{".github__workflows__ci.yml": "on: push\n"})
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", "-b", "feature")
    _commit(work, "f", src__f="f\n")
    _git(work, "push", "-q", "origin", "feature")
    _git(work, "checkout", "-q", "main")
    _commit(work, "human workflow change", **{".github__workflows__ci.yml": "on: [push, pull_request]\n"})
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", "feature")
    _git(work, "fetch", "-q", "origin")
    return work


def _plan(repo: Path, branch: str = "feature", tracked: bool = True) -> pushpolicy.PushPlan:
    return pushpolicy.plan_push(repo, branch, tracked=tracked)


def _context(action: str, *paths: str) -> PushContext:
    policy = PushPolicy.from_spec(
        {"protected_paths": [{"paths": list(paths or [".github/workflows/"]), "action": action}]}
    )
    return PushContext(policy, {}, None)


def _verdict(plan: pushpolicy.PushPlan, action: str, *paths: str) -> Verdict:
    return pushpolicy.evaluate(
        _context(action, *paths), PushSubject(plan.branch, frozenset(plan.net), frozenset(plan.history))
    )


# ── M1: the own change ───────────────────────────────────────────────────────


def test_a_merged_in_workflow_change_is_not_the_runs_change(repo):
    _merge(repo, "origin/main")
    _commit(repo, "g", src__g="g\n")

    plan = _plan(repo)

    assert plan.base == _git(repo, "rev-parse", "origin/feature")
    assert plan.merged == (_git(repo, "rev-parse", "origin/main"),)
    assert plan.net == ("src/g",) and plan.history == ("src/g",)
    assert _verdict(plan, "block") is Verdict.PUSH  # no false refusal
    assert _verdict(plan, "decide") is Verdict.PUSH  # no false request


def test_an_own_workflow_change_after_the_merge_needs_a_decision_with_only_its_own_patch(repo):
    _merge(repo, "origin/main")
    _commit(repo, "own workflow change", **{".github__workflows__ci.yml": "on: [push, pull_request]\njobs: {}\n"})

    plan = _plan(repo)

    assert plan.net == (WORKFLOW,)
    with pytest.raises(pushpolicy.PushNeedsDecision) as caught:
        pushpolicy.authorize(repo, "feature", context=_context("decide"))
    subject, _context_ = git_push.subject_from_plan(caught.value)
    assert subject["merged"] == [_git(repo, "rev-parse", "origin/main")]
    assert subject["base_sha"] == _git(repo, "rev-parse", "origin/feature")
    assert "+jobs: {}" in subject["patch"]
    assert "pull_request" not in "".join(
        ln for ln in subject["patch"].splitlines() if ln[:1] in "+-" and ln[:3] not in ("+++", "---")
    )
    assert "src/f" not in subject["patch"]  # already on the remote branch


def test_reverting_a_merged_in_change_in_the_merge_is_the_runs_change(repo):
    """A resolution that drops main's workflow change (an "ours" merge) changes what the remote has: own change."""
    _git(repo, "merge", "-q", "--no-edit", "-s", "ours", "origin/main")

    plan = _plan(repo)

    assert plan.net == (WORKFLOW,) and WORKFLOW in plan.history
    assert _verdict(plan, "decide") is Verdict.DECIDE


def test_a_conflict_resolution_on_a_protected_path_is_the_runs_change(repo):
    _commit(repo, "own workflow edit", **{".github__workflows__ci.yml": "on: workflow_dispatch\n"})
    _git(repo, "push", "-q", "origin", "feature")
    subprocess.run(["git", "-C", str(repo), "merge", "-q", "--no-edit", "origin/main"], capture_output=True)
    (repo / WORKFLOW).write_text("on: [push, workflow_dispatch]\n")
    _git(repo, "commit", "-q", "-am", "resolve")

    plan = _plan(repo)

    assert WORKFLOW in plan.net and WORKFLOW in plan.history
    with pytest.raises(pushpolicy.PushBlocked):
        _verdict(plan, "block")


def test_a_new_branch_judges_against_the_merged_in_main_too(repo):
    _git(repo, "checkout", "-q", "-b", "fresh", "origin/feature~1")  # branched from the old main
    _commit(repo, "x", src__x="x\n")
    _merge(repo, "origin/main")

    plan = _plan(repo, "fresh", tracked=False)

    assert plan.base == _git(repo, "rev-parse", "origin/feature~1")  # where the first-parent chain starts
    assert plan.merged == (_git(repo, "rev-parse", "origin/main"),)
    assert plan.net == ("src/x",)


def test_without_merges_the_plan_is_unchanged(repo):
    _commit(repo, "g", src__g="g\n")

    plan = _plan(repo)

    assert plan.merged == () and plan.parents == (plan.base,)
    assert plan.own_base == _git(repo, "rev-parse", "origin/feature^{tree}")
    assert plan.net == ("src/g",)


# ── squash keeps the merge ───────────────────────────────────────────────────


def test_squash_keeps_a_merge_with_published_parents(repo):
    """History-only protected path, then a merge of main: one commit, still a merge of main, so the PR (against
    main) shows only the run's own change."""
    _commit(repo, "touch workflow", **{".github__workflows__ci.yml": "tmp\n"})
    _commit(repo, "revert workflow", **{".github__workflows__ci.yml": "on: push\n"})
    _merge(repo, "origin/main")
    _commit(repo, "g", src__g="g\n")
    head_tree = _git(repo, "rev-parse", "feature^{tree}")

    plan = pushpolicy.authorize(repo, "feature", context=_context("decide"))

    head = _git(repo, "rev-parse", "feature")
    assert plan is not None and plan.commits == (head,)
    assert _git(repo, "rev-list", "--parents", "-n", "1", head).split()[1:] == [
        _git(repo, "rev-parse", "origin/feature"),
        _git(repo, "rev-parse", "origin/main"),
    ]
    assert _git(repo, "rev-parse", "feature^{tree}") == head_tree
    pr_diff = _git(repo, "diff", "--name-only", "origin/main...feature").split()
    assert sorted(pr_diff) == ["src/f", "src/g"]  # main's workflow change is not the PR's


# ── L5: the branch moves by compare-and-set ──────────────────────────────────


@pytest.mark.parametrize("checked_out", [True, False])
def test_squash_never_loses_a_commit_made_after_the_plan(repo, checked_out):
    _commit(repo, "touch workflow", **{".github__workflows__ci.yml": "tmp\n"})
    _commit(repo, "revert workflow", **{".github__workflows__ci.yml": "on: push\n"})
    plan = _plan(repo)
    late = _commit(repo, "late", src__late="late\n")  # a concurrent commit: the branch moved since the plan
    if not checked_out:
        _git(repo, "checkout", "-q", "--detach")

    with pytest.raises(pushpolicy.PushRefused, match="moved"):
        pushpolicy.squash(plan)

    assert _git(repo, "rev-parse", "refs/heads/feature") == late
    if checked_out:
        assert _git(repo, "status", "--porcelain") == ""  # index and worktree untouched


def test_squash_on_a_checked_out_branch_keeps_the_worktree(repo):
    _commit(repo, "touch workflow", **{".github__workflows__ci.yml": "tmp\n"})
    _commit(repo, "revert workflow", **{".github__workflows__ci.yml": "on: push\n"})
    (repo / "untracked.txt").write_text("local\n")
    plan = _plan(repo)

    new = pushpolicy.squash(plan)

    assert _git(repo, "rev-parse", "HEAD") == new and _git(repo, "symbolic-ref", "HEAD") == "refs/heads/feature"
    assert _git(repo, "status", "--porcelain") == "?? untracked.txt"


def test_squash_of_a_detached_head_moves_only_the_head(repo):
    """Issue #611: a detached checkout pushes to `feature` — the squash moves this HEAD (compare-and-set),
    never the local `feature` ref another worktree holds."""
    _commit(repo, "touch workflow", **{".github__workflows__ci.yml": "tmp\n"})
    _commit(repo, "revert workflow", **{".github__workflows__ci.yml": "on: push\n"})
    _git(repo, "checkout", "-q", "--detach")
    feature_before = _git(repo, "rev-parse", "refs/heads/feature")
    tree_before = _git(repo, "rev-parse", "HEAD^{tree}")

    plan = pushpolicy.authorize(repo, "feature", context=_context("block"), head_ref="HEAD")

    assert plan.head_ref == "HEAD" and plan.branch == "feature"
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"  # still detached
    assert _git(repo, "rev-parse", "HEAD^{tree}") == tree_before  # same tree, one squashed commit
    assert _git(repo, "rev-list", "--count", "origin/feature..HEAD") == "1"
    assert _git(repo, "rev-parse", "refs/heads/feature") == feature_before  # the held branch did not move
    assert _git(repo, "status", "--porcelain") == ""


def _detached_run(repo: Path) -> tuple[Path, str]:
    """A second worktree detached at `feature` with one own workflow commit on top (issue #611)."""
    run_wt = repo.parent / "run"
    _git(repo, "worktree", "add", "-q", "--detach", str(run_wt), "feature")
    planned = _commit(run_wt, "own workflow change", **{".github__workflows__ci.yml": "on: [push]\n"})
    return run_wt, planned


def _commit_tree(repo: Path, tree: str, parent: str, message: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "commit-tree", tree, "-p", parent],
        input=message,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_a_detached_decide_plan_carries_source_ref_and_worktree(repo):
    """Review (low, issue #611): the request context names the detached source, so the effect can align
    that worktree's HEAD instead of the branch another worktree holds."""
    run_wt, planned = _detached_run(repo)

    with pytest.raises(pushpolicy.PushNeedsDecision) as caught:
        pushpolicy.authorize(run_wt, "feature", context=_context("decide"), head_ref="HEAD")

    _subject, context = git_push.subject_from_plan(caught.value)

    assert context["head_ref"] == "HEAD"
    assert context["head_workdir"] == str(run_wt)
    assert context["head_sha"] == planned


def test_git_push_aligns_only_a_detached_head_still_at_the_planned_head(repo):
    """Review (low, issue #611): after the signed decision push, this worktree's detached HEAD (still at the
    planned head) moves to the signed commit; the held local branch and its worktree stay untouched, and a
    HEAD that moved on since is left alone."""
    run_wt, planned = _detached_run(repo)
    feature_before = _git(repo, "rev-parse", "refs/heads/feature")
    tree = _git(run_wt, "rev-parse", "HEAD^{tree}")
    signed = _commit_tree(repo, tree, _git(repo, "rev-parse", "origin/feature"), "signed\n")
    proj = git_push.Project(name="p", spec={}, top=repo, remote="", policy=PushPolicy())

    git_push.GitPush._align_local(
        proj, "feature", signed, tree, head_ref="HEAD", head_sha=planned, head_workdir=str(run_wt)
    )

    assert _git(run_wt, "rev-parse", "HEAD") == signed  # aligned to the signed commit
    assert _git(run_wt, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"  # still detached
    assert _git(run_wt, "status", "--porcelain") == ""
    assert _git(repo, "rev-parse", "refs/heads/feature") == feature_before  # the held branch did not move
    assert _git(repo, "rev-parse", "HEAD") == feature_before  # its holder worktree neither

    moved = _commit(run_wt, "later", src__later="x\n")  # HEAD moved on since the plan
    git_push.GitPush._align_local(
        proj, "feature", signed, tree, head_ref="HEAD", head_sha=planned, head_workdir=str(run_wt)
    )
    assert _git(run_wt, "rev-parse", "HEAD") == moved  # stale alignment is a no-op


# ── L4: the squashed message ─────────────────────────────────────────────────


def test_squash_keeps_bodies_and_deduplicates_trailers(repo):
    (repo / WORKFLOW).write_text("tmp\n")
    _git(
        repo,
        "commit",
        "-q",
        "-am",
        "touch workflow\n\nWhy: try a job.\n\nCo-Authored-By: Bot <bot@example.com>\nRefs: #1",
    )
    (repo / WORKFLOW).write_text("on: push\n")
    _git(
        repo,
        "commit",
        "-q",
        "-am",
        "revert workflow\n\nIt broke CI.\n\nCo-authored-by: Bot <bot@example.com>\nRefs: #2",
    )
    plan = _plan(repo)

    new = pushpolicy.squash(plan)

    message = _git(repo, "log", "-1", "--format=%B", new)
    assert message.split("\n\n") == [
        "touch workflow",
        "Why: try a job.",
        "revert workflow",
        "It broke CI.",
        "Co-Authored-By: Bot <bot@example.com>\nRefs: #1\nRefs: #2",
    ]
    trailers = _git(repo, "log", "-1", "--format=%(trailers:only,unfold)", new).splitlines()
    assert trailers == ["Co-Authored-By: Bot <bot@example.com>", "Refs: #1", "Refs: #2"]


def test_squash_refuses_a_message_with_a_secret(repo):
    token = "ghp_" + "a1B2" * 9
    _commit(repo, f"touch workflow\n\ntoken {token}", **{".github__workflows__ci.yml": "tmp\n"})
    _commit(repo, "revert workflow", **{".github__workflows__ci.yml": "on: push\n"})
    head = _git(repo, "rev-parse", "feature")

    with pytest.raises(pushpolicy.PushRefused, match="credential"):
        pushpolicy.authorize(repo, "feature", context=_context("decide"))

    assert _git(repo, "rev-parse", "feature") == head
