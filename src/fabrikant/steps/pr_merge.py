"""Step: pr_merge — merge a PR (developer token, default squash).

Dual-identity pipeline (ADR 0010): the app (developer) merges after the
reviewer approval. Branch protection ("require 1 review") is thus the
hard merge gate, which GitHub itself enforces.

Step def:
    type: pr_merge
    repo: owner/name
    pr: {pr_number}        # optional; default: ctx variable pr_number (pr step)
    method: squash         # squash | merge | rebase (default: squash)
    update_branch: false   # true: bring the PR branch up to the base before merging (default false)
    update_branch_checks_timeout: 1800  # s to wait for required checks on the updated head (0 = don't wait)

`update_branch`: if the PR branch falls behind the base (e.g. while a human_gate waits),
the step calls `PUT /pulls/{n}/update-branch` (with `expected_head_sha`), waits a bounded time until
GitHub reports the new head and mergeability, and then merges. The update creates a new head, which
invalidates the checks a `wait-ci` gate passed on the old head: the step therefore also waits (bounded by
`update_branch_checks_timeout`, default 1800 s, `0` disables) while the host still reports the new head
blocked by pending required checks (`mergeable_state` `blocked`/`unknown`), so the merge API does not
answer HTTP 405 on a PR that is green seconds later. When the wait runs out it merges anyway and the
host's answer decides. A real conflict (HTTP 422
or `mergeable: false`) makes the step red (`outcome`) with a message including the PR — a human resolves
it, there is no automatic routing. Trade-off: the resulting update-merge commit
is **not** linted/tested again locally, but the host's required checks on the new head have passed;
the base's branch protection remains the gate.
On a host without update-branch (GitLab, ADR 0062) the step merges without it: the host merges the target in
itself, and a conflict makes it refuse the merge (`outcome`).

`queue: auto | always | never` (default `auto`): merge queues (issue #399). When the base branch requires a merge
queue, the step adds the PR to the queue (`enqueue_pr`, bound to the head it read) instead of merging, and passes with
the verdict `queued`: GitHub merges it once the queue's checks pass. For the trigger's own PR the queued head must
be the trigger's `pr_head_sha` (the commit earlier steps checked), or a head the run pushed itself and checked again
(an approving `pr_review` fix round, the step's own update-branch); anyone else's push after the trigger is not
queued. The step never waits for the queue (up to its
check timeout, an hour on a busy repo) — a later run on the PR confirms (`merged`) or reports the removal
(`removed`, with GitHub's reason, as an `outcome` failure). A head the queue removed is not queued again: the next
push or update-branch gives a new head, which is. With a queue, `update_branch` is skipped (the queue tests the PR
merged with the latest base) and the queue's merge method applies (a different `method` is a warning).

- `auto`: read the PR once (an already merged PR — merged by the queue — is confirmed as `merged`), then merge
  directly as before; GitHub's merge-queue refusal (HTTP 405) is the signal: the step confirms the queue
  (`Provider.merge_queue`; GitHub: GraphQL `Repository.mergeQueue`, which sees ruleset and classic branch-protection
  queues alike), remembers it per repo and branch for `_QUEUE_CACHE_TTL_S` in this process, and enqueues — later merges
  into that branch from the same process enqueue at once. With `update_branch` the step also asks for the queue first
  (one request per repo and branch per `_QUEUE_CACHE_TTL_S`), because updating a queued PR would drop it from the queue.
- `always`: detect the queue first (cached) and enqueue; no queue, or a host without merge queues
  (GitLab: merge trains are not supported), is an `environment` failure, never a direct merge.
- `never`: merge directly; a merge-queue refusal is an `environment` failure that says so.
"""

from __future__ import annotations

import contextlib
import threading
import time
import urllib.error
from collections.abc import Callable

from ..context import _substitute
from ..failures import ConfigError, Failure, classify_http, failed
from ..hosting import HostingNotSupported, Provider, get_provider
from ..hosting.base import EnqueueRejected, HostingError, HostingRefused, MergeQueue, PullRequest
from ..i18n import t
from ..runmodel import FailureKind

