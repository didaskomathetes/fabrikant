"""Step pr_merge with a merge queue (issue #399): detection, enqueue, idempotency, removal, no-queue regression."""

from __future__ import annotations

import dataclasses
import json

import pytest
from helpers import http_error

from fabrikant import gitops
from fabrikant.hosting import (
    BaseProvider,
    Commit,
    CompareResult,
    EnqueueRejected,
    GitHubProvider,
    GitLabProvider,
    HostingError,
    HostingNotSupported,
    HostingRefused,
    MergeQueue,
    MergeQueueEntry,
    MergeQueueStatus,
    PullRequest,
    RepoRef,
    RequiredChecks,
)
from fabrikant.steps import pr_merge

REPO = "o/r"
HEAD = "a" * 40
MOVED = "b" * 40
QUEUE_REFUSAL = b'{"message": "Repository rule violations found\\n\\nChanges must be made through the merge queue"}'


@pytest.fixture(autouse=True)
def _fresh_cache():
    pr_merge.clear_queue_cache()
    yield
    pr_merge.clear_queue_cache()


class QueueHost(BaseProvider):
    """A code host in memory with GitHub's merge-queue semantics.

    A base branch in ``queues`` refuses direct merges (HTTP 405, like a ruleset ``merge_queue`` rule); enqueueing
    checks the expected head and is the only way in. ``calls`` records every port call in order."""

    name = "queuehost"

    def __init__(self, queues: dict[str, MergeQueue] | None = None):
        self.queues = dict(queues or {})
        self.head = HEAD
        self.base = "main"
        self.entry: MergeQueueEntry | None = None
        self.merged = False
        self.removed_reason = ""
        self.calls: list[str] = []
        self.move_head_on_get = False  # a push lands between reading the PR and enqueueing
        self.pr_merged = False  # the PR is already merged (e.g. by the merge queue)
        self.reject_enqueue = False  # the host refuses every enqueue (e.g. the queue rule was removed)
        self._update_from = ""

    def parse_repo(self, ref):
        owner, _, name = ref.partition("/")
        return RepoRef("host.example", owner, name)

    def create_issue(self, ref, title, body="", labels=None):  # pragma: no cover - not used
        raise NotImplementedError

    def get_issue(self, ref, number):  # pragma: no cover - not used
        raise NotImplementedError

    def edit_issue(self, ref, number, **_kw):  # pragma: no cover - not used
        raise NotImplementedError

    def create_pr(self, ref, *, title, head, base, body=""):  # pragma: no cover - not used
        raise NotImplementedError

    def commit_files(self, *a, **kw):  # pragma: no cover - not used
        raise NotImplementedError

    def get_pr(self, ref, number):
        self.calls.append("get_pr")
        pr = PullRequest(
            number,
            "t",
            "",
            "closed" if self.pr_merged else "open",
            [],
            f"https://host.example/o/r/pull/{number}",
            "f",
            self.head,
            self.base,
            raw={"merged": self.pr_merged},
        )
        if self.move_head_on_get:
            self.head = MOVED
        return pr

    def merge_pr(self, ref, number, *, method="squash", sha=None):
        self.calls.append("merge_pr")
        if self.base in self.queues:
            raise http_error(405, "https://host.example/merge", "Method Not Allowed", body=QUEUE_REFUSAL)
        self.merged = True
        return PullRequest(number, "t", "", "closed", [], "https://host.example/m", "f", self.head, self.base)

    def update_branch(self, ref, number, *, expected_head_sha=None):
        self.calls.append("update_branch")
        self._update_from = expected_head_sha or self.head

    def commit_parents(self, ref, sha):
        return [self._update_from, "base"] if self._update_from and sha == self.head else []

    def merge_queue(self, ref, branch):
        self.calls.append("merge_queue")
        return self.queues.get(branch)

    def merge_queue_status(self, ref, number):
        self.calls.append("merge_queue_status")
        return MergeQueueStatus(entry=self.entry, merged=self.merged, removed_reason=self.removed_reason)

    def enqueue_pr(self, ref, number, *, expected_head_sha):
        self.calls.append(f"enqueue_pr:{expected_head_sha}")
        if self.reject_enqueue:
            raise EnqueueRejected("Pull request is not in a mergeable state")
        if expected_head_sha != self.head:
            raise EnqueueRejected("Head sha didn't match expected head sha")
        if self.entry is None:
            self.entry = MergeQueueEntry("QUEUED", position=2)
        return self.entry


SQUASH_QUEUE = {"main": MergeQueue(merge_method="squash", check_timeout_minutes=60)}


def _run(
    host: QueueHost,
    monkeypatch,
    step: dict | None = None,
    emitted: list[str] | None = None,
    ctx: dict | None = None,
) -> dict:
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.setattr(pr_merge, "get_provider", lambda repo: host)
    sink = emitted.append if emitted is not None else None
    return pr_merge._step_pr_merge(ctx or {"pr_number": "7"}, {"repo": REPO, **(step or {})}, sink)


# ---------------------------------------------------------------- no queue: the old direct merge


