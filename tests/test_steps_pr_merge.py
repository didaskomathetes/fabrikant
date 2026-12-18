"""Step: pr_merge (ADR 0010) — merge a PR via the developer token."""

from __future__ import annotations

import time

import pytest
from helpers import http_error

from fabrikant import gitops
from fabrikant.hosting import GitHubProvider, HostingNotSupported, PullRequest, RequiredChecks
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


@pytest.mark.parametrize(
    ("lang", "summary"),
    [
        ("en", "PR #7 merged (squash) https://gh/commit/x"),
        ("de", "PR #7 gemerged (squash) https://gh/commit/x"),
    ],
)
def test_merge_ok_squash(monkeypatch, lang, summary):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    seen = _patch(monkeypatch, {"merged": True, "html_url": "https://gh/commit/x"})
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r"})
    assert res["ok"] is True
    assert res["summary"] == summary
    assert seen["method"] == "PUT"
    assert seen["url"] == "https://api.github.com/repos/o/r/pulls/7/merge"
    assert seen["token"] == "tok-dev"  # developer identity (app)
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


# ---------------------------------------------------------------- Failure class (ADR 0035)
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
    # PR number missing from the context (e.g. no PR in the preceding steps) — not an environment error
    assert pr_merge._step_pr_merge({}, {"repo": "o/r"})["failure_kind"] == "unknown"
    assert pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r", "method": "x"})["failure_kind"] == "environment"


# ---------------------------------------------------------------- update_branch
OLD, NEW = "old111", "new222"


def _pr(head, mergeable: bool | None = True, state="clean"):  # GitHub: mergeable=null = not yet computed
    return {"head": {"sha": head}, "base": {"ref": "main"}, "mergeable": mergeable, "mergeable_state": state}


def _rollup(head, *contexts):
    """GraphQL answer of `required_checks`: the head commit with its check runs/statuses."""
    commit = {"oid": head, "statusCheckRollup": {"contexts": {"nodes": list(contexts)}}}
    return {"data": {"repository": {"pullRequest": {"commits": {"nodes": [{"commit": commit}]}}}}}


def _run_check(name, status="COMPLETED", conclusion: str | None = "SUCCESS", required=True):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion, "isRequired": required}


def _patch_update(monkeypatch, *, pr_seq, behind_by=2, update_exc=None, checks=None, merge_exc=None):
    """Fake GitHub: GET pull yields ``pr_seq`` one after another (the last one stays), compare ``behind_by``.

    ``checks``: GraphQL answers of `required_checks` one after the other (the last one stays; default: no checks);
    ``merge_exc``: the merge raises it."""
    calls = []
    # `queue: auto` first reads the PR (already merged?) and, with `update_branch`, the base's merge queue
    # (GraphQL; the PR must not be updated if it is queued): that read takes the first PR of the sequence
    seq = [pr_seq[0], *pr_seq]
    rollups = list(checks or [_rollup("")])

    def _api(method, url, token, payload=None, accept=None):
        if url.endswith("/graphql"):
            if "statusCheckRollup" in payload["query"]:
                calls.append(("GRAPHQL", "required_checks", None))
                return rollups.pop(0) if len(rollups) > 1 else rollups[0]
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
        if merge_exc is not None:
            raise merge_exc
        return {"merged": True}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _api)
    monkeypatch.setattr(pr_merge, "_UPDATE_POLL_INTERVAL_S", 0)
    monkeypatch.setattr(pr_merge, "_UPDATE_CHECKS_POLL_INTERVAL_S", 0)
    return calls


def _updates(calls) -> list:
    return [c for c in calls if c[1].endswith("/update-branch")]


