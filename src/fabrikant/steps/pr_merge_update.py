"""Update-branch, approved-head binding and bounded merge waits for ``pr_merge``.

Extracted from :mod:`fabrikant.steps.pr_merge`; names are re-exported there and
collaborators (patched constants, host faces) are resolved through that facade.
"""

from __future__ import annotations

import time
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType

from .. import cancellation
from ..failures import failed
from ..hosting import HostingNotSupported, Provider, PullRequest, RequiredChecks
from ..hosting.base import HostingError, HostingRefused
from ..i18n import t
from ..runmodel import FailureKind

_UPDATE_CONFLICT_STATUS = 422  # update-branch: merge conflict or stale expected_head_sha
_UPDATE_WAIT_TIMEOUT_S = 120  # GitHub recomputes head/mergeability asynchronously after update-branch
_UPDATE_POLL_INTERVAL_S = 3
_UPDATE_CHECKS_WAIT_TIMEOUT_S = 1800  # required checks on the new head (CI duration; step-overridable)
_UPDATE_CHECKS_POLL_INTERVAL_S = 15  # checks take minutes; polling every few seconds only burns API quota
_UPDATE_MAX_ROUNDS = 3  # update-branch calls per step: the base may move on while the checks of an update run
UPDATE_CHECKS_TIMEOUT_KEY = "update_branch_checks_timeout"  # step key (validated at spec load, see specs.py)
#: The PR head a run gate (approval, approval_when, human_gate, tier) was approved for (#620): ``pr_merge`` merges
#: exactly this head (or the update-branch commit made from it), so a push between approval and merge never lands.
APPROVED_HEAD_CTX = "pr_approved_head_sha"
#: The PR the approved head belongs to: carried with the binding instead of inferring it from the mutable ``pr_number``
#: variable a later step can change.
APPROVED_HEAD_NUMBER_CTX = "pr_approved_head_number"
#: Heads this run's own ``update-branch`` calls created, as ``old>new`` edges (comma-separated): a retry gate reuses
#: an approval across a head that differs only by these mechanical merges (#745).
UPDATE_BRANCH_EDGES_CTX = "pr_update_branch_edges"


def _pm() -> ModuleType:
    """The :mod:`fabrikant.steps.pr_merge` facade, resolved lazily (it imports this module)."""
    from . import pr_merge

    return pr_merge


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