def test_no_queue_auto_reads_the_pr_once_then_merges_directly(monkeypatch):
    host = QueueHost()
    res = _run(host, monkeypatch)
    assert res["ok"] is True and "verdict" not in res
    assert host.calls == ["get_pr", "get_pr", "merge_pr"]  # pre-merge read, re-read just before merge


def test_auto_confirms_a_pr_the_queue_merged_without_the_merge_api(monkeypatch):
    """Seen live: after the queue merged the PR, GitHub answers a merge with 200 `merged: true`."""
    host = QueueHost(SQUASH_QUEUE)
    host.pr_merged = True
    res = _run(host, monkeypatch)
    assert res["ok"] is True and res["verdict"] == "merged" and "#7" in res["summary"]
    assert host.calls == ["get_pr"]


def test_auto_failed_pr_read_is_retried_then_merges_directly(monkeypatch):
    """A host error on the PR read is retried with backoff inside the merge wait; once the read succeeds the
    host with no merge queue merges directly."""
    host = QueueHost()
    original = host.get_pr
    remaining = {"fails": 1}

    def flaky(ref, number):
        if remaining["fails"]:
            remaining["fails"] -= 1
            raise HostingRefused(502, "bad gateway")
        return original(ref, number)

    host.get_pr = flaky
    monkeypatch.setattr(pr_merge, "_UPDATE_HOST_ERROR_BACKOFF_S", 0.01)
    assert _run(host, monkeypatch)["ok"] is True and host.merged


def test_no_queue_never_merges_directly(monkeypatch):
    host = QueueHost()
    assert _run(host, monkeypatch, {"queue": "never"})["ok"] is True
    # `queue: never` skips the queue check and its read, but the engine still reads the PR once to
    # wait for the head's required checks before merging (this host cannot report any: no wait).
    assert host.calls == ["get_pr", "get_pr", "merge_pr"]


def test_queue_on_another_branch_keeps_direct_merge(monkeypatch):
    """A queue known for `release` of the same repo does not turn a merge into `main` into an enqueue."""
    host = QueueHost({"release": MergeQueue("squash")})
    host.base = "release"
    assert _run(host, monkeypatch, {"queue": "always"})["verdict"] == "queued"
    host.base, host.entry = "main", None
    host.calls.clear()
    res = _run(host, monkeypatch)
    assert res["ok"] is True and "verdict" not in res
    assert host.calls == ["get_pr", "get_pr", "merge_pr"]


# ---------------------------------------------------------------- enqueue


def test_auto_enqueues_after_queue_refusal_with_head_oid(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)
    res = _run(host, monkeypatch)
    assert res["ok"] is True and res["verdict"] == "queued"
    assert "#7" in res["summary"] and "2" in res["summary"]
    # the PR read before the merge is reused: no second get_pr after the refusal
    assert host.calls == ["get_pr", "get_pr", "merge_pr", "merge_queue", "merge_queue_status", f"enqueue_pr:{HEAD}"]


def test_auto_refusal_after_checks_wait_enqueues_the_polled_head(monkeypatch):
    """The head moves during the pre-merge checks wait, then the direct merge is refused for the queue:
    `after_refusal` must enqueue the head the wait last polled, not the stale pre-wait read."""
    monkeypatch.setattr(pr_merge, "_UPDATE_CHECKS_POLL_INTERVAL_S", 0)

    class MovingHost(QueueHost):
        def __init__(self):
            super().__init__(SQUASH_QUEUE)
            self._heads = [HEAD, MOVED]
            self._checks = [
                RequiredChecks(head_sha=HEAD, missing=("test",)),
                RequiredChecks(head_sha=MOVED),
            ]

        def get_pr(self, ref, number):
            self.calls.append("get_pr")
            head = self._heads.pop(0) if len(self._heads) > 1 else self._heads[0]
            self.head = head
            return PullRequest(
                number,
                "t",
                "",
                "open",
                [],
                f"https://host.example/o/r/pull/{number}",
                "f",
                head,
                self.base,
                raw={"mergeable_state": "clean"},
            )

        def required_checks(self, ref, number):
            return self._checks.pop(0) if len(self._checks) > 1 else self._checks[0]

    host = MovingHost()
    res = _run(host, monkeypatch)
    assert res["ok"] is True and res["verdict"] == "queued"
    assert f"enqueue_pr:{MOVED}" in host.calls  # the polled head, not the pre-wait HEAD
    assert host.calls.count("get_pr") == 3  # queue-auto read, wait poll, and the pre-merge re-read


def test_auto_second_run_skips_the_merge_api_and_is_idempotent(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)
    _run(host, monkeypatch)
    host.calls.clear()
    res = _run(host, monkeypatch)
    assert res["ok"] is True and res["verdict"] == "queued"
    assert host.calls == ["get_pr", "merge_queue_status"]  # cached queue, already queued: no merge, no enqueue
    assert "QUEUED" in res["summary"]


def test_always_detects_first_and_never_calls_the_merge_api(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)
    res = _run(host, monkeypatch, {"queue": "always"})
    assert res["ok"] is True and res["verdict"] == "queued"
    assert "merge_pr" not in host.calls
    assert host.calls[-1] == f"enqueue_pr:{HEAD}"