def _merged(calls) -> bool:
    return any(c[1].endswith("/merge") for c in calls)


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
    """`update_branch_checks_timeout: 0`: read the new head's checks once, then merge at once."""
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD), _pr(NEW, True, "blocked")])
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {**STEP, "update_branch_checks_timeout": 0})
    assert res["ok"] is True
    upd = next(i for i, c in enumerate(calls) if c[1].endswith("/update-branch"))
    # one poll finds the new head, one check read, then straight to the merge — no check-wait polls in between
    assert calls[upd + 1] == ("GET", "/pulls/7", None)
    assert calls[upd + 2] == ("GRAPHQL", "required_checks", None)
    assert calls[upd + 3][1].endswith("/merge")


def test_update_branch_checks_never_settle_merge_405_is_outcome(monkeypatch):
    """Bounded wait: checks still pending at the deadline → the step merges anyway and the host decides. GitHub
    answers HTTP 405 for a head whose required checks are pending: an `outcome` failure, not a crash or a retry."""
    err = http_error(
        405, "u", "Method Not Allowed", body=b'{"message": "Required status check \\"test\\" is expected."}'
    )
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD), _pr(NEW, True, "blocked")], merge_exc=err)
    monkeypatch.setattr(pr_merge, "_UPDATE_CHECKS_WAIT_TIMEOUT_S", 0)
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "HTTP 405" in res["summary"] and "is expected" in res["summary"]
    assert calls[-1] == ("PUT", "/pulls/7/merge", {"merge_method": "squash", "sha": NEW})


def test_update_branch_conflict_during_checks_wait_is_outcome(monkeypatch):
    """A conflict surfacing while waiting for the new head's checks fails the step (`outcome`)
    and never reaches the merge API."""
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD), _pr(NEW, True, "blocked"), _pr(NEW, False, "dirty")])
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert not _merged(calls)


def test_update_branch_foreign_push_during_checks_wait_is_never_merged(monkeypatch):
    """Someone pushes while the step waits for the checks of the head update-branch created: that commit passed no
    pr_review/human_gate, so the step fails (`outcome`) instead of merging (or queueing) it."""
    foreign = "foreign333"
    calls = _patch_update(
        monkeypatch,
        pr_seq=[_pr(OLD), _pr(NEW, True, "blocked"), _pr(foreign, True, "blocked"), _pr(foreign, True, "clean")],
    )
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert NEW[:12] in res["summary"] and foreign[:12] in res["summary"]
    assert not _merged(calls)


def test_update_branch_merges_the_first_head_after_the_update(monkeypatch):
    """The head the step merges is the first new head the host reports after update-branch (the commit the update
    created), passed to the merge call as `sha`."""
    calls = _patch_update(
        monkeypatch, pr_seq=[_pr(OLD), _pr(OLD, None, "unknown"), _pr(NEW, None, "unknown"), _pr(NEW, True, "clean")]
    )
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is True
    assert calls[-1] == ("PUT", "/pulls/7/merge", {"merge_method": "squash", "sha": NEW})


def test_update_branch_base_moved_during_wait_updates_again(monkeypatch):
    """main moves on while the checks of the update run (`mergeable_state: behind`): update again from the head the
    step made, then merge the newest own head — instead of a merge that GitHub refuses (HTTP 405)."""
    newer = "newer444"
    calls = _patch_update(
        monkeypatch,
        pr_seq=[_pr(OLD), _pr(NEW, True, "blocked"), _pr(NEW, True, "behind"), _pr(newer, True, "clean")],
    )
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is True
    assert [c[2] for c in _updates(calls)] == [{"expected_head_sha": OLD}, {"expected_head_sha": NEW}]
    assert calls[-1] == ("PUT", "/pulls/7/merge", {"merge_method": "squash", "sha": newer})


def test_update_branch_base_keeps_moving_is_bounded(monkeypatch):
    """A base that moves on after every update: at most `_UPDATE_MAX_ROUNDS` updates, then a clear `outcome`."""
    heads = ["h1", "h2", "h3"]
    seq = [_pr(OLD)] + [_pr(h, True, "behind") for h in heads]
    calls = _patch_update(monkeypatch, pr_seq=seq)
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert str(pr_merge._UPDATE_MAX_ROUNDS) in res["summary"]
    assert len(_updates(calls)) == pr_merge._UPDATE_MAX_ROUNDS == len(heads)
    assert not _merged(calls)