_MERGE_METHODS = ("squash", "merge", "rebase")
_MERGE_REFUSED_STATUSES = frozenset({405, 409})  # GitHub: not mergeable or conflict/head changed
_UPDATE_CONFLICT_STATUS = 422  # update-branch: merge conflict or stale expected_head_sha
_UPDATE_WAIT_TIMEOUT_S = 120  # GitHub recomputes head/mergeability asynchronously after update-branch
_UPDATE_POLL_INTERVAL_S = 3
_UPDATE_CHECKS_WAIT_TIMEOUT_S = 1800  # required checks on the new head (CI duration; step-overridable)
_UPDATE_CHECKS_POLL_INTERVAL_S = 15  # checks take minutes; polling every few seconds only burns API quota

QUEUE_AUTO, QUEUE_ALWAYS, QUEUE_NEVER = "auto", "always", "never"
_QUEUE_MODES = (QUEUE_AUTO, QUEUE_ALWAYS, QUEUE_NEVER)
_QUEUE_CACHE_TTL_S = 600  # a ruleset change takes effect within this time
_QUEUE_REFUSAL_STATUS = 405  # GitHub: "Changes must be made through the merge queue" (a ruleset violation)
_QUEUE_REFUSAL_TEXT = "merge queue"
# Step verdicts on the merge-queue path (run record, UI badge, run search); the direct merge reports none.
VERDICT_QUEUED, VERDICT_MERGED, VERDICT_REMOVED = "queued", "merged", "removed"
# Context variable: a head of the trigger's PR that this run pushed itself and then checked (a `pr_review` fix round
# it approved). The merge queue accepts it in place of the trigger's `pr_head_sha` (see `_trigger_head`).
VERIFIED_HEAD_CTX = "pr_verified_head_sha"
_MERGEABLE_STATE_DIRTY = "dirty"  # GitHub's `mergeable_state` for a branch that conflicts with its base
# GitHub's `mergeable_state` while required checks/approvals on the head are still outstanding
# ("blocked") or mergeability is still being computed ("unknown"): the merge API would refuse (HTTP 405).
_MERGEABLE_STATES_PENDING = frozenset({"blocked", "unknown"})

Emit = Callable[[str], None]

# Merge queue per (provider, repo, branch): (expiry on the monotonic clock, queue or None = merges go directly).
_queue_cache: dict[tuple[str, str, str], tuple[float, MergeQueue | None]] = {}
_queue_cache_lock = threading.Lock()