def test_detection_is_cached_per_repo_and_branch(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)
    _run(host, monkeypatch, {"queue": "always"})
    _run(host, monkeypatch, {"queue": "always"})
    assert host.calls.count("merge_queue") == 1
    monkeypatch.setattr(pr_merge, "_QUEUE_CACHE_TTL_S", -1)  # expired: asked again
    pr_merge.clear_queue_cache()
    _run(host, monkeypatch, {"queue": "always"})
    _run(host, monkeypatch, {"queue": "always"})
    assert host.calls.count("merge_queue") == 3


def test_moved_head_is_refused(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)
    host.move_head_on_get = True
    res = _run(host, monkeypatch, {"queue": "always"})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "Head sha" in res["summary"]
    assert host.entry is None  # nothing queued


def test_push_after_the_reused_read_is_rejected_not_queued(monkeypatch):
    """`auto` reuses the PR it read before the merge; a push after that read is caught by the host's head check
    (`expectedHeadOid`), never queued."""
    host = QueueHost(SQUASH_QUEUE)
    host.move_head_on_get = True
    res = _run(host, monkeypatch)
    assert res["ok"] is False and res["failure_kind"] == "outcome" and "Head sha" in res["summary"]
    assert host.calls.count("get_pr") == 2 and host.entry is None


def test_already_merged_by_the_queue_is_confirmed(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)
    host.merged = True
    res = _run(host, monkeypatch, {"queue": "always"})
    assert res["ok"] is True and res["verdict"] == "merged"
    assert not any(c.startswith("enqueue_pr") for c in host.calls)


def test_removed_from_queue_fails_with_reason_and_is_not_requeued(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)
    host.removed_reason = "failed status checks"
    res = _run(host, monkeypatch, {"queue": "always"})
    assert res["ok"] is False and res["failure_kind"] == "outcome" and res["verdict"] == "removed"
    assert "failed status checks" in res["summary"] and "#7" in res["summary"]
    assert not any(c.startswith("enqueue_pr") for c in host.calls)


def test_method_conflict_and_update_branch_are_warnings(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)
    emitted: list[str] = []
    res = _run(host, monkeypatch, {"queue": "always", "method": "merge", "update_branch": True}, emitted)
    assert res["ok"] is True
    assert "update_branch" not in host.calls
    warnings = [line for line in emitted if line.lstrip().startswith("⚠")]
    assert len(warnings) == 2
    assert "'merge'" in res["summary"] and "'squash'" in res["summary"]


def test_auto_with_update_branch_enqueues_without_updating_the_branch(monkeypatch):
    """An update gives a queued PR a new head, and GitHub drops it from the queue: ask for the queue first."""
    host = QueueHost(SQUASH_QUEUE)
    res = _run(host, monkeypatch, {"update_branch": True})
    assert res["ok"] is True and res["verdict"] == "queued"
    assert "update_branch" not in host.calls and "merge_pr" not in host.calls
    assert host.calls == ["get_pr", "merge_queue", "merge_queue_status", f"enqueue_pr:{HEAD}"]


def test_auto_with_update_branch_and_no_queue_updates_then_merges(monkeypatch):
    host = QueueHost()
    monkeypatch.setattr(pr_merge, "_update_branch_if_behind", lambda *a: host.calls.append("update_branch") or "")
    res = _run(host, monkeypatch, {"update_branch": True})
    assert res["ok"] is True and "verdict" not in res and host.merged
    assert host.calls == ["get_pr", "merge_queue", "update_branch", "get_pr", "merge_pr"]


def test_auto_with_update_branch_on_a_host_without_queues_merges_directly(monkeypatch):
    host = QueueHost()
    host.merge_queue = lambda ref, branch: (_ for _ in ()).throw(HostingNotSupported("no merge trains"))
    monkeypatch.setattr(pr_merge, "_update_branch_if_behind", lambda *a: "")
    assert _run(host, monkeypatch, {"update_branch": True})["ok"] is True and host.merged


def test_stale_cached_queue_falls_back_to_the_direct_merge(monkeypatch):
    """The queue rule was removed after it was cached: GitHub rejects the enqueue; the direct merge decides."""
    host = QueueHost(SQUASH_QUEUE)
    _run(host, monkeypatch)  # detects and caches the queue
    host.queues, host.entry, host.reject_enqueue = {}, None, True
    host.calls.clear()
    res = _run(host, monkeypatch)
    assert res["ok"] is True and "verdict" not in res and host.merged
    assert host.calls[-1] == "merge_pr"
    assert not pr_merge._repo_has_known_queue(host, REPO)


def test_rejected_enqueue_into_a_cached_queue_that_still_exists_fails_without_merging(monkeypatch):
    """A rejection (moved head, missing approval) is the result: it never falls through to the refusal path, which
    would read the PR again and queue whatever head it has then."""
    host = QueueHost(SQUASH_QUEUE)
    _run(host, monkeypatch)  # detects and caches the queue
    host.entry, host.reject_enqueue = None, True
    host.calls.clear()
    res = _run(host, monkeypatch)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "not in a mergeable state" in res["summary"]
    assert "merge_pr" not in host.calls
    assert host.calls.count("merge_queue") == 1  # re-detected, bypassing the cache
    assert pr_merge._repo_has_known_queue(host, REPO)  # the queue stays known