def test_update_branch_red_required_check_fails_fast(monkeypatch):
    """`blocked` also means a red required check: that does not turn green by waiting, so the step fails at once
    (`outcome`, the check named) instead of polling until the timeout."""
    red = _rollup(NEW, _run_check("lint"), _run_check("test", conclusion="FAILURE"))
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD), _pr(NEW, True, "blocked")], checks=[red])
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {**STEP, "update_branch_checks_timeout": 3600})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "test" in res["summary"] and "lint" not in res["summary"]
    assert [c for c in calls if c[0] == "GRAPHQL"] == [("GRAPHQL", "required_checks", None)]
    assert not _merged(calls)


@pytest.mark.parametrize(
    "rollup",
    [
        _rollup(NEW, _run_check("test", status="IN_PROGRESS", conclusion=None)),  # still running
        _rollup(OLD, _run_check("test", conclusion="FAILURE")),  # red on another head
    ],
)
def test_update_branch_pending_or_unrelated_checks_keep_waiting(monkeypatch, rollup):
    # The scripted rollup answers once, then the head's checks are green: `pending` in particular now
    # counts even on a `clean` PR (the host state catches up a poll later), so it must turn green here.
    calls = _patch_update(
        monkeypatch,
        pr_seq=[_pr(OLD), _pr(NEW, True, "blocked"), _pr(NEW, True, "clean")],
        checks=[rollup, _rollup(NEW)],
    )
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is True
    assert calls[-1] == ("PUT", "/pulls/7/merge", {"merge_method": "squash", "sha": NEW})


def test_update_branch_unreadable_checks_fall_back_to_mergeable_state(monkeypatch):
    """A host that cannot report required checks is asked once; the wait then relies on `mergeable_state`."""
    from fabrikant.hosting import HostingNotSupported

    calls = _patch_update(
        monkeypatch, pr_seq=[_pr(OLD), _pr(NEW, True, "blocked"), _pr(NEW, True, "blocked"), _pr(NEW, True, "clean")]
    )
    asked = []

    def unsupported(self, ref, number):
        asked.append(number)
        raise HostingNotSupported("required_checks")

    monkeypatch.setattr(GitHubProvider, "required_checks", unsupported)
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is True and asked == [7]
    assert calls[-1] == ("PUT", "/pulls/7/merge", {"merge_method": "squash", "sha": NEW})


def test_update_branch_missing_checks_wait_even_when_mergeable_clean(monkeypatch):
    """Issue #606: right after update-branch the new head has no check runs yet and GitHub can report
    `mergeable_state: clean`; the step must still wait until the required checks exist and finish
    (`RequiredChecks.missing`), not merge at once (the merge API would refuse with HTTP 405)."""
    answers = [RequiredChecks(head_sha=NEW, missing=("test",)), RequiredChecks(head_sha=NEW)]
    asked: list[int] = []

    def required(self, ref, number):
        asked.append(number)
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(GitHubProvider, "required_checks", required)
    calls = _patch_update(
        monkeypatch,
        pr_seq=[_pr(OLD), _pr(OLD, None, "unknown"), _pr(NEW, True, "clean")],
    )
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {**STEP, "update_branch_checks_timeout": 3600})
    assert res["ok"] is True
    assert len(asked) >= 2  # missing first, then green — the merge did not race the missing check
    assert calls[-1] == ("PUT", "/pulls/7/merge", {"merge_method": "squash", "sha": NEW})