class _StaleQueue(Exception):
    """An enqueue into a cached (possibly outdated) merge queue was rejected; ``detail`` is the host's message."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class _UpdateBranchError(Exception):
    """update-branch failed; ``failure`` is the finished step result."""

    def __init__(self, failure: dict):
        super().__init__(failure.get("summary", ""))
        self.failure = failure


def conflicts_with_base(pr: PullRequest) -> bool:
    """Whether the host reports a merge conflict with the base (``update-branch`` cannot resolve it: HTTP 422).

    Needs a full PR read (``get_pr``): list responses often lack ``mergeable``/``mergeable_state``."""
    return pr.mergeable is False or pr.raw.get("mergeable_state") == _MERGEABLE_STATE_DIRTY


def _conflict(repo: str, pr_number: int, why: str) -> dict:
    return failed(
        t("steps.pr_merge.pr_merge_pr_has_a", pr_number=pr_number, repo=repo, why=why),
        FailureKind.OUTCOME,
    )


def wait_for_updated_pr(provider: Provider, repo: str, pr_number: int, old_sha: str) -> PullRequest | None:
    """Polls the PR after ``update-branch`` (GitHub moves the branch asynchronously) until the host reports a head
    other than ``old_sha`` with computed mergeability; returns that PR, or ``None`` after ``_UPDATE_WAIT_TIMEOUT_S``."""
    deadline = time.monotonic() + _UPDATE_WAIT_TIMEOUT_S
    while True:
        pr = provider.get_pr(repo, pr_number)
        if pr.head_sha and pr.head_sha != old_sha and pr.mergeable is not None:
            return pr
        if time.monotonic() >= deadline:
            return None
        time.sleep(_UPDATE_POLL_INTERVAL_S)


def _checks_pending(pr: PullRequest) -> bool:
    """Whether the host still blocks ``pr`` on outstanding required checks for its head.

    Reads GitHub's ``mergeable_state`` (``blocked`` = required checks/approvals outstanding,
    ``unknown`` = still computing). A host that reports no ``mergeable_state`` is never pending here:
    the old behaviour (merge at once, the host decides) stands."""
    return pr.raw.get("mergeable_state") in _MERGEABLE_STATES_PENDING


def _wait_for_updated_head(
    provider: Provider, repo: str, pr_number: int, old_sha: str, checks_timeout_s: int = _UPDATE_CHECKS_WAIT_TIMEOUT_S
) -> str:
    """Polls the PR until the host reports a new head with computed mergeability; returns the new head.

    The new head invalidates the checks passed on the old one, so the wait then also polls (up to
    ``checks_timeout_s``) while the host reports the new head blocked by pending required checks;
    on timeout it returns the head anyway and the merge API decides. Conflict (``mergeable: false``)
    → :class:`_UpdateBranchError`; head timeout → transient."""
    pr = wait_for_updated_pr(provider, repo, pr_number, old_sha)
    if pr is None:
        raise _UpdateBranchError(
            failed(
                t("steps.pr_merge.pr_merge_after_update_branch", pr_number=pr_number, v2=_UPDATE_WAIT_TIMEOUT_S),
                FailureKind.TRANSIENT,
            )
        )
    if pr.mergeable is False:
        raise _UpdateBranchError(_conflict(repo, pr_number, t("steps.pr_merge.not_mergeable_after_update_branch")))
    deadline = time.monotonic() + checks_timeout_s
    while _checks_pending(pr):
        if time.monotonic() >= deadline:
            break
        time.sleep(_UPDATE_CHECKS_POLL_INTERVAL_S)
        pr = provider.get_pr(repo, pr_number)
        if pr.mergeable is False:
            raise _UpdateBranchError(_conflict(repo, pr_number, t("steps.pr_merge.not_mergeable_after_update_branch")))
    return pr.head_sha


def _update_branch_if_behind(
    provider: Provider, repo: str, pr_number: int, checks_timeout_s: int = _UPDATE_CHECKS_WAIT_TIMEOUT_S
) -> str:
    """Bring the PR branch up to the base if it is behind. Returns the new head ("" = unchanged).

    Conflict/timeout → :class:`_UpdateBranchError`."""
    pr = provider.get_pr(repo, pr_number)
    head = pr.head_sha
    if conflicts_with_base(pr):
        raise _UpdateBranchError(_conflict(repo, pr_number, "conflict before update-branch"))
    base_ref = pr.base_ref
    if not (head and base_ref):
        return ""
    cmp = provider.compare(repo, base_ref, head)
    if not cmp.behind_by:
        return ""
    try:
        provider.update_branch(repo, pr_number, expected_head_sha=head)
    except urllib.error.HTTPError as e:
        if e.code == _UPDATE_CONFLICT_STATUS:
            raise _UpdateBranchError(_conflict(repo, pr_number, "update-branch rejected (HTTP 422)")) from e
        raise
    return _wait_for_updated_head(provider, repo, pr_number, head, checks_timeout_s)


def _step_pr_merge(ctx: dict, step: dict, emit: Emit | None = None) -> dict:
    repo = str(step.get("repo") or "").strip()
    if not repo:
        raise ConfigError(t("steps.pr_merge.pr_merge_repo_owner_name"))
    method = str(step.get("method") or "squash").strip().lower()
    if method not in _MERGE_METHODS:
        return failed(
            t("steps.pr_merge.pr_merge_method_invalid_allowed", method=method, v2=", ".join(_MERGE_METHODS)),
            FailureKind.ENVIRONMENT,
        )
    queue_mode = str(step.get("queue") or QUEUE_AUTO).strip().lower()
    if queue_mode not in _QUEUE_MODES:
        return failed(
            t("steps.pr_merge.queue_invalid", mode=queue_mode, allowed=", ".join(_QUEUE_MODES)),
            FailureKind.ENVIRONMENT,
        )
    provider = get_provider(repo)
    raw = _substitute(str(step.get("pr") or ""), ctx).strip() or str(ctx.get("pr_number") or "").strip()
    if not raw.isdigit():
        # Mostly comes from the context (e.g. no PR created beforehand) — no environment error.
        return failed(t("steps.pr_merge.pr_merge_pr_number_cannot", raw=raw), FailureKind.UNKNOWN)
    pr_number = int(raw)
    merge = _QueueMerge(provider, repo, pr_number, step, emit or (lambda _line: None), _trigger_head(ctx, pr_number))
    if queue_mode == QUEUE_ALWAYS:
        return merge.required()
    if queue_mode == QUEUE_AUTO:
        settled = merge.before_direct_merge()
        if settled is not None:
            return settled
    return _merge_directly(provider, repo, pr_number, step, method, queue_mode, merge)


def _merge_directly(
    provider: Provider, repo: str, pr_number: int, step: dict, method: str, queue_mode: str, merge: _QueueMerge
) -> dict:
    """The direct merge (the behaviour without a merge queue); a merge-queue refusal hands over to the queue."""
    sha: str | None = None
    note = ""
    if step.get("update_branch"):
        checks_timeout = step.get("update_branch_checks_timeout")
        if checks_timeout is None:
            checks_timeout_s = _UPDATE_CHECKS_WAIT_TIMEOUT_S
        else:
            try:
                checks_timeout_s = max(0, int(checks_timeout))
            except (TypeError, ValueError):
                return failed(
                    f"pr_merge: update_branch_checks_timeout {checks_timeout!r} invalid (seconds >= 0)",
                    FailureKind.ENVIRONMENT,
                )
        try:
            # merge only the freshly updated head
            sha = _update_branch_if_behind(provider, repo, pr_number, checks_timeout_s) or None
            if sha:
                merge.accept_own_head(sha)
        except HostingNotSupported:
            note = t("steps.pr_merge.no_update_branch")
        except _UpdateBranchError as e:
            return e.failure
        except HostingRefused as e:
            # the adapter translated a rejected credential into the port error (ADR 0076)
            return failed(f"pr_merge: update-branch failed (HTTP {e.status})", FailureKind.ENVIRONMENT)
        except urllib.error.HTTPError as e:
            return failed(f"pr_merge: update-branch failed (HTTP {e.code})", classify_http(e.code, e.headers))
    try:
        res = provider.merge_pr(repo, pr_number, method=method, sha=sha)
    except HostingRefused as e:
        # the adapter translated a rejected credential into the port error (ADR 0076)
        return failed(
            t("steps.pr_merge.pr_merge_merge_rejected_http", v1=e.status, detail=str(e)),
            FailureKind.ENVIRONMENT,
        )
    except urllib.error.HTTPError as e:
        detail = ""
        with contextlib.suppress(Exception):  # body read is best-effort
            detail = e.read().decode()[:300]
        if _is_queue_refusal(e.code, detail):
            if queue_mode == QUEUE_NEVER:
                return failed(t("steps.pr_merge.queue_never_refused", pr_number=pr_number), FailureKind.ENVIRONMENT)
            return merge.after_refusal()
        return failed(
            t("steps.pr_merge.pr_merge_merge_rejected_http", v1=e.code, detail=detail),
            _merge_refusal(e),
        )
    if res.raw.get("merged") is False:
        return failed(
            t("steps.pr_merge.pr_merge_pr_not_merged", pr_number=pr_number, v2=res.raw.get("message", "?")),
            FailureKind.OUTCOME,
        )

    return {"ok": True, "summary": f"PR #{pr_number} gemerged ({method}) {res.url}{note}"}


# ---------------------------------------------------------------- merge queue (issue #399)


def _is_queue_refusal(status: int, detail: str) -> bool:
    """GitHub's answer to a direct merge into a branch that requires a merge queue."""
    return status == _QUEUE_REFUSAL_STATUS and _QUEUE_REFUSAL_TEXT in detail.lower()


