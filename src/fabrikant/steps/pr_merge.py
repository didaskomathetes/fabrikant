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
    update_branch_checks_timeout: 1800  # s to wait for the required checks of the head being merged (0 = don't wait)

`update_branch`: if the PR branch falls behind the base (e.g. while a human_gate waits), the step calls
`PUT /pulls/{n}/update-branch` (with `expected_head_sha`) and waits a bounded time (`_UPDATE_WAIT_TIMEOUT_S`) until the
host reports the new head and its mergeability. That head, the commit update-branch created, is the only head the step
merges (the merge call's `sha`):

- Checks and review blockers: the update invalidates the checks a `wait-ci` gate passed on the old head, so the
  step polls (bounded by `update_branch_checks_timeout`, default 1800 s, `0` disables) while the new head still
  has outstanding required checks (`Provider.required_checks` reports `pending`/`missing`, or the host reports
  `mergeable_state` `blocked`/`unknown` as a secondary signal; a branch behind its base also keeps the wait).
  A red required check fails the step at once (`outcome`). Structured review signals fail at once (`outcome`) too:
  unresolved review threads when the base requires conversation resolution (the summary names the count, e.g.
  "3 unresolved review threads") or, when no readable source says whether resolution is required, when the PR
  stays `blocked` with every required check green, the review approved and threads unresolved (the unresolved
  threads are named as the probable blocker), changes requested, or a missing/dismissed required review; a merge
  conflict fails at once as well. A host that reports none of these signals (GitLab) keeps the old fallback (merge at
  once, the host decides). A host error during the wait (5xx, 401, rate limit) is retried with backoff inside the
  step. When the deadline passes with a blocker still there (checks still pending, a 405 "required status checks
  are in progress", or a base that kept moving past the update rounds) the step fails `transient` (ADR 0036
  retries it) instead of merging anyway. Waiting for the head's checks is the engine's job also without
  `update_branch` (same timeout; a spec no longer needs its own `wait-ci` gate in front of `pr_merge`).
- Head moved: a push by anyone else during the wait is a head no earlier step (`pr_review`, `human_gate`) saw: the
  step fails (`outcome`) and never merges it.
- Base moved: when the base moves on during the wait (`mergeable_state` `behind`), the step updates again, at most
  `_UPDATE_MAX_ROUNDS` updates in all, all sharing the one `update_branch_checks_timeout` deadline (the pre-merge
  wait and a 405 retry wait share it too); then it fails (`transient`) and the next run tries.
- Conflict (HTTP 422 or `mergeable: false`): `outcome` with a message including the PR — a human resolves it, there
  is no automatic routing.
- Cancellation (ADR 0098): every wait below is cancel-aware through :func:`~fabrikant.cancellation.wait`; a cancel
  request ends the step at once as `canceled` and the merge API is never called after it was recorded.

Trade-off: the update merge commit is **not** linted/tested again locally; the host merges it only once its required
checks pass (the base's branch protection remains the gate).
On a host without update-branch (GitLab, ADR 0062) the step merges without it: the host merges the target in
itself, and a conflict makes it refuse the merge (`outcome`).

Approved head (issue #620): when an earlier run gate approved this PR, the engine binds that head in
``pr_approved_head_sha`` together with its PR number in ``pr_approved_head_number``. The step merges exactly that
head (``merge_pr(sha=...)``), updates the branch from it (``update_branch(expected_head_sha=...)``) and binds
the merge queue to it in place of the trigger's ``pr_head_sha``. The update-branch commit made by the step from
the approved head stays acceptable, as does a head reached from it through the run's own update-branch edges
(``pr_update_branch_edges``, e.g. a ``pr`` step updating the branch after the gate); any other head (a push during
the approval wait, a foreign push during the checks wait, a moved head before the merge API) is an ``outcome``
failure reported as "approval stale (head moved X → Y)".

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

`delete_branch` (default `true`, issue #558): once the step confirms the merge (direct, or the queue reports it merged),
it deletes the run's work branch (`branch` in the context) on the host, and in the server repo the local branch and
its stale `origin/<branch>` tracking ref, so a later feed of the same issue starts fresh from the base instead of
continuing the merged branch (issue #323). Only a branch that is the PR's head in the same repository, and not pushed
again since the merge, is deleted — and never the repository's default branch, the spec's configured base, or the
PR's base branch (issue #602: a manual run's `branch` is the configured base, so a release PR whose head is that
branch must not delete it); a failed deletion is a warning, never a failed step (the merge happened). A PR only
queued is merged later by the host, so its branch is left to the host (GitHub: `delete_branch_on_merge`). Failed runs
never reach this, so their branches stay as the checkpoint-recovery source.
"""

from __future__ import annotations

import contextlib
import inspect
import threading
import time
import urllib.error
from collections.abc import Callable
from pathlib import Path

from .. import cancellation, gitops
from ..context import _substitute
from ..failures import ConfigError, Failure, GitError, classify_http, failed
from ..gitauth import origin_url
from ..hosting import HostingNotSupported, Provider, current_spec, get_provider
from ..hosting.base import (
    Commit,
    EnqueueRejected,
    HostingError,
    HostingRefused,
    MergeQueue,
    PullRequest,
    RequiredChecks,
)
from ..i18n import t
from ..runmodel import FailureKind
from . import pr_merge_breaking as breaking
from .pr_merge_breaking import BreakingInfo

_MERGE_METHODS = ("squash", "merge", "rebase")
_MERGE_REFUSED_STATUSES = frozenset({405, 409})  # GitHub: not mergeable or conflict/head changed
_UPDATE_CONFLICT_STATUS = 422  # update-branch: merge conflict or stale expected_head_sha
_UPDATE_WAIT_TIMEOUT_S = 120  # GitHub recomputes head/mergeability asynchronously after update-branch
_UPDATE_POLL_INTERVAL_S = 3
_UPDATE_CHECKS_WAIT_TIMEOUT_S = 1800  # required checks on the new head (CI duration; step-overridable)
_UPDATE_CHECKS_POLL_INTERVAL_S = 15  # checks take minutes; polling every few seconds only burns API quota
_UPDATE_MAX_ROUNDS = 3  # update-branch calls per step: the base may move on while the checks of an update run
UPDATE_CHECKS_TIMEOUT_KEY = "update_branch_checks_timeout"  # step key (validated at spec load, see specs.py)
DELETE_BRANCH_KEY = "delete_branch"  # step key: false keeps the work branch after the merge (default true)
BREAKING_MISMATCH_KEY = "breaking_mismatch"  # step key: breaking mismatch mode (default ask)
BREAKING_MISMATCH_ASK, BREAKING_MISMATCH_PR, BREAKING_MISMATCH_COMMITS, BREAKING_MISMATCH_FAIL = (
    "ask",
    "pr",
    "commits",
    "fail",
)
BREAKING_MISMATCH_DEFAULT = BREAKING_MISMATCH_ASK
_BREAKING_MISMATCH_MODES = (
    BREAKING_MISMATCH_ASK,
    BREAKING_MISMATCH_PR,
    BREAKING_MISMATCH_COMMITS,
    BREAKING_MISMATCH_FAIL,
)
#: Context variable recording the checked mismatch (PR, head and breaking-commit set) the human decided on:
#: a resumed step merges the unchanged PR text for that same mismatch instead of asking again (#994).
BREAKING_MISMATCH_CHECKED_CTX = "pr_breaking_mismatch_checked"
#: Maximum length of the breaking gate's ``what`` text (the ``step_run`` subject field limit).
_BREAKING_REQUEST_MAX_CHARS = 2000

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
#: The PR head a run gate (approval, approval_when, human_gate, tier) was approved for (#620): ``pr_merge`` merges
#: exactly this head (or the update-branch commit made from it), so a push between approval and merge never lands.
APPROVED_HEAD_CTX = "pr_approved_head_sha"
#: The PR the approved head belongs to: carried with the binding instead of inferring it from the mutable ``pr_number``
#: variable a later step can change.
APPROVED_HEAD_NUMBER_CTX = "pr_approved_head_number"
#: Heads this run's own ``update-branch`` calls created, as ``old>new`` edges (comma-separated): a retry gate reuses
#: an approval across a head that differs only by these mechanical merges (#745).
UPDATE_BRANCH_EDGES_CTX = "pr_update_branch_edges"


def record_update_branch(ctx: dict, old_head: str, new_head: str) -> None:
    """Record that the run's own update-branch turned ``old_head`` into ``new_head``."""
    if not old_head or not new_head or old_head == new_head:
        return
    edge = f"{old_head}>{new_head}"
    edges = [e for e in str(ctx.get(UPDATE_BRANCH_EDGES_CTX) or "").split(",") if e]
    if edge not in edges:
        edges.append(edge)
    ctx[UPDATE_BRANCH_EDGES_CTX] = ",".join(edges)


def advance_update_branch_head(head: str, raw_edges: object) -> str:
    """``head`` advanced through this run's own update-branch edges (ADR 0105 decision 3).

    A head reached from the approved head through recorded ``old>new`` update-branch edges stays acceptable (a ``pr``
    step updating the branch after the gate, or a reused retry approval). Any other head is not advanced."""
    current = head
    edges = dict(update_branch_edges(raw_edges))
    seen = {current}
    while current and current in edges and edges[current] not in seen:
        current = edges[current]
        seen.add(current)
    return current


def approved_head(ctx: dict | None, pr_number: int | str) -> str:
    """The approved head bound to ``pr_number`` in the run context ("" if none or bound to another PR).

    The returned head is advanced through the run's own update-branch edges, so a ``pr`` step that updated the branch
    after the gate (or a retry reuse across those edges) merges the edge-reached head (ADR 0105)."""
    ctx = ctx or {}
    bound = str(ctx.get(APPROVED_HEAD_NUMBER_CTX) or "").strip()
    if not bound or bound != str(pr_number):
        return ""
    head = str(ctx.get(APPROVED_HEAD_CTX) or "").strip()
    return advance_update_branch_head(head, ctx.get(UPDATE_BRANCH_EDGES_CTX))


def _approval_stale_failure(pr_number: int, expected: str, actual: str) -> dict:
    """The approval's head is no longer the PR's head: an ``outcome``, never a silent merge of the new head (#620)."""
    return failed(
        t(
            "steps.pr_merge.approval_stale",
            pr_number=pr_number,
            expected=expected[:12],
            head=(actual or "?")[:12],
        ),
        FailureKind.OUTCOME,
    )


def update_branch_edges(raw: object) -> list[tuple[str, str]]:
    """Parse recorded update-branch edges (``old>new,old>new``)."""
    out: list[tuple[str, str]] = []
    for item in str(raw or "").split(","):
        old, sep, new = item.partition(">")
        if sep and old and new:
            out.append((old, new))
    return out


def verify_update_branch_head(provider: Provider, repo: str, pr_number: int, old_sha: str, new_sha: str) -> bool | None:
    """Whether ``new_sha`` is the merge commit the host's update-branch made from ``old_sha``.

    ``True``: a merge commit whose first parent is ``old_sha``; ``False``: the observed head is not that commit (e.g. a
    foreign push during the wait); ``None``: the host cannot report commit parents (or reports none for the commit), so
    no update-branch edge may be recorded (the next attempt must treat the head as moved)."""
    if not old_sha or not new_sha or old_sha == new_sha:
        return False
    get_parents = getattr(provider, "commit_parents", None)
    if get_parents is not None:
        try:
            parents = list(get_parents(repo, new_sha) or [])
        except HostingNotSupported:
            pass
        else:
            return len(parents) >= 2 and parents[0] == old_sha
    get_commits = getattr(provider, "pr_commits", None)
    if get_commits is None:
        return None
    try:
        commits = list(get_commits(repo, pr_number) or [])
    except HostingNotSupported:
        return None
    match = next((c for c in commits if c.sha == new_sha), None)
    if match is None:
        return False
    if not match.parents:
        return None
    return len(match.parents) >= 2 and match.parents[0] == old_sha


_MERGEABLE_STATE_DIRTY = "dirty"  # GitHub's `mergeable_state` for a branch that conflicts with its base
# GitHub's `mergeable_state` while required checks/approvals on the head are still outstanding
# ("blocked") or mergeability is still being computed ("unknown"): the merge API would refuse (HTTP 405).
_MERGEABLE_STATES_PENDING = frozenset({"blocked", "unknown"})
_MERGEABLE_STATE_BEHIND = "behind"  # GitHub's `mergeable_state` once the base moved on past the head
_MERGEABLE_STATE_BLOCKED = "blocked"  # GitHub's `mergeable_state` while a merge requirement is unmet
_REVIEW_CHANGES_REQUESTED = "CHANGES_REQUESTED"
_REVIEW_REQUIRED = "REVIEW_REQUIRED"
_REVIEW_APPROVED = "APPROVED"
_UPDATE_HOST_ERROR_BACKOFF_S = 1.0  # first retry delay after a host error during a wait (doubles up to max)
_UPDATE_HOST_ERROR_BACKOFF_MAX_S = 30.0  # cap for the in-step host-error backoff

Emit = Callable[[str], None]
_HOST_ERRORS = (HostingError, urllib.error.HTTPError)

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


def wait_for_updated_pr(
    provider: Provider, repo: str, pr_number: int, old_sha: str, *, ctx: dict | None = None
) -> PullRequest | None:
    """Polls the PR after ``update-branch`` (GitHub moves the branch asynchronously) until the host reports a head
    other than ``old_sha`` with computed mergeability; returns that PR, or ``None`` after ``_UPDATE_WAIT_TIMEOUT_S``.

    A failed read is retried with backoff inside the wait; when the timeout runs out the caller fails
    ``transient``. The wait is cancel-aware (raises :class:`~fabrikant.cancellation.RunCanceled`)."""
    deadline = time.monotonic() + _UPDATE_WAIT_TIMEOUT_S
    backoff = _HostErrorBackoff()
    while True:
        try:
            pr = provider.get_pr(repo, pr_number)
        except _HOST_ERRORS:
            if time.monotonic() >= deadline:
                return None
            _sleep_until(backoff.next(), deadline, ctx)
            continue
        backoff.reset()
        if pr.head_sha and pr.head_sha != old_sha and pr.mergeable is not None:
            return pr
        if time.monotonic() >= deadline:
            return None
        _sleep_until(_UPDATE_POLL_INTERVAL_S, deadline, ctx)


def _checks_pending(pr: PullRequest) -> bool:
    """Whether the host still blocks ``pr`` on outstanding required checks for its head.

    Reads GitHub's ``mergeable_state`` (``blocked`` = required checks/approvals outstanding,
    ``unknown`` = still computing). A host that reports no ``mergeable_state`` is never pending here:
    the old behaviour (merge at once, the host decides) stands. This is only a secondary signal — right
    after an update-branch the new head may have no check runs yet while GitHub already reports a
    non-blocking state; :class:`_RequiredChecksReader` (``pending``/``missing``) is the primary one."""
    return pr.raw.get("mergeable_state") in _MERGEABLE_STATES_PENDING


def _host_error_detail(e: Exception) -> str:
    """Short diagnostic for a host error during a wait (HTTP status where known)."""
    if isinstance(e, HostingRefused):
        return f"HTTP {e.status}"
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    return str(e)[:300]


class _HostErrorBackoff:
    """Doubling delay for host errors during a wait (reset after a successful poll)."""

    def __init__(self) -> None:
        self._next = _UPDATE_HOST_ERROR_BACKOFF_S

    def reset(self) -> None:
        self._next = _UPDATE_HOST_ERROR_BACKOFF_S

    def next(self) -> float:
        delay = self._next
        self._next = min(delay * 2, _UPDATE_HOST_ERROR_BACKOFF_MAX_S) if delay > 0 else 0.0
        return delay


def _sleep_until(delay: float, deadline: float | None, ctx: dict | None = None) -> None:
    """Cancel-aware sleep ``delay`` seconds, never past ``deadline`` (monotonic clock); no sleep once the deadline passed."""
    project = str(ctx.get("project") or "") if ctx else ""
    run_id = str(ctx.get("run_id") or "") if ctx else ""
    cancellation.wait(delay, project=project or None, run_id=run_id or None, deadline=deadline)


def _ensure_not_canceled(ctx: dict | None) -> None:
    """Fresh cancel check immediately before a host side effect (merge/enqueue): cancel wins."""
    project = str(ctx.get("project") or "") if ctx else ""
    run_id = str(ctx.get("run_id") or "") if ctx else ""
    if project and run_id:
        cancellation.wait(0, project=project, run_id=run_id)


def _wait_timeout_failure(pr_number: int, timeout_s: int | None, blocker: str) -> dict:
    """The step result when the checks wait runs out with ``blocker`` still present (retryable, ADR 0036)."""
    return failed(
        t(
            "steps.pr_merge.wait_timeout",
            pr_number=pr_number,
            timeout=int(timeout_s if timeout_s is not None else _UPDATE_CHECKS_WAIT_TIMEOUT_S),
            blocker=blocker,
        ),
        FailureKind.TRANSIENT,
    )


def _host_error_failure(
    e: Exception,
    pr_number: int,
    timeout_s: int | None,
    deadline: float,
    backoff: _HostErrorBackoff,
    ctx: dict | None = None,
) -> dict | None:
    """Wait (backoff) after a host error during a wait; once the deadline passed return a ``transient`` failure."""
    if time.monotonic() >= deadline:
        return failed(
            t(
                "steps.pr_merge.host_error_timeout",
                pr_number=pr_number,
                timeout=int(timeout_s if timeout_s is not None else _UPDATE_CHECKS_WAIT_TIMEOUT_S),
                detail=_host_error_detail(e),
            ),
            FailureKind.TRANSIENT,
        )
    _sleep_until(backoff.next(), deadline, ctx)
    return None


class _RequiredChecksReader:
    """Best-effort reads of :meth:`Provider.required_checks` for one step run.

    A host that cannot report required checks (:class:`HostingNotSupported`) is asked once and then
    never again — the wait falls back to ``mergeable_state``. A transient host error propagates so the
    wait can retry it with backoff until its deadline."""

    def __init__(self, provider: Provider, repo: str, pr_number: int) -> None:
        self.provider, self.repo, self.pr_number = provider, repo, pr_number
        self._readable = True

    def read(self) -> RequiredChecks | None:
        """The required checks and structured signals of the PR's current head, or ``None`` when unreadable."""
        if not self._readable:
            return None
        required_checks = getattr(self.provider, "required_checks", None)
        if required_checks is None:  # a duck-typed host without the port operation: never readable
            self._readable = False
            return None
        try:
            return required_checks(self.repo, self.pr_number)
        except HostingNotSupported:
            self._readable = False
            return None


def _checks_for_head(checks: RequiredChecks | None, head_sha: str) -> RequiredChecks | None:
    """``checks`` when they belong to ``head_sha``; ``None`` when they describe another head (a stale rollup
    of the previous head must neither fail nor clear the wait for the head being merged). A rollup without a
    head sha is taken at face value — the host gave nothing to compare against."""
    if checks is None:
        return None
    if head_sha and checks.head_sha and checks.head_sha != head_sha:
        return None
    return checks


def _all_required_checks_green(checks: RequiredChecks) -> bool:
    """Whether every required check reported on the head is green (none failed, pending, missing or neutral).

    Requires at least one green required check as evidence that the rollup was reported: an empty rollup
    (e.g. right after update-branch, before the new head's checks have registered) is not "all green"."""
    return bool(checks.passed) and not (checks.failed or checks.pending or checks.missing or checks.neutral)


def _probable_unresolved_threads(pr: PullRequest | None, checks: RequiredChecks) -> bool:
    """Whether unresolved review threads are the probable blocker: the host gives no readable
    conversation-resolution setting (``None``), every required check is green, no review blocks the merge
    (approved or none required, i.e. an empty decision), and the host still reports the merge ``blocked``
    while threads remain unresolved."""
    return (
        pr is not None
        and bool(checks.unresolved_threads)
        and checks.requires_conversation_resolution is None
        and pr.raw.get("mergeable_state") == _MERGEABLE_STATE_BLOCKED
        and checks.review_decision.upper() in ("", _REVIEW_APPROVED)
        and _all_required_checks_green(checks)
    )


def _review_failure(pr_number: int, checks: RequiredChecks | None, pr: PullRequest | None = None) -> dict | None:
    """An ``outcome`` failure for a review blocker the host reports (``None``: none reported)."""
    if checks is None:
        return None
    decision = checks.review_decision.upper()
    if decision == _REVIEW_CHANGES_REQUESTED:
        return failed(t("steps.pr_merge.review_changes_requested", pr_number=pr_number), FailureKind.OUTCOME)
    if decision == _REVIEW_REQUIRED:
        return failed(t("steps.pr_merge.review_required", pr_number=pr_number), FailureKind.OUTCOME)
    if checks.requires_conversation_resolution and checks.unresolved_threads:
        return failed(
            t("steps.pr_merge.unresolved_threads", pr_number=pr_number, count=checks.unresolved_threads),
            FailureKind.OUTCOME,
        )
    if _probable_unresolved_threads(pr, checks):
        return failed(
            t("steps.pr_merge.unresolved_threads_probable", pr_number=pr_number, count=checks.unresolved_threads),
            FailureKind.OUTCOME,
        )
    return None


def _pending_blocker(pr: PullRequest, checks: RequiredChecks | None, *, include_behind: bool = False) -> str:
    """Description of the blocker that waiting can clear ("" = merge now); from the structured signals

    first (pending/missing required checks), then GitHub's ``mergeable_state`` as the secondary signal.
    ``include_behind`` counts a branch behind its base (the pre-merge wait without update-branch)."""
    parts: list[str] = []
    if checks is not None:
        if checks.pending:
            parts.append(t("steps.pr_merge.blocker_checks_pending", checks=", ".join(checks.pending)))
        if checks.missing:
            parts.append(t("steps.pr_merge.blocker_checks_missing", checks=", ".join(checks.missing)))
    state = pr.raw.get("mergeable_state")
    if state in _MERGEABLE_STATES_PENDING:
        parts.append(t("steps.pr_merge.blocker_mergeable_state", state=state))
    elif include_behind and state == _MERGEABLE_STATE_BEHIND:
        parts.append(t("steps.pr_merge.blocker_behind"))
    return "; ".join(parts)


def _checks_outstanding(pr: PullRequest, checks: RequiredChecks | None) -> bool:
    """Whether required checks of ``pr``'s head are still outstanding, from the two signals."""
    return bool(_pending_blocker(pr, checks))


def _wait_before_merge(
    provider: Provider,
    repo: str,
    pr_number: int,
    deadline: float | None,
    known_pr: PullRequest | None = None,
    reader: _RequiredChecksReader | None = None,
    timeout_s: int | None = None,
    expected_head: str = "",
    ctx: dict | None = None,
) -> tuple[dict | None, PullRequest | None]:
    """Wait (until ``deadline`` on the monotonic clock) until the head being merged has no blocker.

    The non-``update_branch`` path (and an ``update_branch`` that created no new head): poll while the
    host blocks the PR (``mergeable_state``) or the head's required checks are pending/missing or the
    branch is behind. A red required check or a review blocker (unresolved review threads when the base
    requires resolution, changes requested, missing/dismissed required review) fails at once (``outcome``);
    a merge conflict fails at once too. A host error during the wait is retried with backoff inside the
    step. When ``deadline`` passes with a blocker still there the step fails ``transient`` (ADR 0036
    retries it). ``deadline=None`` disables the wait entirely (``update_branch_checks_timeout: 0``).

    Returns ``(failure, last_pr)``: ``failure`` is the finished step result, else ``None`` (merge now).
    ``last_pr`` is the freshest PR read (``known_pr`` when never re-read, ``None`` when a read failed):
    the caller keeps it as the current read so a merge-queue refusal enqueues the head this wait ended on."""
    if deadline is None:
        return None, known_pr
    reader = reader or _RequiredChecksReader(provider, repo, pr_number)
    pr: PullRequest | None = known_pr
    backoff = _HostErrorBackoff()
    while True:
        if pr is None:
            try:
                pr = provider.get_pr(repo, pr_number)
            except _HOST_ERRORS as e:
                failure = _host_error_failure(e, pr_number, timeout_s, deadline, backoff, ctx)
                if failure is not None:
                    return failure, None
                continue
        if pr.merged:
            return None, pr
        if expected_head and pr.head_sha and pr.head_sha != expected_head:
            return _approval_stale_failure(pr_number, expected_head, pr.head_sha), pr
        if conflicts_with_base(pr):
            return _conflict(repo, pr_number, t("steps.pr_merge.conflict_with_base")), pr
        try:
            checks = _checks_for_head(reader.read(), pr.head_sha)
        except _HOST_ERRORS as e:
            failure = _host_error_failure(e, pr_number, timeout_s, deadline, backoff, ctx)
            if failure is not None:
                return failure, pr
            pr = None
            continue
        backoff.reset()
        if checks is not None and checks.failed:
            return (
                failed(
                    t(
                        "steps.pr_merge.checks_failed",
                        pr_number=pr_number,
                        head=(pr.head_sha or checks.head_sha)[:12],
                        checks=", ".join(checks.failed),
                    ),
                    FailureKind.OUTCOME,
                ),
                pr,
            )
        review = _review_failure(pr_number, checks, pr)
        if review is not None:
            return review, pr
        blocker = _pending_blocker(pr, checks, include_behind=True)
        if not blocker:
            return None, pr
        if time.monotonic() >= deadline:
            return _wait_timeout_failure(pr_number, timeout_s, blocker), pr
        _sleep_until(_UPDATE_CHECKS_POLL_INTERVAL_S, deadline, ctx)
        pr = None


class _BranchUpdate:
    """``update_branch`` of one ``pr_merge`` step: bring the PR up to its base, then wait for the checks on the head.

    :attr:`head` is the commit the last update-branch created (``""``: nothing updated); it is the only head the step
    merges. Every failure raises :class:`_UpdateBranchError` with the finished step result."""

    def __init__(
        self,
        provider: Provider,
        repo: str,
        pr_number: int,
        checks_timeout_s: int,
        deadline: float | None = None,
        reader: _RequiredChecksReader | None = None,
        ctx: dict | None = None,
        bound_head: str = "",
    ) -> None:
        self.provider, self.repo, self.pr_number = provider, repo, pr_number
        self.bound_head = bound_head
        self.checks_timeout_s = checks_timeout_s
        self._ctx = ctx
        # The one checks deadline of the step (computed by the caller before any wait): every update
        # round waits only until it, never a fresh timeout per round. ``None`` disables the checks wait
        # (``update_branch_checks_timeout: 0``).
        if deadline is not None:
            self._deadline: float | None = deadline
        elif checks_timeout_s > 0:
            self._deadline = time.monotonic() + checks_timeout_s
        else:
            self._deadline = None
        self.head = ""
        self._checks = reader or _RequiredChecksReader(provider, repo, pr_number)

    def run(self) -> str:
        """Update while the PR is behind (at most ``_UPDATE_MAX_ROUNDS`` times); returns :attr:`head`."""
        pr = self.provider.get_pr(self.repo, self.pr_number)
        if self.bound_head and pr.head_sha and pr.head_sha != self.bound_head:
            raise _UpdateBranchError(_approval_stale_failure(self.pr_number, self.bound_head, pr.head_sha))
        for _ in range(_UPDATE_MAX_ROUNDS):
            self._ensure_own_head(pr)
            if conflicts_with_base(pr):
                raise _UpdateBranchError(
                    _conflict(self.repo, self.pr_number, t("steps.pr_merge.conflict_before_update"))
                )
            if not self._behind(pr):
                return self.head
            old_sha = self.head or self.bound_head or pr.head_sha
            behind = self._wait_for_checks(self._update(old_sha))
            if behind is None:
                return self.head
            pr = behind
        raise _UpdateBranchError(
            failed(
                t("steps.pr_merge.update_base_kept_moving", pr_number=self.pr_number, rounds=_UPDATE_MAX_ROUNDS),
                FailureKind.TRANSIENT,
            )
        )

    def _behind(self, pr: PullRequest) -> bool:
        if not (pr.head_sha and pr.base_ref):
            return False
        return bool(self.provider.compare(self.repo, pr.base_ref, pr.head_sha).behind_by)

    def _update(self, old_sha: str) -> PullRequest:
        """update-branch from ``old_sha``; returns the PR once the host reports the new head (then :attr:`head`)."""
        try:
            self.provider.update_branch(self.repo, self.pr_number, expected_head_sha=old_sha)
        except urllib.error.HTTPError as e:
            if e.code == _UPDATE_CONFLICT_STATUS:
                try:
                    current = self.provider.get_pr(self.repo, self.pr_number)
                except _HOST_ERRORS:
                    current = None
                if current is not None and current.head_sha and current.head_sha != old_sha:
                    raise _UpdateBranchError(_approval_stale_failure(self.pr_number, old_sha, current.head_sha)) from e
                why = t("steps.pr_merge.update_rejected", status=e.code)
                raise _UpdateBranchError(_conflict(self.repo, self.pr_number, why)) from e
            raise
        pr = wait_for_updated_pr(self.provider, self.repo, self.pr_number, old_sha, ctx=self._ctx)
        if pr is None:
            raise _UpdateBranchError(
                failed(
                    t(
                        "steps.pr_merge.pr_merge_after_update_branch",
                        pr_number=self.pr_number,
                        v2=_UPDATE_WAIT_TIMEOUT_S,
                    ),
                    FailureKind.TRANSIENT,
                )
            )
        own = verify_update_branch_head(self.provider, self.repo, self.pr_number, old_sha, pr.head_sha)
        if own is False:
            raise _UpdateBranchError(
                failed(
                    t(
                        "steps.pr_merge.update_head_unexpected",
                        pr_number=self.pr_number,
                        old=old_sha[:12],
                        head=(pr.head_sha or "?")[:12],
                    ),
                    FailureKind.OUTCOME,
                )
            )
        if own is True and self._ctx is not None:
            record_update_branch(self._ctx, old_sha, pr.head_sha)
        self.head = pr.head_sha  # the first new head: the commit update-branch created
        return pr

    def _wait_for_checks(self, pr: PullRequest) -> PullRequest | None:
        """Poll (until the step's shared checks deadline) while :attr:`head` still has outstanding checks.

        Pending means: the host blocks the PR (``mergeable_state``), the head's required checks are
        ``pending``/``missing``, or the base moved on (``behind`` — returned so the caller updates again).
        A red required check, a review blocker or a conflict fails at once (``outcome``); a host error is
        retried with backoff inside the wait. ``None``: merge now (nothing pending). On the deadline with a
        blocker still there the step fails ``transient``. ``None`` as deadline: no checks wait."""
        deadline = self._deadline
        backoff = _HostErrorBackoff()
        current: PullRequest | None = pr
        while True:
            if current is None:
                try:
                    current = self.provider.get_pr(self.repo, self.pr_number)
                except _HOST_ERRORS as e:
                    failure = self._host_error(e, backoff)
                    if failure is not None:
                        raise _UpdateBranchError(failure) from e
                    continue
            pr = current
            self._ensure_own_head(pr)
            if conflicts_with_base(pr):
                why = t("steps.pr_merge.not_mergeable_after_update_branch")
                raise _UpdateBranchError(_conflict(self.repo, self.pr_number, why))
            if pr.raw.get("mergeable_state") == _MERGEABLE_STATE_BEHIND:
                if deadline is not None and time.monotonic() >= deadline:
                    raise _UpdateBranchError(
                        _wait_timeout_failure(self.pr_number, self.checks_timeout_s, t("steps.pr_merge.blocker_behind"))
                    )
                return pr
            if deadline is None:
                return None
            try:
                checks = _checks_for_head(self._checks.read(), self.head)
            except _HOST_ERRORS as e:
                failure = self._host_error(e, backoff)
                if failure is not None:
                    raise _UpdateBranchError(failure) from e
                current = None
                continue
            backoff.reset()
            if checks is not None and checks.failed:
                raise _UpdateBranchError(
                    failed(
                        t(
                            "steps.pr_merge.update_checks_failed",
                            pr_number=self.pr_number,
                            head=self.head[:12],
                            checks=", ".join(checks.failed),
                        ),
                        FailureKind.OUTCOME,
                    )
                )
            review = _review_failure(self.pr_number, checks, pr)
            if review is not None:
                raise _UpdateBranchError(review)
            blocker = _pending_blocker(pr, checks)
            if not blocker:
                return None
            if time.monotonic() >= deadline:
                raise _UpdateBranchError(_wait_timeout_failure(self.pr_number, self.checks_timeout_s, blocker))
            _sleep_until(_UPDATE_CHECKS_POLL_INTERVAL_S, deadline, self._ctx)
            current = None

    def _host_error(self, e: Exception, backoff: _HostErrorBackoff) -> dict | None:
        """Retry after a host error inside the update wait; ``transient`` once the deadline passed."""
        if self._deadline is None:
            raise RuntimeError("PR update wait host error without a deadline")
        return _host_error_failure(e, self.pr_number, self.checks_timeout_s, self._deadline, backoff, self._ctx)

    def _ensure_own_head(self, pr: PullRequest) -> None:
        """A head other than the one update-branch created was pushed by someone else: never merge it."""
        if self.head and pr.head_sha != self.head:
            if self.bound_head:
                raise _UpdateBranchError(_approval_stale_failure(self.pr_number, self.head, pr.head_sha or "?"))
            raise _UpdateBranchError(
                failed(
                    t(
                        "steps.pr_merge.update_head_moved",
                        pr_number=self.pr_number,
                        expected=self.head[:12],
                        head=(pr.head_sha or "?")[:12],
                    ),
                    FailureKind.OUTCOME,
                )
            )


def _update_branch_if_behind(
    provider: Provider,
    repo: str,
    pr_number: int,
    checks_timeout_s: int = _UPDATE_CHECKS_WAIT_TIMEOUT_S,
    deadline: float | None = None,
    reader: _RequiredChecksReader | None = None,
    ctx: dict | None = None,
    bound_head: str = "",
) -> str:
    """Bring the PR branch up to the base if it is behind; returns the head to merge ("" = unchanged).

    ``bound_head``: the approved head; a different current head fails stale. When omitted, an approved head in
    ``ctx`` binds the update. See :class:`_BranchUpdate`; any failure raises :class:`_UpdateBranchError`."""
    bound = bound_head or approved_head(ctx, pr_number)
    return _BranchUpdate(provider, repo, pr_number, checks_timeout_s, deadline, reader, ctx, bound).run()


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
    breaking_mode = str(step.get(BREAKING_MISMATCH_KEY) or BREAKING_MISMATCH_DEFAULT).strip().lower()
    if breaking_mode not in _BREAKING_MISMATCH_MODES:
        return failed(
            t(
                "steps.pr_merge.breaking_mismatch_invalid",
                mode=breaking_mode,
                allowed=", ".join(_BREAKING_MISMATCH_MODES),
            ),
            FailureKind.ENVIRONMENT,
        )
    provider = get_provider(repo)
    raw = _substitute(str(step.get("pr") or ""), ctx).strip() or str(ctx.get("pr_number") or "").strip()
    if not raw.isdigit():
        # Mostly comes from the context (e.g. no PR created beforehand) — no environment error.
        return failed(t("steps.pr_merge.pr_merge_pr_number_cannot", raw=raw), FailureKind.UNKNOWN)
    pr_number = int(raw)
    emit = emit or (lambda _line: None)
    approval_head = approved_head(ctx, pr_number)
    merge = _QueueMerge(provider, repo, pr_number, step, emit, _trigger_head(ctx, pr_number), approval_head, ctx=ctx)
    res = _merge(merge, provider, repo, pr_number, step, method, queue_mode, ctx)
    if (
        res.get("ok")
        and not res.get("needs_approval")
        and res.get("verdict", VERDICT_MERGED) == VERDICT_MERGED
        and step.get(DELETE_BRANCH_KEY, True)
    ):
        res["summary"] += _delete_work_branch(ctx, provider, repo, pr_number, emit)
    return res


def _merge(
    merge: _QueueMerge,
    provider: Provider,
    repo: str,
    pr_number: int,
    step: dict,
    method: str,
    queue_mode: str,
    ctx: dict | None = None,
) -> dict:
    """Merge or enqueue the PR per ``queue_mode``; a direct merge's result has no verdict."""
    if queue_mode == QUEUE_ALWAYS:
        return merge.required()
    if queue_mode == QUEUE_AUTO:
        settled = merge.before_direct_merge()
        if settled is not None:
            return settled
    return _merge_directly(provider, repo, pr_number, step, method, queue_mode, merge, ctx)


def _delete_work_branch(ctx: dict, provider: Provider, repo: str, pr_number: int, emit: Emit) -> str:
    """After a confirmed merge: delete the run's work branch on the host and in the server repo (issue #558).

    Returns a note for the summary ("" = nothing to delete). Only the run's ``branch`` is deleted, and only when it
    is the merged PR's head in this repository (never a fork's branch, never another PR's) and — with a checkout to
    ask origin through — still at the merged head (a branch pushed again since is kept). The local branch and its
    tracking ref go too (:func:`~fabrikant.gitops.drop_merged_branch`). Failures are warnings.

    Never deleted, whatever the head match: the repository's default branch as the host reports it, the spec's
    configured base (``repo.branch``, and a ``base`` start variable naming it), and the merged PR's base branch.
    A manual run fills ``branch`` from ``repo.branch``, so a manual merge of a PR whose head *is* the base or
    default branch (a release PR ``main → release/x``) would otherwise delete that branch (issue #602)."""
    branch = str(ctx.get("branch") or "").strip()
    if not branch:
        return ""
    root = _checkout_root(ctx)
    try:
        pr = provider.get_pr(repo, pr_number)
        if pr.head_ref != branch or not pr.same_repository:
            return ""
        if branch in _never_delete_branches(ctx, provider, repo, pr):
            return _warn(
                emit, t("steps.pr_merge.branch_kept", branch=branch, detail=t("steps.pr_merge.branch_protected"))
            )
        if root is not None and gitops.remote_branch_head(root, branch) not in (None, pr.head_sha):
            return _warn(emit, t("steps.pr_merge.branch_kept", branch=branch, detail=t("steps.pr_merge.branch_moved")))
        provider.delete_branch(repo, branch)
    except (*_HOST_ERRORS, GitError) as e:
        return _warn(emit, t("steps.pr_merge.branch_kept", branch=branch, detail=str(e)[:300]))
    note = f" ({t('steps.pr_merge.branch_deleted', branch=branch)})"
    if root is not None:
        try:
            gitops.drop_merged_branch(root, branch)
        except GitError as e:
            note += _warn(emit, t("steps.pr_merge.local_branch_kept", branch=branch, detail=str(e)[:300]))
    return note


def _never_delete_branches(ctx: dict, provider: Provider, repo: str, pr: PullRequest) -> frozenset[str]:
    """Branches the post-merge deletion must never touch (issue #602), by explicit value only — never by
    branch-name convention: the merged PR's base branch, a ``base`` start variable, the spec's ``repo.branch``,
    and the repository's default branch as the host reports it (a host that does not report one, e.g. GitLab,
    contributes nothing; the PR base and the spec still guard)."""
    names = {pr.base_ref, str(ctx.get("base") or "").strip()}
    spec_repo = current_spec().get("repo")
    if isinstance(spec_repo, dict):
        names.add(str(spec_repo.get("branch") or "").strip())
    # A host that does not report a default branch (GitLab) contributes nothing — the other values still guard.
    with contextlib.suppress(HostingNotSupported):
        names.add(str(provider.default_branch(repo) or "").strip())
    return frozenset(name for name in names if name)


def _warn(emit: Emit, note: str) -> str:
    """Emit ``note`` as a warning; returns it as a summary suffix."""
    emit(f"  ⚠ {note}")
    return f" ({note})"


def _checkout_root(ctx: dict) -> Path | None:
    """Top of the run's git checkout with an ``origin`` remote (the workdir may be a subpath of it); None without."""
    workdir = str(ctx.get("workdir") or "")
    top = gitops.repo_toplevel(Path(workdir)) if workdir else None
    return top if top is not None and origin_url(top) else None


def _apply_update_branch(
    provider: Provider,
    repo: str,
    pr_number: int,
    approval_head: str,
    step: dict,
    checks_timeout_s: int,
    deadline: float | None,
    reader: _RequiredChecksReader,
    merge: _QueueMerge,
    ctx: dict | None,
) -> tuple[str, str, dict | None]:
    """Run the spec's ``update_branch`` before merging; returns (updated_head, note, failure)."""
    if not step.get("update_branch"):
        return "", "", None
    try:
        # merge only the head the update created (a later push by anyone else fails the step)
        updated_head = _update_branch_if_behind(provider, repo, pr_number, checks_timeout_s, deadline, reader, ctx)
        if updated_head and updated_head != approval_head:
            merge.accept_own_head(updated_head)
        return updated_head, "", None
    except HostingNotSupported:
        return "", t("steps.pr_merge.no_update_branch"), None
    except _UpdateBranchError as e:
        return "", "", e.failure
    except HostingRefused as e:
        # the adapter translated a rejected credential into the port error (ADR 0076)
        return "", "", failed(f"pr_merge: update-branch failed (HTTP {e.status})", FailureKind.ENVIRONMENT)
    except urllib.error.HTTPError as e:
        return "", "", failed(f"pr_merge: update-branch failed (HTTP {e.code})", classify_http(e.code, e.headers))


def _accepts_keyword(method: object, name: str) -> bool:
    """Whether ``method`` accepts keyword ``name`` (explicitly or via ``**kwargs``)."""
    try:
        parameters = inspect.signature(method).parameters.values()  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return any(
        p.kind is inspect.Parameter.VAR_KEYWORD
        or (p.name == name and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY))
        for p in parameters
    )


def _supports_commit_message(provider: Provider) -> bool:
    """Whether the provider's ``merge_pr`` accepts ``commit_title`` and ``commit_message``."""
    return _accepts_keyword(provider.merge_pr, "commit_title") and _accepts_keyword(provider.merge_pr, "commit_message")


def _mismatch_signature(pr_number: int, pr: PullRequest, found: list[tuple[Commit, BreakingInfo]]) -> str:
    """Identity of one checked breaking mismatch: PR, head and the breaking commits (in commit order)."""
    shas = ",".join(commit.sha for commit, _info in found)
    return f"{pr_number}:{pr.head_sha}:{shas}"


def _breaking_gate_what(pr_number: int, pr: PullRequest, found: list[tuple[Commit, BreakingInfo]]) -> str:
    """The decision request text for an unmarked PR with breaking commits (bounded to the subject limit).

    Entries are kept whole in commit order; commits that do not fit are named by an explicit remaining-count
    marker instead of slicing an entry (or the marker) off."""
    total = len(found)
    title = t("steps.pr_merge.breaking_ask_what_title", pr_number=pr_number, title=pr.title)
    heading = t("steps.pr_merge.breaking_ask_what_more", count=total)
    if len(title) + 1 + len(heading) > _BREAKING_REQUEST_MAX_CHARS:
        title = title[: max(0, _BREAKING_REQUEST_MAX_CHARS - len(heading) - 1)].rstrip()
    lines = [title] if title else []
    used = len(title)
    for index, (commit, info) in enumerate(found):
        footer = breaking.breaking_footer_text(commit, info)
        entry = t("steps.pr_merge.breaking_ask_what_commit", sha=commit.sha[:12], subject=info.subject, footer=footer)
        remaining = total - index
        marker = t("steps.pr_merge.breaking_ask_what_more", count=remaining - 1) if remaining > 1 else ""
        if used + 1 + len(entry) + (len(marker) + 1 if marker else 0) > _BREAKING_REQUEST_MAX_CHARS:
            lines.append(t("steps.pr_merge.breaking_ask_what_more", count=remaining))
            break
        lines.append(entry)
        used += 1 + len(entry)
    return "\n".join(lines)


def _breaking_ask_decision(
    pr_number: int,
    pr: PullRequest,
    found: list[tuple[Commit, BreakingInfo]],
    ctx: dict | None,
    note: Callable[[str], None],
) -> tuple[dict | None, str]:
    """The ``breaking_mismatch: ask`` case: a gate once per checked mismatch, or merge after an approval.

    Returns ``(result, summary_note)``: the ``needs_approval`` gate result, or ``None`` with the approval-note
    suffix when a human already approved this same mismatch as-is."""
    signature = _mismatch_signature(pr_number, pr, found)
    if ctx is not None and str(ctx.get(BREAKING_MISMATCH_CHECKED_CTX) or "") == signature:
        # Resumed after the human approved as-is: merge the unchanged PR text, record the note.
        approval_note = str(ctx.get("decision_note") or "").strip()
        note(t("steps.pr_merge.breaking_ask_approved", note=approval_note or "-"))
        return None, t("steps.pr_merge.breaking_ask_approved_note", note=approval_note or "-")
    if ctx is not None:
        ctx[BREAKING_MISMATCH_CHECKED_CTX] = signature
    message = t("steps.pr_merge.breaking_ask_paused", pr_number=pr_number)
    note(message)
    approval = {
        "what": _breaking_gate_what(pr_number, pr, found),
        "pr_title": pr.title,
        "head_sha": pr.head_sha,
    }
    return {"ok": True, "needs_approval": True, "approval": approval, "summary": message}, ""


def _breaking_check(
    provider: Provider,
    repo: str,
    pr_number: int,
    pr: PullRequest,
    step: dict,
    emit: Emit,
    ctx: dict | None = None,
) -> tuple[dict | None, str, str, list[str], str]:
    """Run the direct-squash breaking check; returns ``(result, title, message, report_lines, summary_note)``.

    ``result`` is a failed step result, a ``needs_approval`` gate result (``breaking_mismatch: ask``), or ``None``.
    ``summary_note`` is the approval-note suffix when a human approved the mismatch as-is."""
    report: list[str] = []

    def note(line: str) -> None:
        emit(line)
        report.append(line)

    try:
        commits = provider.pr_commits(repo, pr_number)
    except (*_HOST_ERRORS, HostingNotSupported, AttributeError) as e:
        note(t("steps.pr_merge.breaking_check_skipped", detail=str(e)[:200]))
        return None, pr.title, pr.body, report, ""
    found = breaking.breaking_commits(commits)
    pr_info = breaking.pr_text_breaking_info(pr.title, pr.body)
    listing = "; ".join(f"{c.sha[:12]} {info.subject}" for c, info in found)
    if found:
        note(t("steps.pr_merge.breaking_commits", commits=listing))
    else:
        note(t("steps.pr_merge.breaking_commits_none"))
    note(t("steps.pr_merge.breaking_pr_marked") if pr_info.breaks else t("steps.pr_merge.breaking_pr_unmarked"))
    if not found or pr_info.breaks:
        return None, pr.title, pr.body, report, ""
    mode = str(step.get(BREAKING_MISMATCH_KEY) or BREAKING_MISMATCH_DEFAULT).strip().lower()
    if mode == BREAKING_MISMATCH_FAIL:
        message = t("steps.pr_merge.breaking_mismatch_fail", commits=listing)
        note(message)
        return failed(message, FailureKind.OUTCOME), pr.title, pr.body, report, ""
    if mode == BREAKING_MISMATCH_COMMITS:
        title, marked = breaking.mark_subject_breaking(pr.title)
        if not marked:
            note(t("steps.pr_merge.breaking_title_unmarked", title=pr.title))
        body = breaking.append_breaking_footers(pr.body, breaking.breaking_footers(found))
        return None, title, body, report, ""
    if mode == BREAKING_MISMATCH_ASK:
        result, summary_note = _breaking_ask_decision(pr_number, pr, found, ctx, note)
        return result, pr.title, pr.body, report, summary_note
    note(t("steps.pr_merge.breaking_ignored", commits=listing))
    return None, pr.title, pr.body, report, ""


def _with_output(result: dict, text: str) -> dict:
    """Attach the breaking report to a step result when there is one."""
    if text:
        result["output"] = text
    return result


def _direct_squash_text(
    provider: Provider,
    repo: str,
    pr_number: int,
    current: PullRequest,
    step: dict,
    merge: _QueueMerge,
    *,
    commit_message_supported: bool,
    unsupported_warned: bool,
    ctx: dict | None = None,
) -> tuple[dict | None, dict[str, str | None], str, bool, str]:
    """Run the breaking check and prepare the squash title/message for one direct merge."""
    result, title, message, report, summary_note = _breaking_check(
        provider, repo, pr_number, current, step, merge.emit, ctx
    )
    report_text = "\n".join(report)
    if result is not None:
        result["output"] = report_text
        return result, {}, report_text, unsupported_warned, summary_note
    if commit_message_supported:
        return None, {"commit_title": title, "commit_message": message}, report_text, unsupported_warned, summary_note
    if not unsupported_warned:
        warning = t("steps.pr_merge.breaking_not_passed")
        merge.emit(warning)
        report_text = f"{report_text}\n{warning}" if report_text else warning
        unsupported_warned = True
    return None, {}, report_text, unsupported_warned, summary_note


def _merge_pr_once(
    provider: Provider,
    repo: str,
    pr_number: int,
    *,
    method: str,
    sha: str | None,
    approval_head: str,
    extra: dict[str, str | None],
    report_text: str,
    queue_mode: str,
    checks_timeout_s: int,
    deadline: float | None,
    merge: _QueueMerge,
    reader: _RequiredChecksReader,
    ctx: dict | None,
) -> tuple[PullRequest | None, dict | None, bool]:
    """Call ``merge_pr`` once; returns ``(result, failure, retry)``."""
    try:
        res = provider.merge_pr(repo, pr_number, method=method, sha=sha, **extra)
        return res, None, False
    except HostingRefused as e:
        # the adapter translated a rejected credential into the port error (ADR 0076)
        failure = failed(
            t("steps.pr_merge.pr_merge_merge_rejected_http", v1=e.status, detail=str(e)),
            FailureKind.ENVIRONMENT,
        )
        return None, _with_output(failure, report_text), False
    except urllib.error.HTTPError as e:
        detail = ""
        with contextlib.suppress(Exception):  # body read is best-effort
            detail = e.read().decode()[:300]
        expected = sha or approval_head
        if expected and e.code in (409, 422):
            with contextlib.suppress(*_HOST_ERRORS):
                current = provider.get_pr(repo, pr_number)
                if current.head_sha and current.head_sha != expected and not current.merged:
                    return None, _approval_stale_failure(pr_number, expected, current.head_sha), False
        if _is_queue_refusal(e.code, detail):
            if queue_mode == QUEUE_NEVER:
                return (
                    None,
                    failed(t("steps.pr_merge.queue_never_refused", pr_number=pr_number), FailureKind.ENVIRONMENT),
                    False,
                )
            return None, merge.after_refusal(), False
        if _is_checks_in_progress(e.code, detail) and deadline is not None:
            if time.monotonic() >= deadline:
                return (
                    None,
                    _wait_timeout_failure(pr_number, checks_timeout_s, t("steps.pr_merge.blocker_checks_in_progress")),
                    False,
                )
            # Inside the timeout: re-read the PR and its required checks before retrying — a check
            # that turned red fails here at once, green (or unreadable) retries the merge, still
            # pending/missing waits out the rest of the deadline in `_wait_before_merge`.
            _sleep_until(_UPDATE_CHECKS_POLL_INTERVAL_S, deadline, ctx)
            wait_failure, last_pr = _wait_before_merge(
                provider,
                repo,
                pr_number,
                deadline,
                None,
                reader,
                checks_timeout_s,
                expected_head=approval_head if sha == approval_head else "",
                ctx=ctx,
            )
            merge._read = last_pr
            if wait_failure is not None:
                return None, wait_failure, False
            return None, None, True
        failure = failed(
            t("steps.pr_merge.pr_merge_merge_rejected_http", v1=e.code, detail=detail),
            _merge_refusal(e),
        )
        return None, _with_output(failure, report_text), False


def _merge_directly(
    provider: Provider,
    repo: str,
    pr_number: int,
    step: dict,
    method: str,
    queue_mode: str,
    merge: _QueueMerge,
    ctx: dict | None = None,
) -> dict:
    """The direct merge (the behaviour without a merge queue); a merge-queue refusal hands over to the queue.

    Waiting for the required checks of the head being merged is the engine's job, with or without
    ``update_branch`` (bounded by ``update_branch_checks_timeout``): after an update-branch the
    :class:`_BranchUpdate` wait covers the created head; otherwise :func:`_wait_before_merge` polls here.
    A merge the host refuses because required checks are still in progress is retried within the same
    timeout instead of failing at once."""
    approval_head = approved_head(ctx, pr_number)
    checks_timeout = step.get(UPDATE_CHECKS_TIMEOUT_KEY)  # an int >= 0 (validated at spec load)
    checks_timeout_s = _UPDATE_CHECKS_WAIT_TIMEOUT_S if checks_timeout is None else int(checks_timeout)
    # One deadline for every checks wait of this step — the update-branch wait, the pre-merge wait and
    # any 405 retry wait share it (None = timeout 0: no waiting anywhere, a 405 fails at once).
    deadline = time.monotonic() + checks_timeout_s if checks_timeout_s > 0 else None
    reader = _RequiredChecksReader(provider, repo, pr_number)
    updated_head, note, failure = _apply_update_branch(
        provider, repo, pr_number, approval_head, step, checks_timeout_s, deadline, reader, merge, ctx
    )
    if failure is not None:
        return failure
    sha: str | None = updated_head or approval_head or None
    if not updated_head:
        # No head was created (and waited on) by an update-branch: wait for the current head's checks here.
        wait_failure, last_pr = _wait_before_merge(
            provider,
            repo,
            pr_number,
            deadline,
            merge._read,
            reader,
            checks_timeout_s,
            expected_head=approval_head,
            ctx=ctx,
        )
        merge._read = last_pr  # the freshest read (None after a failed poll read): never enqueue a stale head
        if wait_failure is not None:
            return wait_failure
    squash = method == "squash"
    commit_message_supported = squash and _supports_commit_message(provider)
    unsupported_warned = False
    report_text = ""
    summary_note = ""
    res: PullRequest | None = None
    while True:
        _ensure_not_canceled(ctx)
        current: PullRequest | None = None
        if squash or (approval_head and sha):
            try:
                current = provider.get_pr(repo, pr_number)
            except _HOST_ERRORS as e:
                return _host_failure(e, pr_number)
            if approval_head and sha and current.head_sha and current.head_sha != sha and not current.merged:
                return _approval_stale_failure(pr_number, sha, current.head_sha)
        extra: dict[str, str | None] = {}
        if squash:
            assert current is not None  # read just above for every direct squash merge
            failure, extra, report_text, unsupported_warned, summary_note = _direct_squash_text(
                provider,
                repo,
                pr_number,
                current,
                step,
                merge,
                commit_message_supported=commit_message_supported,
                unsupported_warned=unsupported_warned,
                ctx=ctx,
            )
            if failure is not None:
                return failure
        res, failure, retry = _merge_pr_once(
            provider,
            repo,
            pr_number,
            method=method,
            sha=sha,
            approval_head=approval_head,
            extra=extra,
            report_text=report_text,
            queue_mode=queue_mode,
            checks_timeout_s=checks_timeout_s,
            deadline=deadline,
            merge=merge,
            reader=reader,
            ctx=ctx,
        )
        if failure is not None:
            return failure
        if retry:
            continue
        break
    assert res is not None
    if res.raw.get("merged") is False:
        failure = failed(
            t("steps.pr_merge.pr_merge_pr_not_merged", pr_number=pr_number, v2=res.raw.get("message", "?")),
            FailureKind.OUTCOME,
        )
        return _with_output(failure, report_text)
    out = {
        "ok": True,
        "summary": t("steps.pr_merge.pr_merge_merged", pr_number=pr_number, method=method, url=res.url, note=note)
        + summary_note,
    }
    return _with_output(out, report_text)


# ---------------------------------------------------------------- merge queue (issue #399)


def _is_queue_refusal(status: int, detail: str) -> bool:
    """GitHub's answer to a direct merge into a branch that requires a merge queue."""
    return status == _QUEUE_REFUSAL_STATUS and _QUEUE_REFUSAL_TEXT in detail.lower()


def _is_checks_in_progress(status: int, detail: str) -> bool:
    """GitHub's HTTP 405 for a merge whose required checks are still running (or not yet reported):
    "2 of 7 required status checks are in progress" / 'Required status check "test" is expected.'"""
    text = detail.lower()
    return (
        status == _QUEUE_REFUSAL_STATUS
        and "required status check" in text
        and ("in progress" in text or "is expected" in text)
    )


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
    return str(approved_head(ctx, pr_number) or ctx.get(VERIFIED_HEAD_CTX) or ctx.get("pr_head_sha") or "").strip()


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


class _QueueMerge:
    """The merge-queue path of one ``pr_merge`` step: detect the queue, then enqueue or report the queue's state."""

    def __init__(
        self,
        provider: Provider,
        repo: str,
        pr_number: int,
        step: dict,
        emit: Emit,
        expected_head: str = "",
        approved_head: str = "",
        ctx: dict | None = None,
    ):
        self.provider, self.repo, self.pr_number, self.step, self.emit = provider, repo, pr_number, step, emit
        self.expected_head = expected_head  # the trigger's head ("" = the head the host reports now)
        self.approved_head = approved_head  # an approval binds the queue to exactly this head (#620)
        self._ctx = ctx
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

    def _check_breaking_before_queue(self, pr: PullRequest) -> tuple[dict | None, str, str]:
        """Run the breaking-marker check before enqueueing: ``(result, report_text, summary_note)``.

        The queue builds its squash commit from the PR title, so with ``breaking_mismatch: commits`` the PR title
        is edited to carry ``!`` before enqueueing; the log notes that the body and its footers could not be set.
        A failed edit is an ``outcome`` failure and nothing is enqueued."""
        result, title, body, report, summary_note = _breaking_check(
            self.provider, self.repo, self.pr_number, pr, self.step, self.emit, self._ctx
        )
        if result is not None:
            return _with_output(result, "\n".join(report)), "", summary_note
        mode = str(self.step.get(BREAKING_MISMATCH_KEY) or BREAKING_MISMATCH_DEFAULT).strip().lower()
        if mode == BREAKING_MISMATCH_COMMITS and (title != pr.title or body != pr.body):
            if title != pr.title:
                try:
                    self.provider.edit_pr(self.repo, self.pr_number, title=title)
                except _HOST_ERRORS as e:
                    message = t(
                        "steps.pr_merge.queue_breaking_title_edit_failed",
                        pr_number=self.pr_number,
                        detail=str(e)[:300],
                    )
                    self.emit(message)
                    report.append(message)
                    return _with_output(failed(message, FailureKind.OUTCOME), "\n".join(report)), "", summary_note
            note_line = t("steps.pr_merge.queue_breaking_body_not_set")
            self.emit(note_line)
            report.append(note_line)
        return None, "\n".join(report), summary_note

    def enqueue(self, pr: PullRequest, queue: MergeQueue, *, cached: bool = False) -> dict:
        """Idempotent: a merged PR is confirmed, a queued one left alone, a removed head reported; else enqueue.

        Before enqueueing, runs the same breaking-marker check and ``breaking_mismatch`` decision as a direct
        merge (a PR already queued or merged is reported without the check). ``cached``: ``queue`` may be stale;
        a rejected enqueue then raises :class:`_StaleQueue` instead of failing."""
        notes = self._notes(queue)
        try:
            status = self.provider.merge_queue_status(self.repo, self.pr_number)
        except _HOST_ERRORS as e:
            return _host_failure(e, self.pr_number)
        n = self.pr_number
        if status.merged:
            return self._passed(t("steps.pr_merge.queue_merged", pr_number=n), VERDICT_MERGED)
        if status.entry is not None:
            for actual in (status.entry.head_sha, pr.head_sha):
                if (failure := self._head_moved_failure(actual)) is not None:
                    return failure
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
        if (failure := self._head_moved_failure(pr.head_sha)) is not None:
            return failure
        breaking_failure, report_text, summary_note = self._check_breaking_before_queue(pr)
        if breaking_failure is not None:
            return breaking_failure
        _ensure_not_canceled(self._ctx)
        try:
            entry = self.provider.enqueue_pr(self.repo, n, expected_head_sha=pr.head_sha)
        except EnqueueRejected as e:
            if cached:
                raise _StaleQueue(e.detail) from e
            return _with_output(
                failed(t("steps.pr_merge.queue_rejected", pr_number=n, detail=e.detail[:300]), FailureKind.OUTCOME),
                report_text,
            )
        except _HOST_ERRORS as e:
            return _with_output(_host_failure(e, n), report_text)
        text = t("steps.pr_merge.queue_queued", pr_number=n, position=_position(entry.position))
        return _with_output(self._passed(f"{text}{notes}{summary_note} {pr.url}".rstrip(), VERDICT_QUEUED), report_text)

    def _head_moved_failure(self, actual: str) -> dict | None:
        """A failure when ``actual`` is a known head other than the bound one (``None``: no binding or no head)."""
        expected = self.expected_head or self.approved_head
        if not expected or not actual or expected == actual:
            return None
        if self.approved_head:
            return _approval_stale_failure(self.pr_number, expected, actual)
        return failed(
            t(
                "steps.pr_merge.queue_head_moved",
                pr_number=self.pr_number,
                expected=expected[:12],
                head=actual[:12],
            ),
            FailureKind.OUTCOME,
        )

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