def _head_moved_failure(pr_number: int, expected: str, actual: str, *, approved: bool) -> dict:
    """A bound head (gate-approved or checked by this run) moved: ``outcome`` naming both heads, never a merge."""
    if approved:
        return _approval_stale_failure(pr_number, expected, actual)
    return failed(
        t(
            "steps.pr_merge.checked_head_moved",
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
    deadline = time.monotonic() + _pm()._UPDATE_WAIT_TIMEOUT_S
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
        _sleep_until(_pm()._UPDATE_POLL_INTERVAL_S, deadline, ctx)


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
        self._next = _pm()._UPDATE_HOST_ERROR_BACKOFF_S

    def reset(self) -> None:
        self._next = _pm()._UPDATE_HOST_ERROR_BACKOFF_S

    def next(self) -> float:
        delay = self._next
        self._next = min(delay * 2, _pm()._UPDATE_HOST_ERROR_BACKOFF_MAX_S) if delay > 0 else 0.0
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
            timeout=int(timeout_s if timeout_s is not None else _pm()._UPDATE_CHECKS_WAIT_TIMEOUT_S),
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
                timeout=int(timeout_s if timeout_s is not None else _pm()._UPDATE_CHECKS_WAIT_TIMEOUT_S),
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


@dataclass(frozen=True)
class _MergeWaitConfig:
    """Per-caller differences of a bounded merge wait (shared by the pre-merge and post-update paths).

    ``head_failure`` pins the head being merged (pre-merge expected/approved head, post-update own head),
    ``checks_head`` selects the head whose checks are read, ``checks_failed`` formats a red-checks failure,
    ``merged_succeeds`` stops on an already-merged PR, ``behind_returns`` returns a behind PR for another
    update instead of waiting on it as a blocker, and ``conflict_message`` is the conflict failure text."""

    repo: str
    pr_number: int
    timeout_s: int | None
    deadline: float | None
    ctx: dict | None
    conflict_message: str
    include_behind: bool
    behind_returns: bool
    merged_succeeds: bool
    head_failure: Callable[[PullRequest], dict | None]
    checks_head: Callable[[PullRequest], str]
    checks_failed: Callable[[PullRequest, RequiredChecks], dict]


@dataclass
class _MergeWaitResult:
    """Result of a bounded merge wait: a finished failure, the freshest PR read, whether it is behind
    its base (the caller must update-branch again before merging), and the host error that ended it, if any."""

    failure: dict | None = None
    pr: PullRequest | None = None
    behind: bool = False
    cause: Exception | None = None


def _wait_host_error(
    e: Exception,
    pr_number: int,
    timeout_s: int | None,
    deadline: float | None,
    backoff: _HostErrorBackoff,
    ctx: dict | None,
) -> dict | None:
    """Back off after a host error inside a bounded wait; ``transient`` once the deadline passed.

    A wait without a deadline never reaches a host error (it returns before waiting on checks); raising here
    guards that invariant instead of looping forever."""
    if deadline is None:
        raise RuntimeError("PR update wait host error without a deadline")
    return _host_error_failure(e, pr_number, timeout_s, deadline, backoff, ctx)


def _wait_fetch_pr(
    provider: Provider,
    config: _MergeWaitConfig,
    current: PullRequest | None,
    backoff: _HostErrorBackoff,
) -> tuple[PullRequest | None, dict | None, Exception | None]:
    """The PR to classify next: ``current`` when known, else a fresh read retried with backoff on host errors.

    ``(None, None, None)`` means the error was backed off (slept) and the caller polls again. A finished failure
    comes with the host error that caused it (``None`` when it timed out without one for the caller to chain)."""
    if current is not None:
        return current, None, None
    try:
        return provider.get_pr(config.repo, config.pr_number), None, None
    except _HOST_ERRORS as e:
        failure = _wait_host_error(e, config.pr_number, config.timeout_s, config.deadline, backoff, config.ctx)
        return None, failure, e if failure is not None else None


def _wait_pr_result(pr: PullRequest, config: _MergeWaitConfig) -> _MergeWaitResult | None:
    """Classify the PR itself (merged, head binding, conflict, behind) before the checks wait; ``None`` = continue."""
    if config.merged_succeeds and pr.merged:
        return _MergeWaitResult(pr=pr)
    head_failure = config.head_failure(pr)
    if head_failure is not None:
        return _MergeWaitResult(failure=head_failure, pr=pr)
    if conflicts_with_base(pr):
        return _MergeWaitResult(
            failure=_conflict(config.repo, config.pr_number, config.conflict_message),
            pr=pr,
        )
    if config.behind_returns and pr.raw.get("mergeable_state") == _MERGEABLE_STATE_BEHIND:
        deadline = config.deadline
        if deadline is not None and time.monotonic() >= deadline:
            return _MergeWaitResult(
                failure=_wait_timeout_failure(config.pr_number, config.timeout_s, t("steps.pr_merge.blocker_behind")),
                pr=pr,
            )
        return _MergeWaitResult(pr=pr, behind=True)
    return None


def _wait_checks_failure(pr: PullRequest, checks: RequiredChecks | None, config: _MergeWaitConfig) -> dict | None:
    """The immediate ``outcome`` failure for red required checks or a review blocker, if any."""
    if checks is not None and checks.failed:
        return config.checks_failed(pr, checks)
    return _review_failure(config.pr_number, checks, pr)


def _wait_checks_result(
    pr: PullRequest,
    config: _MergeWaitConfig,
    reader: _RequiredChecksReader,
    backoff: _HostErrorBackoff,
    deadline: float,
) -> _MergeWaitResult | None:
    """Read and classify the PR's checks; ``None`` = slept (host error or pending blocker), poll again."""
    try:
        checks = _checks_for_head(reader.read(), config.checks_head(pr))
    except _HOST_ERRORS as e:
        failure = _wait_host_error(e, config.pr_number, config.timeout_s, deadline, backoff, config.ctx)
        if failure is not None:
            return _MergeWaitResult(failure=failure, pr=pr, cause=e)
        return None
    backoff.reset()
    failure = _wait_checks_failure(pr, checks, config)
    if failure is not None:
        return _MergeWaitResult(failure=failure, pr=pr)
    blocker = _pending_blocker(pr, checks, include_behind=config.include_behind)
    if not blocker:
        return _MergeWaitResult(pr=pr)
    if time.monotonic() >= deadline:
        return _MergeWaitResult(failure=_wait_timeout_failure(config.pr_number, config.timeout_s, blocker), pr=pr)
    _sleep_until(_pm()._UPDATE_CHECKS_POLL_INTERVAL_S, deadline, config.ctx)
    return None


def _run_merge_wait(
    provider: Provider,
    reader: _RequiredChecksReader,
    initial_pr: PullRequest | None,
    config: _MergeWaitConfig,
) -> _MergeWaitResult:
    """The one bounded wait loop: host-error retry/backoff, head/conflict/checks/review classification,
    deadline timeout and cancel-aware polling shared by the pre-merge and post-update waits."""
    current = initial_pr
    backoff = _HostErrorBackoff()
    while True:
        current, failure, cause = _wait_fetch_pr(provider, config, current, backoff)
        if failure is not None:
            return _MergeWaitResult(failure=failure, cause=cause)
        if current is None:
            continue
        result = _wait_pr_result(current, config)
        if result is not None:
            return result
        deadline = config.deadline
        if deadline is None:
            return _MergeWaitResult(pr=current)
        result = _wait_checks_result(current, config, reader, backoff, deadline)
        if result is not None:
            return result
        current = None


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
    *,
    expected_approved: bool | None = None,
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
    ``expected_head`` pins the commit being merged: a different current head fails ``outcome`` naming both heads
    (approval stale when ``expected_approved`` is not ``False``, checked-head moved otherwise).
    ``last_pr`` is the freshest PR read (``known_pr`` when never re-read, ``None`` when a read failed):
    the caller keeps it as the current read so a merge-queue refusal enqueues the head this wait ended on."""
    if deadline is None:
        return None, known_pr
    reader = reader or _RequiredChecksReader(provider, repo, pr_number)

    def head_failure(pr: PullRequest) -> dict | None:
        if expected_head and pr.head_sha and pr.head_sha != expected_head:
            return _head_moved_failure(pr_number, expected_head, pr.head_sha, approved=expected_approved is not False)
        return None

    def checks_failed(pr: PullRequest, checks: RequiredChecks) -> dict:
        return failed(
            t(
                "steps.pr_merge.checks_failed",
                pr_number=pr_number,
                head=(pr.head_sha or checks.head_sha)[:12],
                checks=", ".join(checks.failed),
            ),
            FailureKind.OUTCOME,
        )

    config = _MergeWaitConfig(
        repo=repo,
        pr_number=pr_number,
        timeout_s=timeout_s,
        deadline=deadline,
        ctx=ctx,
        conflict_message=t("steps.pr_merge.conflict_with_base"),
        include_behind=True,
        behind_returns=False,
        merged_succeeds=True,
        head_failure=head_failure,
        checks_head=lambda pr: pr.head_sha,
        checks_failed=checks_failed,
    )
    result = _run_merge_wait(provider, reader, known_pr, config)
    return result.failure, result.pr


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
        approved: bool = True,
    ) -> None:
        self.provider, self.repo, self.pr_number = provider, repo, pr_number
        self.bound_head = bound_head
        self.approved = approved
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
            raise _UpdateBranchError(
                _head_moved_failure(self.pr_number, self.bound_head, pr.head_sha, approved=self.approved)
            )
        for _ in range(_pm()._UPDATE_MAX_ROUNDS):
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
                t("steps.pr_merge.update_base_kept_moving", pr_number=self.pr_number, rounds=_pm()._UPDATE_MAX_ROUNDS),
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
                    raise _UpdateBranchError(
                        _head_moved_failure(self.pr_number, old_sha, current.head_sha, approved=self.approved)
                    ) from e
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
                        v2=_pm()._UPDATE_WAIT_TIMEOUT_S,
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
        config = _MergeWaitConfig(
            repo=self.repo,
            pr_number=self.pr_number,
            timeout_s=self.checks_timeout_s,
            deadline=self._deadline,
            ctx=self._ctx,
            conflict_message=t("steps.pr_merge.not_mergeable_after_update_branch"),
            include_behind=False,
            behind_returns=True,
            merged_succeeds=False,
            head_failure=self._own_head_failure,
            checks_head=lambda _pr: self.head,
            checks_failed=self._update_checks_failed,
        )
        result = _run_merge_wait(self.provider, self._checks, pr, config)
        if result.failure is not None:
            if result.cause is not None:
                raise _UpdateBranchError(result.failure) from result.cause
            raise _UpdateBranchError(result.failure)
        return result.pr if result.behind else None

    def _update_checks_failed(self, _pr: PullRequest, checks: RequiredChecks) -> dict:
        """A red required check on the head this update-branch created (``outcome``)."""
        return failed(
            t(
                "steps.pr_merge.update_checks_failed",
                pr_number=self.pr_number,
                head=self.head[:12],
                checks=", ".join(checks.failed),
            ),
            FailureKind.OUTCOME,
        )

    def _own_head_failure(self, pr: PullRequest) -> dict | None:
        """Failure when a head other than the one update-branch created was pushed by someone else."""
        if not self.head or pr.head_sha == self.head:
            return None
        if self.bound_head:
            return _head_moved_failure(self.pr_number, self.head, pr.head_sha or "?", approved=self.approved)
        return failed(
            t(
                "steps.pr_merge.update_head_moved",
                pr_number=self.pr_number,
                expected=self.head[:12],
                head=(pr.head_sha or "?")[:12],
            ),
            FailureKind.OUTCOME,
        )

    def _ensure_own_head(self, pr: PullRequest) -> None:
        """A head other than the one update-branch created was pushed by someone else: never merge it."""
        failure = self._own_head_failure(pr)
        if failure is not None:
            raise _UpdateBranchError(failure)


def _update_branch_if_behind(
    provider: Provider,
    repo: str,
    pr_number: int,
    checks_timeout_s: int | None = None,
    deadline: float | None = None,
    reader: _RequiredChecksReader | None = None,
    ctx: dict | None = None,
    bound_head: str = "",
) -> str:
    """Bring the PR branch up to the base if it is behind; returns the head to merge ("" = unchanged).

    ``bound_head``: an explicit bound head (an approved head); a different current head fails stale. When omitted,
    the approved head in ``ctx`` binds the update, else the head the run checked for this PR (verified fix push or
    trigger head). See :class:`_BranchUpdate`; any failure raises :class:`_UpdateBranchError`."""
    timeout_s = _pm()._UPDATE_CHECKS_WAIT_TIMEOUT_S if checks_timeout_s is None else checks_timeout_s
    approved = approved_head(ctx, pr_number)
    bound = bound_head or approved or _pm()._trigger_head(ctx or {}, pr_number)
    return _BranchUpdate(
        provider, repo, pr_number, timeout_s, deadline, reader, ctx, bound, approved=bool(bound_head or approved)
    ).run()