def test_trigger_head_is_the_head_the_queue_gets(monkeypatch):
    """The run checked `pr_head_sha`; a push after the trigger is not queued in its place."""
    host = QueueHost(SQUASH_QUEUE)
    res = _run(host, monkeypatch, {"queue": "always"}, ctx={"pr_number": "7", "pr_head_sha": MOVED})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert MOVED[:12] in res["summary"] and HEAD[:12] in res["summary"]
    assert not any(c.startswith("enqueue_pr") for c in host.calls) and host.entry is None


def test_trigger_head_matching_the_pr_is_queued(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)
    res = _run(host, monkeypatch, {"queue": "always"}, ctx={"pr_number": "7", "pr_head_sha": HEAD})
    assert res["ok"] is True and res["verdict"] == "queued"
    assert host.calls[-1] == f"enqueue_pr:{HEAD}"


def test_own_checked_head_replaces_the_trigger_head(monkeypatch):
    """A `pr_review` fix round pushed MOVED and approved it: the queue gets MOVED, not "head moved"."""
    host = QueueHost(SQUASH_QUEUE)
    host.head = MOVED
    ctx = {"pr_number": "7", "pr_head_sha": HEAD, pr_merge.VERIFIED_HEAD_CTX: MOVED}
    res = _run(host, monkeypatch, {"queue": "always"}, ctx=ctx)
    assert res["ok"] is True and res["verdict"] == "queued"
    assert host.calls[-1] == f"enqueue_pr:{MOVED}"


def test_push_after_the_own_checked_head_is_not_queued(monkeypatch):
    """The recorded head binds like the trigger's: anyone else's later push is still refused."""
    host = QueueHost(SQUASH_QUEUE)
    host.head = "c" * 40
    ctx = {"pr_number": "7", "pr_head_sha": HEAD, pr_merge.VERIFIED_HEAD_CTX: MOVED}
    res = _run(host, monkeypatch, {"queue": "always"}, ctx=ctx)
    assert res["ok"] is False and res["failure_kind"] == "outcome" and MOVED[:12] in res["summary"]
    assert not any(c.startswith("enqueue_pr") for c in host.calls)


class BehindHost(QueueHost):
    """The PR is behind its base; update-branch gives it the head MOVED."""

    def compare(self, ref, base, head):
        return CompareResult(ahead_by=1, behind_by=1)

    def update_branch(self, ref, number, *, expected_head_sha=None):
        super().update_branch(ref, number, expected_head_sha=expected_head_sha)
        self.head = MOVED

    def get_pr(self, ref, number):
        return dataclasses.replace(super().get_pr(ref, number), mergeable=True)


def test_own_update_branch_head_is_queued_after_a_refusal(monkeypatch):
    """`auto` + `update_branch` with a stale "no queue" in the cache: the step updates the branch itself, the direct
    merge is refused (405), and the queue gets the head the update made, not "head moved"."""
    monkeypatch.setattr(pr_merge, "_UPDATE_POLL_INTERVAL_S", 0)
    host = BehindHost(SQUASH_QUEUE)
    pr_merge._remember_queue(host, REPO, "main", None)  # stale: the queue was added after this was cached
    res = _run(host, monkeypatch, {"update_branch": True}, ctx={"pr_number": "7", "pr_head_sha": HEAD})
    assert res["ok"] is True and res["verdict"] == "queued", res
    assert "update_branch" in host.calls and host.calls[-1] == f"enqueue_pr:{MOVED}"


def test_trigger_head_of_another_pr_is_not_applied(monkeypatch):
    """The step merges PR 7, the trigger was PR 8: its head says nothing about PR 7."""
    host = QueueHost(SQUASH_QUEUE)
    ctx = {"pr_number": "8", "pr_head_sha": MOVED}
    res = _run(host, monkeypatch, {"queue": "always", "pr": "7"}, ctx=ctx)
    assert res["ok"] is True and res["verdict"] == "queued"


def test_enqueue_rejected_without_a_cached_queue_is_an_outcome_failure(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)
    host.reject_enqueue = True
    res = _run(host, monkeypatch)
    assert res["ok"] is False and res["failure_kind"] == "outcome"


def test_matching_method_is_no_warning(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)
    emitted: list[str] = []
    _run(host, monkeypatch, {"queue": "always", "method": "squash"}, emitted)
    assert not any(line.lstrip().startswith("⚠") for line in emitted)


# ---------------------------------------------------------------- modes and errors


def test_never_with_queue_is_a_clear_environment_error(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)
    res = _run(host, monkeypatch, {"queue": "never"})
    assert res["ok"] is False and res["failure_kind"] == "environment"
    assert "queue: never" in res["summary"] and "405" not in res["summary"]
    assert host.entry is None


def test_always_without_queue_merges_nothing(monkeypatch):
    host = QueueHost()
    res = _run(host, monkeypatch, {"queue": "always"})
    assert res["ok"] is False and res["failure_kind"] == "environment"
    assert "main" in res["summary"]
    assert "merge_pr" not in host.calls and not host.merged


