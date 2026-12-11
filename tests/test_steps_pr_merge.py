"""Step: pr_merge (ADR 0010) — PR mergen via Developer-Token."""

from __future__ import annotations

import pytest
from helpers import http_error

from fabrikant import gitops
from fabrikant.hosting.base import HostingRefused
from fabrikant.steps import pr_merge

OPEN_PR = {"state": "open", "merged": False, "head": {"sha": "a" * 40, "ref": "f"}, "base": {"ref": "main"}}


def _patch(monkeypatch, response=None, exc=None, pr=None):
    """Fake GitHub: the merge answers ``response`` (or raises ``exc``); ``queue: auto`` first reads the PR (``pr``,
    default open). ``seen`` holds the last call: the merge."""
    seen = {}

    def _api(method, url, token, payload=None, accept=None):
        seen.update(method=method, url=url, token=token, payload=payload)
        if exc is not None:
            raise exc
        if method == "GET":
            return pr or OPEN_PR
        return response or {}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": f"tok-{role}")
    monkeypatch.setattr(gitops, "_gh_api", _api)
    return seen


def test_merge_ok_squash(monkeypatch):
    seen = _patch(monkeypatch, {"merged": True, "html_url": "https://gh/commit/x"})
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r"})
    assert res["ok"] is True
    assert "gemerged" in res["summary"]
    assert seen["method"] == "PUT"
    assert seen["url"] == "https://api.github.com/repos/o/r/pulls/7/merge"
    assert seen["token"] == "tok-dev"  # Developer-Identity (App)
    assert seen["payload"] == {"merge_method": "squash"}


def test_merge_method_rebase(monkeypatch):
    seen = _patch(monkeypatch, {"merged": True})
    res = pr_merge._step_pr_merge({"pr_number": "3"}, {"repo": "o/r", "method": "rebase"})
    assert res["ok"] is True
    assert seen["payload"] == {"merge_method": "rebase"}


def test_merge_invalid_method(monkeypatch):
    _patch(monkeypatch)
    res = pr_merge._step_pr_merge({"pr_number": "3"}, {"repo": "o/r", "method": "fast-forward"})
    assert res["ok"] is False
    assert "ungültig" in res["summary"]


def test_merge_http_error(monkeypatch):
    err = http_error(
        405,
        "https://api.github.com/repos/o/r/pulls/7/merge",
        "Method Not Allowed",
        body=b'{"message": "Not mergeable"}',
    )
    _patch(monkeypatch, exc=err)
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r"})
    assert res["ok"] is False
    assert "HTTP 405" in res["summary"]
    assert "Not mergeable" in res["summary"]


def test_merge_merged_false(monkeypatch):
    _patch(monkeypatch, {"merged": False, "message": "merge commit already exists"})
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r"})
    assert res["ok"] is False
    assert "nicht gemerged" in res["summary"]


def test_merge_no_pr_number(monkeypatch):
    _patch(monkeypatch)
    res = pr_merge._step_pr_merge({}, {"repo": "o/r"})
    assert res["ok"] is False
    assert "nicht auflösbar" in res["summary"]


def test_merge_pr_from_step_def(monkeypatch):
    seen = _patch(monkeypatch, {"merged": True})
    res = pr_merge._step_pr_merge({"pr_number": "1"}, {"repo": "o/r", "pr": "4"})
    assert res["ok"] is True
    assert "/pulls/4/merge" in seen["url"]


def test_already_merged_pr_is_confirmed_without_the_merge_api(monkeypatch):
    """GitHub answers a merge of a merged PR with 200 `merged: true`: read first, so it does not pass as a merge."""
    seen = _patch(monkeypatch, {"merged": True}, pr=dict(OPEN_PR, state="closed", merged=True))
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r"})
    assert res["ok"] is True and res["verdict"] == "merged"
    assert seen["method"] == "GET"  # no merge call


def test_merge_missing_repo_raises():
    with pytest.raises(ValueError, match="repo"):
        pr_merge._step_pr_merge({"pr_number": "1"}, {})


# ---------------------------------------------------------------- Fehlerklasse (ADR 0035)
@pytest.mark.parametrize(
    ("code", "kind"), [(405, "outcome"), (409, "outcome"), (502, "transient"), (403, "environment")]
)
def test_merge_http_error_kind(monkeypatch, code, kind):
    err = http_error(code, "https://api.github.com/x", "x", body=b"{}")
    _patch(monkeypatch, exc=err)
    assert pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r"})["failure_kind"] == kind


