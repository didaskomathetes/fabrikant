"""pr_merge binds a direct, update-branch and pre-merge wait to the head this run checked (#467)."""

from __future__ import annotations

import pytest
from helpers import http_error

from fabrikant import gitops
from fabrikant.hosting import CompareResult, PullRequest, RequiredChecks
from fabrikant.steps import pr_merge

A = "a" * 40
B = "b" * 40
C = "c" * 40
D = "d" * 40


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


def _pr(head: str) -> dict:
    return {
        "number": 7,
        "title": "t",
        "state": "open",
        "merged": False,
        "mergeable": True,
        "head": {"sha": head, "ref": "f"},
        "base": {"ref": "main"},
    }


def _github(
    monkeypatch,
    *,
    head: str = A,
    update_to: str = "",
    merge_exc: Exception | None = None,
    head_after_refusal: str = "",
    compare_behind: int = 1,
):
    """Fake GitHub for ``pr_merge``; returns the recorded calls ``(method, url, payload)``."""
    calls: list[tuple[str, str, dict | None]] = []
    state = {"head": head, "compare_behind": compare_behind, "parents": []}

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
                if head_after_refusal:
                    state["head"] = head_after_refusal
                raise merge_exc
            return {"merged": True, "html_url": "https://gh/commit/x"}
        return {}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": f"tok-{role}")
    monkeypatch.setattr(gitops, "_gh_api", _api)
    return calls


def _run(ctx: dict | None = None, step: dict | None = None) -> dict:
    return pr_merge._step_pr_merge(
        {"pr_number": "7", **(ctx or {})},
        {"repo": "o/r", **(step or {})},
    )


def _merge_calls(calls):
    return [c for c in calls if c[1].endswith("/merge")]


def _update_calls(calls):
    return [c for c in calls if c[1].endswith("/update-branch")]


@pytest.mark.parametrize("method", ["squash", "merge", "rebase"])
def test_checked_trigger_head_is_passed_to_the_direct_merge(monkeypatch, method):
    calls = _github(monkeypatch, head=A)
    res = _run(ctx={"pr_head_sha": A}, step={"method": method})
    assert res["ok"] is True
    merge = _merge_calls(calls)
    assert len(merge) == 1
    assert merge[0][2]["merge_method"] == method and merge[0][2]["sha"] == A


def test_foreign_push_before_direct_merge_is_checked_head_moved(monkeypatch):
    calls = _github(monkeypatch, head=B)
    res = _run(ctx={"pr_head_sha": A})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert A[:12] in res["summary"] and B[:12] in res["summary"]
    assert not _merge_calls(calls)


def test_foreign_push_with_checks_wait_disabled_fails_without_merge_call(monkeypatch):
    calls = _github(monkeypatch, head=B)
    res = _run(ctx={"pr_head_sha": A}, step={"update_branch_checks_timeout": 0})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert A[:12] in res["summary"] and B[:12] in res["summary"]
    assert not _merge_calls(calls)


def test_host_refusal_after_head_move_fails_without_retrying_the_new_head(monkeypatch):
    err = http_error(409, "https://api.github.com/repos/o/r/pulls/7/merge", "Conflict", body=b"{}")
    calls = _github(monkeypatch, head=A, merge_exc=err, head_after_refusal=B)
    res = _run(ctx={"pr_head_sha": A})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert A[:12] in res["summary"] and B[:12] in res["summary"]
    assert len(_merge_calls(calls)) == 1


def test_own_verified_head_merges_but_a_later_foreign_push_fails(monkeypatch):
    calls = _github(monkeypatch, head=B)
    res = _run(ctx={"pr_head_sha": A, pr_merge.VERIFIED_HEAD_CTX: B})
    assert res["ok"] is True
    assert _merge_calls(calls)[0][2]["sha"] == B

    calls = _github(monkeypatch, head=C)
    res = _run(ctx={"pr_head_sha": A, pr_merge.VERIFIED_HEAD_CTX: B})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert B[:12] in res["summary"] and C[:12] in res["summary"]
    assert not _merge_calls(calls)