def test_invalid_queue_mode(monkeypatch):
    res = _run(QueueHost(), monkeypatch, {"queue": "sometimes"})
    assert res["ok"] is False and res["failure_kind"] == "environment" and "sometimes" in res["summary"]


def test_enqueue_host_error_is_classified(monkeypatch):
    host = QueueHost(SQUASH_QUEUE)

    def boom(ref, number, *, expected_head_sha):
        raise http_error(502, "https://host.example/graphql", "Bad Gateway")

    host.enqueue_pr = boom  # type: ignore[method-assign]
    res = _run(host, monkeypatch, {"queue": "always"})
    assert res["ok"] is False and res["failure_kind"] == "transient"


def test_other_405_stays_the_old_refusal(monkeypatch):
    host = QueueHost()

    def refuse(ref, number, *, method="squash", sha=None):
        host.calls.append("merge_pr")
        raise http_error(405, "u", "Method Not Allowed", body=b'{"message": "Pull Request is not mergeable"}')

    host.merge_pr = refuse  # type: ignore[method-assign]
    res = _run(host, monkeypatch)
    assert res["ok"] is False and res["failure_kind"] == "outcome" and "HTTP 405" in res["summary"]
    assert host.calls == ["get_pr", "get_pr", "merge_pr"]


# ---------------------------------------------------------------- GitLab: no merge trains


def test_gitlab_reports_merge_queue_unsupported():
    gl = GitLabProvider(host="gitlab.example")
    for call in (
        lambda: gl.merge_queue(REPO, "main"),
        lambda: gl.merge_queue_status(REPO, 1),
        lambda: gl.enqueue_pr(REPO, 1, expected_head_sha=HEAD),
    ):
        with pytest.raises(HostingNotSupported, match="merge trains"):
            call()


def test_always_on_gitlab_fails_clearly_without_merging(monkeypatch):
    gl = GitLabProvider(host="gitlab.example")
    merged: list[int] = []
    monkeypatch.setattr(
        gl, "get_pr", lambda ref, n: PullRequest(n, "t", "", "opened", [], "u", "f", HEAD, "main"), raising=False
    )
    monkeypatch.setattr(gl, "merge_pr", lambda *a, **kw: merged.append(1), raising=False)
    monkeypatch.setattr(pr_merge, "get_provider", lambda repo: gl)
    res = pr_merge._step_pr_merge({"pr_number": "4"}, {"repo": REPO, "queue": "always"})
    assert res["ok"] is False and res["failure_kind"] == "environment"
    assert "merge trains" in res["summary"]
    assert merged == []


# ---------------------------------------------------------------- GitHub adapter (stubbed REST + GraphQL)

# `Repository.mergeQueue(branch:)` of a branch with a queue (a ruleset rule or classic branch protection alike).
QUEUE = {"configuration": {"mergeMethod": "SQUASH", "checkResponseTimeout": 60}}
# `GET /repos/{o}/{r}/rules/branches/main` without a `merge_queue` rule: what the rules API shows for a queue that
# classic branch protection requires.
RULES_WITHOUT_QUEUE = [{"type": "deletion", "parameters": None}, {"type": "required_signatures", "parameters": None}]
_NO_QUEUE = object()


def _status(entry=None, merged=False, last=None, nodes=None) -> dict:
    nodes = nodes if nodes is not None else [last] if last else []
    pr = {"merged": merged, "mergeQueueEntry": entry, "timelineItems": {"nodes": nodes}}
    return {"data": {"repository": {"pullRequest": pr}}}


class FakeGitHub:
    """`gitops._gh_api` stub: REST by path, GraphQL by the operation in the query."""

    def __init__(self, *, queue=QUEUE, status=None, enqueue=None, merge_exc=None):
        self.queue = None if queue is _NO_QUEUE else queue
        self.status = status or _status()
        self.enqueue = enqueue or {
            "data": {"enqueuePullRequest": {"mergeQueueEntry": {"state": "QUEUED", "position": 1}}}
        }
        self.merge_exc = merge_exc
        self.calls: list[tuple[str, str, dict | None]] = []

    def __call__(self, method, url, token, payload=None, accept=None):
        path = url.removeprefix("https://api.github.com")
        self.calls.append((method, path, payload))
        if path == "/graphql":
            query = (payload or {}).get("query", "")
            if "enqueuePullRequest" in query:
                return self.enqueue
            if "mergeQueue(branch" in query:
                return {"data": {"repository": {"mergeQueue": self.queue}}}
            if "mergeQueueEntry" in query:
                return self.status
            return {"data": {"repository": {"pullRequest": {"id": "PR_node"}}}}
        if "/rules/branches/" in path:
            return RULES_WITHOUT_QUEUE
        if path.endswith("/merge"):
            if self.merge_exc:
                raise self.merge_exc
            return {"merged": True}
        return {
            "number": 7,
            "state": "open",
            "html_url": "https://github.com/o/r/pull/7",
            "head": {"sha": HEAD},
            "base": {"ref": "main"},
        }

    def graphql(self) -> list[dict]:
        return [p for m, path, p in self.calls if path == "/graphql" and p is not None]