@pytest.mark.parametrize("code", [401, 403])
def test_merge_auth_error_from_adapter_is_environment(monkeypatch, code):
    """ADR 0076: the adapter translates a rejected credential (401/403) into the port
    error. The step classifies it as ``environment`` without reading an HTTP status itself
    (regression: the normalized error used to escape the step's HTTPError handler)."""
    _patch(monkeypatch, exc=HostingRefused(code, f"credentials rejected (HTTP {code})"))
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r"})
    assert res["ok"] is False and res["failure_kind"] == "environment"
    assert f"HTTP {code}" in res["summary"]


def test_merge_config_and_refusal_kinds(monkeypatch):
    _patch(monkeypatch, {"merged": False, "message": "nope"})
    assert pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r"})["failure_kind"] == "outcome"
    # PR-Number fehlt im Kontext (z. B. kein PR im Vorlauf) — kein Umgebungsfehler
    assert pr_merge._step_pr_merge({}, {"repo": "o/r"})["failure_kind"] == "unknown"
    assert pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r", "method": "x"})["failure_kind"] == "environment"


# ---------------------------------------------------------------- update_branch
OLD, NEW = "old111", "new222"


def _pr(head, mergeable: bool | None = True, state="clean"):  # GitHub: mergeable=null = noch nicht berechnet
    return {"head": {"sha": head}, "base": {"ref": "main"}, "mergeable": mergeable, "mergeable_state": state}


def _patch_update(monkeypatch, *, pr_seq, behind_by=2, update_exc=None):
    """Fake-GitHub: GET pull liefert ``pr_seq`` nacheinander (letzter bleibt), compare ``behind_by``."""
    calls = []
    # `queue: auto` first reads the PR (already merged?) and, with `update_branch`, the base's merge queue
    # (GraphQL; the PR must not be updated if it is queued): that read takes the first PR of the sequence
    seq = [pr_seq[0], *pr_seq]

    def _api(method, url, token, payload=None, accept=None):
        if url.endswith("/graphql"):
            return {"data": {"repository": {"mergeQueue": None}}}  # no merge queue
        calls.append((method, url.split("/repos/o/r")[1], payload))
        if url.endswith("/update-branch"):
            if update_exc:
                raise update_exc
            return {"message": "Updating pull request branch."}
        if "/compare/" in url:
            return {"behind_by": behind_by}
        if method == "GET":
            return seq.pop(0) if len(seq) > 1 else seq[0]
        return {"merged": True}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _api)
    monkeypatch.setattr(pr_merge, "_UPDATE_POLL_INTERVAL_S", 0)
    monkeypatch.setattr(pr_merge, "_UPDATE_CHECKS_POLL_INTERVAL_S", 0)
    return calls


STEP = {"repo": "o/r", "update_branch": True}


def test_update_branch_behind_updates_then_merges(monkeypatch):
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD), _pr(OLD, None, "unknown"), _pr(NEW)])
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is True
    assert ("PUT", "/pulls/7/update-branch", {"expected_head_sha": OLD}) in calls
    assert calls[-1] == ("PUT", "/pulls/7/merge", {"merge_method": "squash", "sha": NEW})


def test_update_branch_waits_for_checks_on_new_head(monkeypatch):
    """Regression: update-branch creates a new head whose required checks are pending again
    (`mergeable_state: blocked`); merging at once makes GitHub answer HTTP 405 and drops the run.
    The step polls until the new head is no longer blocked, then merges exactly that head."""
    calls = _patch_update(
        monkeypatch,
        pr_seq=[
            _pr(OLD),
            _pr(OLD, None, "unknown"),
            _pr(NEW, True, "blocked"),  # new head, required checks pending
            _pr(NEW, True, "blocked"),
            _pr(NEW, True, "clean"),  # checks green on the new head
        ],
    )
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {**STEP, "update_branch_checks_timeout": 60})
    assert res["ok"] is True
    upd = next(i for i, c in enumerate(calls) if c[1].endswith("/update-branch"))
    merge = next(i for i, c in enumerate(calls) if c[1].endswith("/merge"))
    polls_after_update = [c for c in calls[upd + 1 : merge] if c[0] == "GET"]
    assert len(polls_after_update) >= 3  # blocked, blocked, clean — the merge did not race the checks
    assert calls[-1] == ("PUT", "/pulls/7/merge", {"merge_method": "squash", "sha": NEW})


def test_update_branch_checks_timeout_zero_disables_wait(monkeypatch):
    """`update_branch_checks_timeout: 0`: merge the updated head at once (old behaviour)."""
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD), _pr(NEW, True, "blocked")])
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {**STEP, "update_branch_checks_timeout": 0})
    assert res["ok"] is True
    upd = next(i for i, c in enumerate(calls) if c[1].endswith("/update-branch"))
    # one poll finds the new head, then straight to the merge — no check-wait polls in between
    assert calls[upd + 1] == ("GET", "/pulls/7", None) and calls[upd + 2][1].endswith("/merge")


