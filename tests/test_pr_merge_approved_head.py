"""pr_merge binds the merge to the head a run gate approved (#620)."""

from __future__ import annotations

import pytest
from helpers import http_error

from fabrikant import gitops
from fabrikant.hosting import CompareResult, MergeQueue, MergeQueueStatus, PullRequest, RequiredChecks
from fabrikant.steps import pr_merge

A = "a" * 40
B = "b" * 40
C = "c" * 40


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


def _pr(head: str = A, *, merged: bool = False, mergeable: bool = True) -> dict:
    return {
        "number": 7,
        "title": "t",
        "state": "closed" if merged else "open",
        "merged": merged,
        "mergeable": mergeable,
        "head": {"sha": head, "ref": "f"},
        "base": {"ref": "main"},
    }


def _github(monkeypatch, *, head: str = A, update_to: str = "", merge_exc: Exception | None = None):
    """Fake GitHub for ``pr_merge``; returns the list of calls ``(method, url, payload)``."""
    calls: list[tuple[str, str, dict | None]] = []
    state = {"head": head, "compare_behind": 1, "parents": []}

    def _api(method, url, token, payload=None, accept=None):
        calls.append((method, url, payload))
        if url.endswith("/graphql"):
            return {"data": {"repository": {"pullRequest": {}}}}
        if method == "GET" and "/compare/" in url:
            return {"ahead_by": 0, "behind_by": state["compare_behind"]}
        if method == "GET" and "/commits/" in url:
            return {"parents": [{"sha": sha} for sha in state["parents"]]}
        if method == "GET":
            return _pr(state["head"])
        if method == "PUT" and url.endswith("/update-branch"):
            state["parents"] = [payload["expected_head_sha"], "base"]
            state["head"] = update_to or state["head"]
            state["compare_behind"] = 0
            return {"done": True}
        if method == "PUT" and url.endswith("/merge"):
            if merge_exc is not None:
                raise merge_exc
            return {"merged": True, "html_url": "https://gh/commit/x"}
        return {}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": f"tok-{role}")
    monkeypatch.setattr(gitops, "_gh_api", _api)
    return calls


def _run(ctx: dict | None = None, step: dict | None = None) -> dict:
    return pr_merge._step_pr_merge(
        {"pr_number": "7", "pr_approved_head_sha": A, "pr_approved_head_number": "7", **(ctx or {})},
        {"repo": "o/r", **(step or {})},
    )


def test_direct_merge_passes_the_approved_head_to_the_merge_api(monkeypatch):
    calls = _github(monkeypatch, head=A)
    res = _run()
    assert res["ok"] is True
    merge = [c for c in calls if c[1].endswith("/merge")]
    assert len(merge) == 1 and merge[0][2] == {"merge_method": "squash", "sha": A, "commit_title": "t"}


def test_approved_head_bound_to_another_pr_is_ignored(monkeypatch):
    calls = _github(monkeypatch, head=A)
    res = _run(ctx={"pr_approved_head_number": "8"}, step={"pr": "7"})
    assert res["ok"] is True
    merge = [c for c in calls if c[1].endswith("/merge")]
    assert merge[0][2] == {"merge_method": "squash", "commit_title": "t"}


def test_the_bound_pr_is_explicit_not_inferred_from_the_pr_number_variable():
    ctx = {"pr_number": "8", "pr_approved_head_sha": A, "pr_approved_head_number": "7"}
    assert pr_merge.approved_head(ctx, 7) == A
    assert pr_merge.approved_head(ctx, 8) == ""


def test_a_changed_pr_number_variable_does_not_move_the_binding(monkeypatch):
    calls = _github(monkeypatch, head=A)
    res = _run(ctx={"pr_number": "8"}, step={"pr": "7"})
    assert res["ok"] is True
    merge = [c for c in calls if c[1].endswith("/merge")]
    assert merge[0][2] == {"merge_method": "squash", "sha": A, "commit_title": "t"}


def test_a_moved_head_before_the_merge_is_approval_stale(monkeypatch):
    calls = _github(monkeypatch, head=B)
    res = _run()
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "approval stale (head moved" in res["summary"]
    assert A[:12] in res["summary"] and B[:12] in res["summary"]
    assert not any(c[1].endswith("/merge") for c in calls)


def test_update_branch_is_bound_to_the_approved_head_and_merges_its_commit(monkeypatch):
    calls = _github(monkeypatch, head=A, update_to=C)
    res = _run(step={"update_branch": True})
    assert res["ok"] is True
    update = [c for c in calls if c[1].endswith("/update-branch")]
    assert update[0][2] == {"expected_head_sha": A}
    merge = [c for c in calls if c[1].endswith("/merge")]
    assert merge[0][2] == {"merge_method": "squash", "sha": C, "commit_title": "t"}


def test_update_branch_rejects_a_moved_head_as_approval_stale(monkeypatch):
    calls = _github(monkeypatch, head=B)
    res = _run(step={"update_branch": True})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "approval stale (head moved" in res["summary"]
    assert not any(c[1].endswith("/update-branch") for c in calls)
    assert not any(c[1].endswith("/merge") for c in calls)


def test_update_branch_conflict_response_with_a_moved_head_is_approval_stale():
    class _MovedOnUpdate:
        def get_pr(self, repo, number):
            return _as_pr(self.head)

        head = A

        def compare(self, repo, base, head):
            return CompareResult(ahead_by=0, behind_by=1)

        def update_branch(self, repo, number, *, expected_head_sha=None):
            self.head = B
            raise http_error(422, "https://gh/update", "Unprocessable", body=b"{}")

    provider = _MovedOnUpdate()
    with pytest.raises(pr_merge._UpdateBranchError) as exc:
        pr_merge._BranchUpdate(provider, "o/r", 7, 10, bound_head=A).run()  # type: ignore[arg-type]
    assert "approval stale (head moved" in exc.value.failure["summary"]