@pytest.fixture
def github(monkeypatch):
    def make(**kw) -> FakeGitHub:
        fake = FakeGitHub(**kw)
        monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
        monkeypatch.setattr(gitops, "_gh_api", fake)
        return fake

    return make


def test_github_merge_queue_from_graphql(github):
    fake = github()
    assert GitHubProvider().merge_queue(REPO, "release/1") == MergeQueue(
        merge_method="squash", check_timeout_minutes=60
    )
    (query,) = fake.graphql()
    assert query["variables"] == {"owner": "o", "name": "r", "branch": "release/1"}


def test_github_merge_queue_required_by_classic_branch_protection(github):
    """The rules API lists no `merge_queue` rule for a queue that classic branch protection requires; GraphQL
    `Repository.mergeQueue` reports it all the same, so the queue is detected and the rules API is not asked."""
    fake = github()
    assert GitHubProvider().merge_queue(REPO, "main") is not None
    assert not any("/rules/branches/" in path for _m, path, _p in fake.calls)


def test_github_no_merge_queue(github):
    github(queue=_NO_QUEUE)
    assert GitHubProvider().merge_queue(REPO, "main") is None


def test_github_merge_queue_graphql_error_is_a_host_error(monkeypatch):
    """GitHub answers GraphQL errors with 200: they must not read as "no queue" (that would merge directly)."""
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(
        gitops, "_gh_api", lambda *a, **k: {"errors": [{"message": "Resource not accessible by integration"}]}
    )
    with pytest.raises(HostingError, match="not accessible"):
        GitHubProvider().merge_queue(REPO, "main")


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (
            _status(entry={"state": "AWAITING_CHECKS", "position": 3}),
            MergeQueueStatus(entry=MergeQueueEntry("AWAITING_CHECKS", 3)),
        ),
        (
            _status(entry={"state": "AWAITING_CHECKS", "position": 3, "headCommit": {"oid": HEAD}}),
            MergeQueueStatus(entry=MergeQueueEntry("AWAITING_CHECKS", 3, HEAD)),
        ),
        (
            _status(merged=True, last={"__typename": "RemovedFromMergeQueueEvent", "reason": "merged"}),
            MergeQueueStatus(merged=True),
        ),
        (
            _status(
                last={"__typename": "RemovedFromMergeQueueEvent", "reason": "failed status checks", "createdAt": "T"}
            ),
            MergeQueueStatus(removed_reason="failed status checks"),
        ),
        (
            _status(last={"__typename": "RemovedFromMergeQueueEvent", "reason": None}),
            MergeQueueStatus(removed_reason="no reason given"),
        ),
        (_status(last={"__typename": "PullRequestCommit"}), MergeQueueStatus()),  # a push after the removal
        (_status(last={"__typename": "AddedToMergeQueueEvent"}), MergeQueueStatus()),
    ],
)
def test_github_merge_queue_status(github, status, expected):
    fake = github(status=status)
    assert GitHubProvider().merge_queue_status(REPO, 7) == expected
    (query,) = fake.graphql()
    assert query["variables"] == {"owner": "o", "name": "r", "number": 7}
    assert "REMOVED_FROM_MERGE_QUEUE_EVENT" in query["query"] and "PULL_REQUEST_COMMIT" in query["query"]
    assert "headCommit { oid }" in query["query"]


def _event(kind: str, reason: str | None = None) -> dict:
    return {"__typename": kind, "reason": reason} if reason is not None else {"__typename": kind}


_ADDED, _COMMIT, _PUSH = "AddedToMergeQueueEvent", "PullRequestCommit", "HeadRefForcePushedEvent"
_REMOVED = "RemovedFromMergeQueueEvent"


@pytest.mark.parametrize(
    ("nodes", "reason"),
    [
        ([_event(_COMMIT), _event(_ADDED), _event(_REMOVED, "failed status checks")], "failed status checks"),
        ([_event(_ADDED), _event(_REMOVED, "failed status checks")], "failed status checks"),
        ([_event(_REMOVED, "failed status checks")], "failed status checks"),  # addition beyond the window
        ([_event(_ADDED), _event(_COMMIT), _event(_REMOVED, "failed status checks")], ""),  # the push dequeued it
        ([_event(_ADDED), _event(_PUSH), _event(_REMOVED, "failed status checks")], ""),
        ([_event(_ADDED), _event(_REMOVED, "failed status checks"), _event(_COMMIT)], ""),
        ([_event(_ADDED), _event(_COMMIT), _event(_ADDED), _event(_REMOVED, "x")], "x"),  # queued again, removed again
    ],
)
def test_github_removal_counts_only_for_the_head_that_was_queued(github, nodes, reason):
    github(status=_status(nodes=nodes))
    assert GitHubProvider().merge_queue_status(REPO, 7).removed_reason == reason