def test_update_branch_checks_never_settle_falls_through_to_merge(monkeypatch):
    """Bounded wait: checks still pending at the deadline → the step merges anyway and the host
    decides (HTTP 405 stays an `outcome` failure), instead of waiting forever."""
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD), _pr(NEW, True, "blocked")])
    monkeypatch.setattr(pr_merge, "_UPDATE_CHECKS_WAIT_TIMEOUT_S", 0)
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is True  # the fake host accepts; a real one would answer 405 (outcome)
    assert calls[-1] == ("PUT", "/pulls/7/merge", {"merge_method": "squash", "sha": NEW})


def test_update_branch_conflict_during_checks_wait_is_outcome(monkeypatch):
    """A conflict surfacing while waiting for the new head's checks fails the step (`outcome`)
    and never reaches the merge API."""
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD), _pr(NEW, True, "blocked"), _pr(NEW, False, "dirty")])
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert not any(u.endswith("/merge") for _, u, _ in calls)


def test_update_branch_checks_timeout_invalid_is_environment(monkeypatch):
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD)])
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {**STEP, "update_branch_checks_timeout": "soon"})
    assert res["ok"] is False and res["failure_kind"] == "environment"
    assert not any(u.endswith("/update-branch") for _, u, _ in calls)


def test_update_branch_not_behind_skips_update(monkeypatch):
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD)], behind_by=0)
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is True
    assert not any(u.endswith("/update-branch") for _, u, _ in calls)
    assert calls[-1][2] == {"merge_method": "squash"}


def test_update_branch_disabled_by_default(monkeypatch):
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD)])
    pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r"})
    assert [c[0] for c in calls] == ["GET", "PUT"]  # read the PR (already merged?), then only the merge


def test_update_branch_422_is_conflict(monkeypatch):
    err = http_error(422, "u", "Unprocessable", body=b"{}")
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD)], update_exc=err)
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "PR #7" in res["summary"] and "Konflikt" in res["summary"]
    assert not any(u.endswith("/merge") for _, u, _ in calls)


def test_update_branch_conflict_before_update(monkeypatch):
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD, False, "dirty")])
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert not any("/compare/" in u or u.endswith(("/update-branch", "/merge")) for _, u, _ in calls)


def test_update_branch_unmergeable_after_update(monkeypatch):
    _patch_update(monkeypatch, pr_seq=[_pr(OLD), _pr(NEW, False, "dirty")])
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "nach update-branch" in res["summary"]


def test_update_branch_wait_timeout_is_transient(monkeypatch):
    _patch_update(monkeypatch, pr_seq=[_pr(OLD)])  # Head ändert sich nie
    monkeypatch.setattr(pr_merge, "_UPDATE_WAIT_TIMEOUT_S", 0)
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is False and res["failure_kind"] == "transient"


def test_update_branch_other_http_error_classified(monkeypatch):
    err = http_error(403, "u", "Forbidden", body=b"{}")
    _patch_update(monkeypatch, pr_seq=[_pr(OLD)], update_exc=err)
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is False and "HTTP 403" in res["summary"]


@pytest.mark.parametrize("code", [401, 403])
def test_update_branch_auth_error_from_adapter_is_environment(monkeypatch, code):
    """ADR 0076 edge case: update-branch sees the adapter-normalized credential
    rejection; the step returns ``environment`` (the old 401/403 classification)."""
    _patch_update(
        monkeypatch, pr_seq=[_pr(OLD)], update_exc=HostingRefused(code, f"credentials rejected (HTTP {code})")
    )
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is False and res["failure_kind"] == "environment"
    assert f"HTTP {code}" in res["summary"]


def test_update_branch_unsupported_merges_without_it(monkeypatch):
    """GitLab has no update-branch: the step merges as is and says so."""
    from fabrikant.hosting import CompareResult, HostingNotSupported, PullRequest

    merged: list[int] = []

    class _Host:
        def get_pr(self, repo, number):
            return PullRequest(number, "t", "", "open", [], "https://gl/mr/4", "f", "abc", "main")

        def compare(self, repo, base, head):
            return CompareResult(ahead_by=1, behind_by=2)

        def update_branch(self, repo, number, *, expected_head_sha=None):
            raise HostingNotSupported("gitlab: update_branch")

        def merge_queue(self, repo, branch):
            raise HostingNotSupported("gitlab: merge trains")

        def merge_pr(self, repo, number, *, method="squash", sha=None):
            merged.append(number)
            return self.get_pr(repo, number)

    monkeypatch.setattr(pr_merge, "get_provider", lambda repo: _Host())

    res = pr_merge._step_pr_merge({"pr_number": "4"}, STEP)

    assert res["ok"] is True and merged == [4]
    assert "update-branch" in res["summary"]