def _provider_key(provider: Provider) -> str:
    # duck-typed plugin hosts may lack `name` (hosting.compat wraps them only where get_provider builds them)
    return str(getattr(provider, "name", "") or type(provider).__name__)


def _cache_key(provider: Provider, repo: str, branch: str) -> tuple[str, str, str]:
    return (_provider_key(provider), repo.lower(), branch)


def _cached_queue(provider: Provider, repo: str, branch: str) -> tuple[bool, MergeQueue | None]:
    """(known, queue) from the cache; an expired entry is unknown."""
    with _queue_cache_lock:
        hit = _queue_cache.get(_cache_key(provider, repo, branch))
    if hit is None or hit[0] <= time.monotonic():
        return False, None
    return True, hit[1]


def _remember_queue(provider: Provider, repo: str, branch: str, queue: MergeQueue | None) -> None:
    with _queue_cache_lock:
        _queue_cache[_cache_key(provider, repo, branch)] = (time.monotonic() + _QUEUE_CACHE_TTL_S, queue)


def _forget_queue(provider: Provider, repo: str, branch: str) -> None:
    with _queue_cache_lock:
        _queue_cache.pop(_cache_key(provider, repo, branch), None)


def _repo_has_known_queue(provider: Provider, repo: str) -> bool:
    """Whether a branch of ``repo`` is known (cached, unexpired) to require a merge queue — without a request."""
    now = time.monotonic()
    name, slug = _provider_key(provider), repo.lower()
    with _queue_cache_lock:
        return any(k[0] == name and k[1] == slug and v[0] > now and v[1] is not None for k, v in _queue_cache.items())