def test_github_enqueue_sends_expected_head_oid(github):
    fake = github()
    assert GitHubProvider().enqueue_pr(REPO, 7, expected_head_sha=HEAD) == MergeQueueEntry("QUEUED", 1)
    lookup, mutation = fake.graphql()
    assert lookup["variables"]["number"] == 7
    assert mutation["query"].lstrip().startswith("mutation")
    assert "expectedHeadOid: $head" in mutation["query"] and "jump" not in mutation["query"]
    assert mutation["variables"] == {"id": "PR_node", "head": HEAD}


def test_github_enqueue_graphql_error_is_rejected(github):
    github(
        enqueue={
            "data": {"enqueuePullRequest": None},
            "errors": [{"message": "Head sha didn't match expected head sha"}],
        }
    )
    with pytest.raises(EnqueueRejected, match="Head sha"):
        GitHubProvider().enqueue_pr(REPO, 7, expected_head_sha=HEAD)


def test_github_step_end_to_end_auto(github):
    """auto on GitHub: the 405 ruleset refusal → rules API → status → enqueue; the second run only checks."""
    fake = github(merge_exc=http_error(405, "https://api.github.com/x", "Method Not Allowed", body=QUEUE_REFUSAL))
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": REPO, "method": "squash"})
    assert res["ok"] is True and res["verdict"] == "queued"
    assert [json.dumps(p["variables"], sort_keys=True) for p in fake.graphql()][-1] == json.dumps(
        {"head": HEAD, "id": "PR_node"}, sort_keys=True
    )
    fake.calls.clear()
    fake.status = _status(entry={"state": "QUEUED", "position": 1})
    res = pr_merge._step_pr_merge({"pr_number": "7"}, {"repo": REPO})
    assert res["ok"] is True and res["verdict"] == "queued"
    assert not any(path.endswith("/merge") for _, path, _ in fake.calls)
    assert not any("enqueuePullRequest" in p.get("query", "") for p in fake.graphql())


# ---------------------------------------------------------------- breaking markers before queueing (issue #995)


class BreakingQueueHost(QueueHost):
    """QueueHost with PR titles/bodies and breaking-marker support for the pre-queue check."""

    def __init__(self, *, title="fix: x", body="", commits=None, edit_failure=None):
        super().__init__(SQUASH_QUEUE)
        self.title = title
        self.body = body
        self.commits = list(commits or [])
        self.edit_failure = edit_failure
        self.edits: list[dict[str, object]] = []
        self.commit_reads = 0

    def get_pr(self, ref, number):
        pr = super().get_pr(ref, number)
        return dataclasses.replace(pr, title=self.title, body=self.body)

    def pr_commits(self, ref, number):
        self.commit_reads += 1
        return self.commits

    def edit_pr(self, ref, number, *, title=None, body=None, **kw):
        self.calls.append("edit_pr")
        if self.edit_failure is not None:
            raise self.edit_failure
        self.edits.append({"title": title, "body": body})
        if title is not None:
            self.title = title


def _breaking(sha: str, message: str) -> Commit:
    return Commit(sha=sha, message=message, parents=[], committed_at="")


def test_queue_fail_mismatch_is_an_outcome_and_enqueues_nothing(monkeypatch):
    host = BreakingQueueHost(commits=[_breaking("1" * 12, "feat!: drop")])
    emitted: list[str] = []
    res = _run(host, monkeypatch, {"queue": "always", "breaking_mismatch": "fail"}, emitted)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "1" * 12 in res["summary"] and "feat!: drop" in res["summary"]
    assert not any(c.startswith("enqueue_pr") for c in host.calls) and host.entry is None
    assert "1" * 12 in res["output"] and "PR text marks a breaking change: no" in res["output"]
    assert any("breaking commits found" in line for line in emitted)


@pytest.mark.parametrize("setting", [{}, {"breaking_mismatch": "host"}, {"breaking_mismatch": "pr"}])
def test_queue_host_and_pr_mode_enqueue_unchanged_and_log_ignored_commits(monkeypatch, setting):
    host = BreakingQueueHost(commits=[_breaking("1" * 12, "feat!: drop")])
    emitted: list[str] = []
    res = _run(host, monkeypatch, {"queue": "always", **setting}, emitted)
    assert res["ok"] is True and res["verdict"] == "queued"
    assert host.head == HEAD and host.title == "fix: x" and host.edits == []
    assert "1" * 12 in res["output"] and "feat!: drop" in res["output"]
    assert any("ignored" in line for line in emitted)
    assert any(c.startswith("enqueue_pr") for c in host.calls)


@pytest.mark.parametrize(
    ("title", "expected"),
    [("fix: x", "fix!: x"), ("feat(api): x", "feat(api)!: x")],
)
def test_queue_commits_mode_edits_conventional_title_and_logs_missing_body(monkeypatch, title, expected):
    host = BreakingQueueHost(title=title, commits=[_breaking("1" * 12, "feat!: drop")])
    emitted: list[str] = []
    res = _run(host, monkeypatch, {"queue": "always", "breaking_mismatch": "commits"}, emitted)
    assert res["ok"] is True and res["verdict"] == "queued"
    assert host.title == expected
    assert host.edits == [{"title": expected, "body": None}]
    assert any("body" in line and "footers" in line for line in emitted)
    assert host.calls[-1] == f"enqueue_pr:{HEAD}"