class _ChecksHost:
    """Fake host for the required-checks waits: reports scripted `RequiredChecks`, merges on script."""

    def __init__(self, checks=(), merge_errors=(), pr=None, prs=()):
        self.checks = list(checks)
        self.merge_errors = list(merge_errors)
        self.prs = list(prs)
        self.pr = pr or PullRequest(
            7, "t", "", "open", [], "https://host/o/r/pull/7", "f", OLD, "main", raw={"mergeable_state": "clean"}
        )
        self.merge_calls = 0
        self.check_calls = 0

    def get_pr(self, repo, number):
        if self.prs:
            return self.prs.pop(0) if len(self.prs) > 1 else self.prs[0]
        return self.pr

    def required_checks(self, repo, number):
        self.check_calls += 1
        if len(self.checks) > 1:
            return self.checks.pop(0)
        return self.checks[0] if self.checks else RequiredChecks(head_sha=self.pr.head_sha)

    def merge_queue(self, repo, branch):
        raise HostingNotSupported("no merge queues")

    def merge_pr(self, repo, number, *, method="squash", sha=None):
        self.merge_calls += 1
        if self.merge_errors:
            raise self.merge_errors.pop(0)
        return PullRequest(7, "t", "", "closed", [], "https://host/m", "f", OLD, "main", raw={"merged": True})


def _run_checks_host(monkeypatch, host, step=None):
    monkeypatch.setattr(pr_merge, "get_provider", lambda repo: host)
    monkeypatch.setattr(pr_merge, "_UPDATE_CHECKS_POLL_INTERVAL_S", 0)
    return pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r", **(step or {})})


def test_without_update_branch_waits_for_missing_and_pending_checks(monkeypatch):
    """Without `update_branch` the engine itself waits: missing, then pending, then green — no
    `wait-ci` gate in the spec needed. The merge happens only after green."""

    def _pr_state(state):
        return PullRequest(7, "t", "", "open", [], "https://host/p/7", "f", OLD, "main", raw={"mergeable_state": state})

    host = _ChecksHost(
        checks=[
            RequiredChecks(head_sha=OLD, missing=("test",)),
            RequiredChecks(head_sha=OLD, pending=("test",)),
            RequiredChecks(head_sha=OLD),
        ],
        prs=[_pr_state("blocked"), _pr_state("blocked"), _pr_state("clean")],
    )
    res = _run_checks_host(monkeypatch, host, {"update_branch_checks_timeout": 3600})
    assert res["ok"] is True
    assert host.check_calls == 3 and host.merge_calls == 1


def test_without_update_branch_red_required_check_fails_at_once(monkeypatch):
    host = _ChecksHost(checks=[RequiredChecks(head_sha=OLD, failed=("test",))])
    res = _run_checks_host(monkeypatch, host)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "test" in res["summary"]
    assert host.merge_calls == 0


def test_red_non_required_check_prevents_merge_and_names_it(monkeypatch):
    """Regression #659: a red non-required check on the head blocks the automatic merge."""
    host = _ChecksHost(checks=[RequiredChecks(head_sha=OLD, failed=("postgres",))])
    res = _run_checks_host(monkeypatch, host)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "postgres" in res["summary"] and "Checks" in res["summary"]
    assert host.merge_calls == 0


def test_ignored_red_check_merges(monkeypatch):
    host = _ChecksHost(checks=[RequiredChecks(head_sha=OLD, failed=("postgres",))])
    res = _run_checks_host(monkeypatch, host, {"ignore_checks": ["postgres"]})
    assert res["ok"] is True and host.merge_calls == 1


def test_ignored_check_name_is_stripped(monkeypatch):
    """Load-time validation accepts padded names; matching must strip them too."""
    host = _ChecksHost(checks=[RequiredChecks(head_sha=OLD, failed=("postgres",))])
    res = _run_checks_host(monkeypatch, host, {"ignore_checks": [" postgres "]})
    assert res["ok"] is True and host.merge_calls == 1


def test_ignored_pending_or_missing_check_does_not_wait(monkeypatch):
    host = _ChecksHost(
        checks=[RequiredChecks(head_sha=OLD, pending=("postgres",), missing=("postgres",))],
    )
    res = _run_checks_host(monkeypatch, host, {"ignore_checks": ["postgres"], "update_branch_checks_timeout": 3600})
    assert res["ok"] is True and host.check_calls == 1 and host.merge_calls == 1