def clear_queue_cache() -> None:
    """Forget every detected merge queue (tests; a changed ruleset otherwise applies after the TTL)."""
    with _queue_cache_lock:
        _queue_cache.clear()


def detect_merge_queue(provider: Provider, repo: str, branch: str) -> MergeQueue | None:
    """The merge queue ``branch`` requires (``None``: none), cached per repo and branch for a short time.

    Raises what the host raises (:class:`HostingNotSupported` on a host without merge queues)."""
    known, queue = _cached_queue(provider, repo, branch)
    if not known:
        queue = provider.merge_queue(repo, branch)
        _remember_queue(provider, repo, branch, queue)
    return queue


def _trigger_head(ctx: dict, pr_number: int) -> str:
    """The head the merge queue may get for the trigger's own PR ("" for another PR or a run without a PR trigger).

    The trigger's ``pr_head_sha``: earlier steps (checks, gates) judged this commit, so a push after the trigger must
    not be queued in its place. A head this run pushed itself and checked again (:data:`VERIFIED_HEAD_CTX`, set by an
    approving ``pr_review`` after its fix rounds) replaces it; a push by anyone else still does not."""
    if str(ctx.get("pr_number") or "").strip() != str(pr_number):
        return ""
    return str(ctx.get(VERIFIED_HEAD_CTX) or ctx.get("pr_head_sha") or "").strip()


def _host_failure(e: Exception, pr_number: int) -> dict:
    """A host error on the merge-queue path → step failure (ADR 0035 class from the error type)."""
    if isinstance(e, HostingRefused):
        return failed(
            t("steps.pr_merge.queue_host_error", pr_number=pr_number, detail=f"HTTP {e.status}"), e.failure_kind
        )
    if isinstance(e, urllib.error.HTTPError):
        return failed(
            t("steps.pr_merge.queue_host_error", pr_number=pr_number, detail=f"HTTP {e.code}"),
            classify_http(e.code, e.headers),
        )
    if isinstance(e, HostingNotSupported):
        return failed(t("steps.pr_merge.queue_unsupported", detail=str(e)), FailureKind.ENVIRONMENT)
    return failed(t("steps.pr_merge.queue_host_error", pr_number=pr_number, detail=str(e)), FailureKind.UNKNOWN)


_HOST_ERRORS = (HostingError, urllib.error.HTTPError)