def test_queue_commits_mode_leaves_nonconventional_title_and_logs(monkeypatch):
    host = BreakingQueueHost(title="Update docs", commits=[_breaking("1" * 12, "fix!: api")])
    emitted: list[str] = []
    res = _run(host, monkeypatch, {"queue": "always", "breaking_mismatch": "commits"}, emitted)
    assert res["ok"] is True and res["verdict"] == "queued"
    assert host.title == "Update docs" and host.edits == []
    assert any("not a Conventional" in line for line in emitted)
    assert any("body" in line and "footers" in line for line in emitted)
    assert host.calls[-1] == f"enqueue_pr:{HEAD}"


def test_queue_ask_pauses_without_enqueueing_and_resume_rechecks_reread_pr(monkeypatch):
    host = BreakingQueueHost(title="fix: x", commits=[_breaking("1" * 12, "feat!: drop")])
    emitted: list[str] = []
    ctx: dict = {"pr_number": "7"}
    step = {"queue": "always", "breaking_mismatch": "ask"}
    paused = _run(host, monkeypatch, step, emitted, ctx)
    assert paused["ok"] is True and paused["needs_approval"] is True
    assert not any(c.startswith("enqueue_pr") for c in host.calls) and host.entry is None
    what = paused["approval"]["what"]
    assert "1" * 12 in what and "feat!: drop" in what and "fix: x" in what
    assert paused["approval"]["pr_title"] == "fix: x"
    assert "PR text marks a breaking change: no" in paused["output"]

    host.title = "fix!: x"  # the human corrects the PR while paused
    host.calls.clear()
    resumed = _run(host, monkeypatch, step, emitted, ctx)
    assert resumed["ok"] is True and resumed["verdict"] == "queued"
    assert host.calls.count("get_pr") == 1
    assert host.commit_reads == 2
    assert host.edits == [] and host.calls[-1] == f"enqueue_pr:{HEAD}"
    assert "PR text marks a breaking change: yes" in resumed["output"]


def test_queue_ask_resume_approved_as_is_enqueues_with_note(monkeypatch):
    host = BreakingQueueHost(commits=[_breaking("1" * 12, "feat!: drop")])
    ctx: dict = {"pr_number": "7"}
    step = {"queue": "always", "breaking_mismatch": "ask"}
    assert _run(host, monkeypatch, step, ctx=ctx)["needs_approval"] is True
    ctx["decision_note"] = "ok"
    resumed = _run(host, monkeypatch, step, ctx=ctx)
    assert resumed["ok"] is True and resumed["verdict"] == "queued"
    assert "approved as-is: ok" in resumed["summary"]
    assert host.calls[-1] == f"enqueue_pr:{HEAD}"


def test_queue_agreement_enqueues_and_lists_check(monkeypatch):
    host = BreakingQueueHost(title="feat!: x", commits=[_breaking("1" * 12, "feat!: drop")])
    emitted: list[str] = []
    res = _run(host, monkeypatch, {"queue": "always"}, emitted)
    assert res["ok"] is True and res["verdict"] == "queued"
    assert host.edits == [] and host.calls[-1] == f"enqueue_pr:{HEAD}"
    assert "PR text marks a breaking change: yes" in res["output"]
    assert "1" * 12 in res["output"] and "feat!: drop" in res["output"]
    assert any("PR text marks a breaking change: yes" in line for line in emitted)


def test_already_queued_and_merged_skip_the_breaking_check_and_title_edit(monkeypatch):
    host = BreakingQueueHost(commits=[_breaking("1" * 12, "feat!: drop")])
    host.entry = MergeQueueEntry("QUEUED", position=1)
    queued = _run(host, monkeypatch, {"queue": "always", "breaking_mismatch": "commits"})
    assert queued["ok"] is True and queued["verdict"] == "queued"
    assert host.commit_reads == 0 and host.edits == []

    host.entry = None
    host.merged = True
    merged = _run(host, monkeypatch, {"queue": "always", "breaking_mismatch": "commits"})
    assert merged["ok"] is True and merged["verdict"] == "merged"
    assert host.commit_reads == 0 and host.edits == []


def test_queue_title_edit_failure_stops_as_outcome_before_enqueue(monkeypatch):
    host = BreakingQueueHost(
        commits=[_breaking("1" * 12, "feat!: drop")],
        edit_failure=HostingRefused(500, "edit failed"),
    )
    emitted: list[str] = []
    res = _run(host, monkeypatch, {"queue": "always", "breaking_mismatch": "commits"}, emitted)
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert "edit failed" in res["summary"]
    assert not any(c.startswith("enqueue_pr") for c in host.calls) and host.entry is None
    assert "1" * 12 in res["output"] and any("could not update" in line for line in emitted)


def test_auto_refusal_path_runs_pre_queue_breaking_check(monkeypatch):
    host = BreakingQueueHost(commits=[_breaking("1" * 12, "feat!: drop")])
    res = _run(host, monkeypatch, {"breaking_mismatch": "fail"})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert not any(c.startswith("enqueue_pr") for c in host.calls)
    assert host.entry is None