def test_pending_then_green_check_waits_then_merges(monkeypatch):
    host = _ChecksHost(checks=[RequiredChecks(head_sha=OLD, pending=("postgres",)), RequiredChecks(head_sha=OLD)])
    res = _run_checks_host(monkeypatch, host, {"update_branch_checks_timeout": 3600})
    assert res["ok"] is True and host.check_calls == 2 and host.merge_calls == 1


def test_red_non_required_check_fails_even_with_timeout_zero(monkeypatch):
    host = _ChecksHost(checks=[RequiredChecks(head_sha=OLD, failed=("postgres",))])
    res = _run_checks_host(monkeypatch, host, {"update_branch_checks_timeout": 0})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "postgres" in res["summary"] and host.merge_calls == 0


def test_ignored_red_check_on_updated_head_merges(monkeypatch):
    red = _rollup(NEW, _run_check("lint"), _run_check("postgres", conclusion="FAILURE", required=False))
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD), _pr(NEW, True, "clean")], checks=[red])
    step = {**STEP, "update_branch_checks_timeout": 3600, "ignore_checks": ["postgres"]}
    res = pr_merge._step_pr_merge({"pr_number": "7"}, step)
    assert res["ok"] is True and _merged(calls)


def test_red_non_required_check_on_updated_head_fails(monkeypatch):
    red = _rollup(NEW, _run_check("lint"), _run_check("postgres", conclusion="CANCELLED", required=False))
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD), _pr(NEW, True, "blocked")], checks=[red])
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {**STEP, "update_branch_checks_timeout": 3600})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "postgres" in res["summary"] and not _merged(calls)


def test_405_required_checks_in_progress_waits_and_retries(monkeypatch):
    err = http_error(
        405,
        "u",
        "Method Not Allowed",
        body=b'{"message": "2 of 7 required status checks are in progress"}',
    )
    host = _ChecksHost(merge_errors=[err])
    res = _run_checks_host(monkeypatch, host)
    assert res["ok"] is True
    assert host.merge_calls == 2


def test_pending_required_check_waits_even_when_mergeable_clean(monkeypatch):
    """A required check still running (`pending`) counts even when GitHub reports `clean` — the lagging
    state must not win over the rollup (same race as `missing`): wait until it finishes, then merge."""
    host = _ChecksHost(
        checks=[RequiredChecks(head_sha=OLD, pending=("test",)), RequiredChecks(head_sha=OLD)],
    )
    res = _run_checks_host(monkeypatch, host, {"update_branch_checks_timeout": 3600})
    assert res["ok"] is True
    assert host.check_calls == 2 and host.merge_calls == 1  # pending first, then green — no merge in between


def test_405_retry_red_required_check_fails_fast(monkeypatch):
    """A required check that turns red while a 405 "in progress" is retried fails at once with the
    red-check message — the retry loop re-reads the checks instead of blindly re-merging to the timeout."""
    err = http_error(
        405,
        "u",
        "Method Not Allowed",
        body=b'{"message": "2 of 7 required status checks are in progress"}',
    )
    host = _ChecksHost(
        checks=[RequiredChecks(head_sha=OLD), RequiredChecks(head_sha=OLD, failed=("test",))],
        merge_errors=[err],
    )
    res = _run_checks_host(monkeypatch, host, {"update_branch_checks_timeout": 3600})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "test" in res["summary"] and "HTTP 405" not in res["summary"]
    assert host.merge_calls == 1 and host.check_calls == 2  # green wait, 405, red on the retry re-read