class _QueueMerge:
    """The merge-queue path of one ``pr_merge`` step: detect the queue, then enqueue or report the queue's state."""

    def __init__(self, provider: Provider, repo: str, pr_number: int, step: dict, emit: Emit, expected_head: str = ""):
        self.provider, self.repo, self.pr_number, self.step, self.emit = provider, repo, pr_number, step, emit
        self.expected_head = expected_head  # the trigger's head ("" = the head the host reports now)
        self._read: PullRequest | None = None  # the PR as `before_direct_merge` read it (unchanged since)

    def required(self) -> dict:
        """``queue: always``: the base must have a merge queue; anything else fails, nothing merges directly."""
        try:
            pr = self.provider.get_pr(self.repo, self.pr_number)
            queue = detect_merge_queue(self.provider, self.repo, pr.base_ref)
        except _HOST_ERRORS as e:
            return _host_failure(e, self.pr_number)
        if queue is None:
            return failed(
                t("steps.pr_merge.queue_always_without_queue", pr_number=self.pr_number, branch=pr.base_ref),
                FailureKind.ENVIRONMENT,
            )
        return self.enqueue(pr, queue)

    def accept_own_head(self, sha: str) -> None:
        """``sha`` is a head this step made itself (update-branch from the bound head): bind the queue to it, so a
        merge-queue refusal after the update queues it instead of failing with "head moved"."""
        if self.expected_head:
            self.expected_head = sha
        self._read = None  # the update changed the PR: read it again

    def before_direct_merge(self) -> dict | None:
        """``queue: auto``: one read of the PR before the merge API; ``None`` means merge directly.

        A PR that is already merged (by the merge queue, after an earlier run queued it) is confirmed with the
        verdict ``merged``: GitHub answers a merge of a merged PR with 200 ``merged: true``, which would read as a
        direct merge. With ``update_branch``, or a queue known for the repo, the queue path decides: updating a
        queued PR gives it a new head, and GitHub drops it from the queue. A failed read merges directly, which
        reports the host's answer."""
        try:
            pr = self.provider.get_pr(self.repo, self.pr_number)
        except _HOST_ERRORS:
            return None
        self._read = pr
        if pr.merged:
            return self._passed(t("steps.pr_merge.already_merged", pr_number=self.pr_number), VERDICT_MERGED)
        if self.step.get("update_branch") or _repo_has_known_queue(self.provider, self.repo):
            return self.if_queue(pr)
        return None

    def if_queue(self, pr: PullRequest) -> dict | None:
        """A queue is known or worth asking for: enqueue if the PR's base has one, else ``None`` (merge directly,
        exactly as without queues).

        The queue comes from the cache; with ``update_branch`` an unknown base is detected (one cached request).
        A failed read, or a host without merge queues, falls back to the direct merge, which reports the host's
        answer. A queue that GitHub rejects the enqueue for may have been removed since it was cached: the queue is
        asked for again, bypassing the cache. Only when the queue is gone does the direct merge decide; a queue that is
        still there makes the rejection the step's result (moved head, not mergeable, missing approval), so a
        rejected head never reaches the queue by the refusal path."""
        try:
            if self.step.get("update_branch"):
                queue = detect_merge_queue(self.provider, self.repo, pr.base_ref)
            else:
                known, queue = _cached_queue(self.provider, self.repo, pr.base_ref)
        except _HOST_ERRORS:  # includes HostingNotSupported
            return None
        if queue is None:
            return None
        try:
            return self.enqueue(pr, queue, cached=True)
        except _StaleQueue as stale:
            return self._after_stale_rejection(pr, stale)

    def _after_stale_rejection(self, pr: PullRequest, stale: _StaleQueue) -> dict | None:
        """An enqueue into a cached queue was rejected: re-detect; ``None`` (merge directly) only without a queue."""
        _forget_queue(self.provider, self.repo, pr.base_ref)
        try:
            queue = detect_merge_queue(self.provider, self.repo, pr.base_ref)
        except _HOST_ERRORS:
            queue = MergeQueue()  # unknown: never fall through to a direct merge of a rejected head
        if queue is None:
            return None
        return failed(
            t("steps.pr_merge.queue_rejected", pr_number=self.pr_number, detail=stale.detail[:300]),
            FailureKind.OUTCOME,
        )

    def after_refusal(self) -> dict:
        """``queue: auto``: the host refused the direct merge because the base requires a merge queue.

        Reuses the PR read before the merge when nothing changed it since; ``enqueue`` still binds the queue to that
        head (``expectedHeadOid``), so a push in between is rejected by the host, not queued."""
        pr = self._read
        if pr is None:
            try:
                pr = self.provider.get_pr(self.repo, self.pr_number)
            except _HOST_ERRORS as e:
                return _host_failure(e, self.pr_number)
        try:
            queue = self.provider.merge_queue(self.repo, pr.base_ref) or MergeQueue()
        except _HOST_ERRORS:
            queue = MergeQueue()  # the refusal is proof enough; only the queue's merge method stays unknown
        _remember_queue(self.provider, self.repo, pr.base_ref, queue)
        return self.enqueue(pr, queue)

    def enqueue(self, pr: PullRequest, queue: MergeQueue, *, cached: bool = False) -> dict:
        """Idempotent: a merged PR is confirmed, a queued one left alone, a removed head reported; else enqueue.

        ``cached``: ``queue`` may be stale; a rejected enqueue then raises :class:`_StaleQueue` instead of failing."""
        notes = self._notes(queue)
        try:
            status = self.provider.merge_queue_status(self.repo, self.pr_number)
        except _HOST_ERRORS as e:
            return _host_failure(e, self.pr_number)
        n = self.pr_number
        if status.merged:
            return self._passed(t("steps.pr_merge.queue_merged", pr_number=n), VERDICT_MERGED)
        if status.entry is not None:
            text = t("steps.pr_merge.queue_already", pr_number=n, position=_position(status.entry.position))
            return self._passed(f"{text} [{status.entry.state}]{notes}", VERDICT_QUEUED)
        if status.removed_reason:
            return failed(
                t("steps.pr_merge.queue_removed", pr_number=n, reason=status.removed_reason),
                FailureKind.OUTCOME,
                verdict=VERDICT_REMOVED,
            )
        if not pr.head_sha:
            return failed(t("steps.pr_merge.queue_no_head", pr_number=n), FailureKind.UNKNOWN)
        if self.expected_head and self.expected_head != pr.head_sha:
            return failed(
                t(
                    "steps.pr_merge.queue_head_moved",
                    pr_number=n,
                    expected=self.expected_head[:12],
                    head=pr.head_sha[:12],
                ),
                FailureKind.OUTCOME,
            )
        try:
            entry = self.provider.enqueue_pr(self.repo, n, expected_head_sha=pr.head_sha)
        except EnqueueRejected as e:
            if cached:
                raise _StaleQueue(e.detail) from e
            return failed(t("steps.pr_merge.queue_rejected", pr_number=n, detail=e.detail[:300]), FailureKind.OUTCOME)
        except _HOST_ERRORS as e:
            return _host_failure(e, n)
        text = t("steps.pr_merge.queue_queued", pr_number=n, position=_position(entry.position))
        return self._passed(f"{text}{notes} {pr.url}".rstrip(), VERDICT_QUEUED)

    def _notes(self, queue: MergeQueue) -> str:
        """What the queue overrides in the step definition: warnings in the run log, notes in the summary."""
        notes = []
        asked = str(self.step.get("method") or "").strip().lower()
        if asked and queue.merge_method and asked != queue.merge_method:
            notes.append(t("steps.pr_merge.queue_method_ignored", method=asked, queue_method=queue.merge_method))
        if self.step.get("update_branch"):
            notes.append(t("steps.pr_merge.queue_no_update_branch"))
        for note in notes:
            self.emit(f"  ⚠ {note}")
        return "".join(f" ({note})" for note in notes)

    @staticmethod
    def _passed(summary: str, verdict: str) -> dict:
        return {"ok": True, "summary": summary, "verdict": verdict}


def _position(position: int | None) -> str:
    return str(position) if position is not None else "?"


def _merge_refusal(e: urllib.error.HTTPError) -> Failure:
    """Merge API error → class: 405 (not mergeable) / 409 (conflict, head changed) are a real
    result (``outcome``); otherwise the HTTP class (5xx/429 transient, 401/403 environment)."""
    return Failure(FailureKind.OUTCOME) if e.code in _MERGE_REFUSED_STATUSES else classify_http(e.code, e.headers)