def test_trigger_head_reached_through_own_update_branch_edges_merges(monkeypatch):
    calls = _github(monkeypatch, head=C)
    res = _run(ctx={"pr_head_sha": A, pr_merge.UPDATE_BRANCH_EDGES_CTX: f"{A}>{B},{B}>{C}"})
    assert res["ok"] is True
    assert _merge_calls(calls)[0][2]["sha"] == C


def test_foreign_push_before_update_branch_fails_without_starting_it(monkeypatch):
    calls = _github(monkeypatch, head=B)
    res = _run(ctx={"pr_head_sha": A}, step={"update_branch": True})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert A[:12] in res["summary"] and B[:12] in res["summary"]
    assert not _update_calls(calls) and not _merge_calls(calls)


def test_update_branch_starts_from_checked_head_and_merges_only_its_commit(monkeypatch):
    calls = _github(monkeypatch, head=A, update_to=C)
    res = _run(ctx={"pr_head_sha": A}, step={"update_branch": True})
    assert res["ok"] is True
    assert _update_calls(calls)[0][2] == {"expected_head_sha": A}
    assert _merge_calls(calls)[0][2]["sha"] == C


def test_update_branch_without_checked_head_stays_unpinned(monkeypatch):
    calls = _github(monkeypatch, head=B, update_to=C)
    res = _run(step={"update_branch": True})
    assert res["ok"] is True
    assert _update_calls(calls)[0][2] == {"expected_head_sha": B}
    assert _merge_calls(calls)[0][2]["sha"] == C


def test_approved_head_still_takes_precedence_over_verified_and_trigger_heads(monkeypatch):
    calls = _github(monkeypatch, head=B)
    res = _run(
        ctx={
            "pr_head_sha": A,
            pr_merge.VERIFIED_HEAD_CTX: A,
            pr_merge.APPROVED_HEAD_CTX: B,
            pr_merge.APPROVED_HEAD_NUMBER_CTX: "7",
        }
    )
    assert res["ok"] is True
    assert _merge_calls(calls)[0][2]["sha"] == B


@pytest.mark.parametrize(
    ("ctx", "step"),
    [
        ({"pr_number": "7"}, {}),
        ({"pr_number": "8", "pr_head_sha": A}, {"pr": "7"}),
    ],
)
def test_no_checked_head_for_this_pr_keeps_direct_merge_unpinned(monkeypatch, ctx, step):
    calls = _github(monkeypatch, head=B)
    res = pr_merge._step_pr_merge(ctx, {"repo": "o/r", **step})
    assert res["ok"] is True
    payload = _merge_calls(calls)[0][2]
    assert payload is not None and "sha" not in payload


def test_update_branch_foreign_push_during_checks_wait_fails_checked_head_moved(monkeypatch):
    """After our update commits C, a foreign push D during the checks wait is refused as checked-head moved."""
    monkeypatch.setattr(pr_merge, "_UPDATE_POLL_INTERVAL_S", 0)
    monkeypatch.setattr(pr_merge, "_UPDATE_CHECKS_POLL_INTERVAL_S", 0)

    class _Host:
        def __init__(self):
            self.head = A
            self.updated = False
            self.reads = 0

        def get_pr(self, repo, number):
            self.reads += 1
            # queue-auto read, BranchUpdate initial read, wait_for_updated_pr read -> then foreign push
            if self.updated and self.reads >= 4:
                self.head = D
            return PullRequest(7, "t", "", "open", [], "https://host/7", "f", self.head, "main", mergeable=True)

        def compare(self, repo, base, head):
            return CompareResult(ahead_by=1, behind_by=1 if self.head == A else 0)

        def update_branch(self, repo, number, *, expected_head_sha=None):
            assert expected_head_sha == A
            self.updated = True
            self.head = C

        def commit_parents(self, repo, sha):
            return [A, "base"] if sha == C else []

        def required_checks(self, repo, number):
            return RequiredChecks(head_sha=self.head, pending=("test",))

    host = _Host()
    monkeypatch.setattr(pr_merge, "get_provider", lambda repo: host)
    res = pr_merge._step_pr_merge(
        {"pr_number": "7", "pr_head_sha": A},
        {"repo": "o/r", "update_branch": True, "queue": "never"},
    )
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert C[:12] in res["summary"] and D[:12] in res["summary"]