def test_405_persistent_after_wait_consumed_timeout_is_outcome_at_deadline(monkeypatch):
    """One timeout bounds the whole step: the pre-merge wait consumes it (checks never appear), the
    merge then earns a persistent 405 — the step fails once the original timeout elapses, not after a
    second full timeout of retries."""
    err = http_error(
        405,
        "u",
        "Method Not Allowed",
        body=b'{"message": "2 of 7 required status checks are in progress"}',
    )

    class _Always405Host(_ChecksHost):
        def merge_pr(self, repo, number, *, method="squash", sha=None):
            self.merge_calls += 1
            raise err

    host = _Always405Host(checks=[RequiredChecks(head_sha=OLD, missing=("test",))])
    monkeypatch.setattr(pr_merge, "get_provider", lambda repo: host)
    monkeypatch.setattr(pr_merge, "_UPDATE_CHECKS_POLL_INTERVAL_S", 0.05)
    start = time.monotonic()
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r", "update_branch_checks_timeout": 1})
    elapsed = time.monotonic() - start
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "HTTP 405" in res["summary"] and host.merge_calls >= 1
    assert 0.9 <= elapsed < 1.8  # ~the one timeout (wait), not wait + a second retry timeout


def test_405_required_checks_in_progress_after_timeout_is_outcome(monkeypatch):
    err = http_error(
        405,
        "u",
        "Method Not Allowed",
        body=b'{"message": "Required status checks are in progress"}',
    )
    host = _ChecksHost(merge_errors=[err])
    res = _run_checks_host(monkeypatch, host, {"update_branch_checks_timeout": 0})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "HTTP 405" in res["summary"]
    assert host.merge_calls == 1


def test_wait_before_merge_skips_merged_or_unmergeable_pr(monkeypatch):
    """An already-merged (or proven unmergeable) PR is not waited on: the merge call confirms/decides."""
    merged_pr = PullRequest(7, "t", "", "closed", [], "https://host/p/7", "f", OLD, "main", raw={"merged": True})
    host = _ChecksHost(pr=merged_pr)
    res = _run_checks_host(monkeypatch, host, {"queue": "never"})
    assert res["ok"] is True and host.merge_calls == 1 and host.check_calls == 0


def test_wait_before_merge_deadline_merges_anyway(monkeypatch):
    """Checks that never appear: the wait is bounded by the timeout, then the step merges anyway."""
    host = _ChecksHost(checks=[RequiredChecks(head_sha=OLD, missing=("test",))])
    res = _run_checks_host(monkeypatch, host, {"update_branch_checks_timeout": 1})
    assert res["ok"] is True and host.merge_calls == 1 and host.check_calls > 1


def test_wait_before_merge_poll_read_failure_merges_anyway(monkeypatch):
    """A PR read that fails mid-wait ends the wait; the merge API decides (it answers for itself)."""

    class _FlakyHost(_ChecksHost):
        def __init__(self):
            super().__init__(checks=[RequiredChecks(head_sha=OLD, missing=("test",))])
            self.reads = 0

        def get_pr(self, repo, number):
            self.reads += 1
            if self.reads > 1:
                raise HostingNotSupported("read gone")  # a _HOST_ERRORS-class read failure ends the wait
            return self.pr

    host = _FlakyHost()
    res = _run_checks_host(monkeypatch, host)
    assert res["ok"] is True and host.merge_calls == 1


def test_update_branch_not_behind_skips_update(monkeypatch):
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD)], behind_by=0)
    res = pr_merge._step_pr_merge({"pr_number": "7"}, STEP)
    assert res["ok"] is True
    assert not any(u.endswith("/update-branch") for _, u, _ in calls)
    assert calls[-1][2] == {"merge_method": "squash"}


def test_update_branch_disabled_by_default(monkeypatch):
    calls = _patch_update(monkeypatch, pr_seq=[_pr(OLD)])
    pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": "o/r"})
    # queue:auto reads the PR (already merged?), the engine reuses that read and polls the head's
    # required checks once (nothing outstanding), then merges — still no update-branch anywhere.
    assert [c[0] for c in calls] == ["GET", "GRAPHQL", "PUT"]
    assert not _updates(calls)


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
    _patch_update(monkeypatch, pr_seq=[_pr(OLD)])  # head never changes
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