def test_merge_refusal_for_a_moved_head_is_approval_stale():
    err = http_error(409, "https://api.github.com/repos/o/r/pulls/7/merge", "Conflict", body=b"{}")

    class _Stub:
        def __init__(self):
            self.heads = iter([A, B])

        def get_pr(self, repo, number):
            return _as_pr(next(self.heads, B))

        def required_checks(self, repo, number):
            return RequiredChecks(head_sha=A)

        def merge_pr(self, repo, number, *, method="squash", sha=None):
            raise err

    provider = _Stub()
    res = pr_merge._merge_directly(
        provider,  # type: ignore[arg-type]
        "o/r",
        7,
        {"update_branch_checks_timeout": 0},
        "squash",
        pr_merge.QUEUE_NEVER,
        pr_merge._QueueMerge(provider, "o/r", 7, {}, lambda _line: None),  # type: ignore[arg-type]
        {"pr_number": "7", "pr_approved_head_sha": A, "pr_approved_head_number": "7"},
    )
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "approval stale (head moved" in res["summary"]


def _as_pr(head: str, *, mergeable: bool = True) -> PullRequest:
    return PullRequest(7, "t", "", "open", [], "https://gh/7", "f", head, "main", mergeable=mergeable)


class _QueueStub:
    def __init__(self, entry=None):
        self.entry = entry

    def merge_queue_status(self, repo, number):
        return MergeQueueStatus(merged=False, entry=self.entry, removed_reason="")

    def enqueue_pr(self, repo, number, *, expected_head_sha):
        raise AssertionError("a stale approval must never be enqueued")


def test_queue_enqueue_uses_the_approved_head_and_reports_a_moved_head_as_stale():
    qm = pr_merge._QueueMerge(_QueueStub(), "o/r", 7, {}, lambda _l: None, expected_head=B, approved_head=B)  # type: ignore[arg-type]
    res = qm.enqueue(_as_pr(A), MergeQueue())
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "approval stale (head moved" in res["summary"]
    assert B[:12] in res["summary"] and A[:12] in res["summary"]


def test_existing_queue_entry_with_another_head_is_approval_stale():
    from fabrikant.hosting import MergeQueueEntry

    qm = pr_merge._QueueMerge(
        _QueueStub(MergeQueueEntry("QUEUED", 1, B)),  # type: ignore[arg-type]
        "o/r",
        7,
        {},
        lambda _l: None,
        expected_head=A,
        approved_head=A,
    )
    res = qm.enqueue(_as_pr(A), MergeQueue())
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "approval stale (head moved" in res["summary"]
    assert A[:12] in res["summary"] and B[:12] in res["summary"]


def test_existing_queue_entry_with_another_head_is_head_moved_without_an_approval():
    from fabrikant.hosting import MergeQueueEntry

    qm = pr_merge._QueueMerge(
        _QueueStub(MergeQueueEntry("QUEUED", 1, B)),  # type: ignore[arg-type]
        "o/r",
        7,
        {},
        lambda _l: None,
        expected_head=A,
        approved_head="",
    )
    res = qm.enqueue(_as_pr(A), MergeQueue())
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "the head moved from" in res["summary"] and "not queued" in res["summary"]


def test_existing_queue_entry_with_the_approved_head_stays_queued():
    from fabrikant.hosting import MergeQueueEntry

    qm = pr_merge._QueueMerge(
        _QueueStub(MergeQueueEntry("QUEUED", 1, A)),  # type: ignore[arg-type]
        "o/r",
        7,
        {},
        lambda _l: None,
        expected_head=A,
        approved_head=A,
    )
    res = qm.enqueue(_as_pr(A), MergeQueue())
    assert res["ok"] is True and res["verdict"] == pr_merge.VERDICT_QUEUED


def test_trigger_head_prefers_the_approved_head():
    ctx = {
        "pr_number": "7",
        "pr_head_sha": A,
        "pr_verified_head_sha": A,
        "pr_approved_head_sha": B,
        "pr_approved_head_number": "7",
    }
    assert pr_merge._trigger_head(ctx, 7) == B
    ctx["pr_approved_head_number"] = "8"  # bound to another PR: ignored, the verified head stays
    assert pr_merge._trigger_head(ctx, 7) == A
    ctx["pr_number"] = "8"
    assert pr_merge._trigger_head(ctx, 7) == ""


def test_advance_update_branch_head_follows_only_recorded_edges():
    assert pr_merge.advance_update_branch_head(A, "") == A
    assert pr_merge.advance_update_branch_head(A, f"{A}>{B}") == B
    assert pr_merge.advance_update_branch_head(A, f"{A}>{B},{B}>{C}") == C
    assert pr_merge.advance_update_branch_head(A, f"{B}>{C}") == A
    assert pr_merge.advance_update_branch_head(A, f"{A}>{B},{B}>{A}") == B


def test_a_head_reached_through_the_runs_update_branch_edges_keeps_the_approval(monkeypatch):
    calls = _github(monkeypatch, head=C)
    res = _run(ctx={"pr_update_branch_edges": f"{A}>{B},{B}>{C}"})
    assert res["ok"] is True
    merge = [c for c in calls if c[1].endswith("/merge")]
    assert len(merge) == 1 and merge[0][2] == {"merge_method": "squash", "sha": C, "commit_title": "t"}


def test_a_foreign_head_after_an_update_branch_edge_is_approval_stale(monkeypatch):
    calls = _github(monkeypatch, head=C)
    res = _run(ctx={"pr_update_branch_edges": f"{A}>{B}"})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "approval stale (head moved" in res["summary"]
    assert not any(c[1].endswith("/merge") for c in calls)
