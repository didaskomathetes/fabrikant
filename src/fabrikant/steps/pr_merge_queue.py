"""Merge-queue detection, cache, enqueue and verdicts for ``pr_merge``.

Extracted from :mod:`fabrikant.steps.pr_merge`; names are re-exported there and the
shared queue cache and collaborators resolve through that facade.
"""

from __future__ import annotations

import threading
import time
import urllib.error
from types import ModuleType

from ..failures import classify_http, failed
from ..hosting import HostingRefused, MergeQueue, MergeQueueStatus, Provider, PullRequest
from ..hosting.base import EnqueueRejected, HostingNotSupported
from ..i18n import t
from ..runmodel import FailureKind
from .pr_merge_update import _HOST_ERRORS, Emit

QUEUE_AUTO, QUEUE_ALWAYS, QUEUE_NEVER = "auto", "always", "never"
_QUEUE_MODES = (QUEUE_AUTO, QUEUE_ALWAYS, QUEUE_NEVER)
_QUEUE_CACHE_TTL_S = 600  # a ruleset change takes effect within this time
# Step verdicts on the merge-queue path (run record, UI badge, run search); the direct merge reports none.
VERDICT_QUEUED, VERDICT_MERGED, VERDICT_REMOVED = "queued", "merged", "removed"
# Context variable: a head of the trigger's PR that this run pushed itself and then checked (a `pr_review` fix round
# it approved). The merge queue accepts it in place of the trigger's `pr_head_sha` (see `_trigger_head`).
VERIFIED_HEAD_CTX = "pr_verified_head_sha"


def _pm() -> ModuleType:
    """The :mod:`fabrikant.steps.pr_merge` facade, resolved lazily (it imports this module)."""
    from . import pr_merge

    return pr_merge


# Merge queue per (provider, repo, branch): (expiry on the monotonic clock, queue or None = merges go directly).
_queue_cache: dict[tuple[str, str, str], tuple[float, MergeQueue | None]] = {}
_queue_cache_lock = threading.Lock()


class _StaleQueue(Exception):
    """An enqueue into a cached (possibly outdated) merge queue was rejected; ``detail`` is the host's message."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _provider_key(provider: Provider) -> str:
    # duck-typed plugin hosts may lack `name` (hosting.compat wraps them only where get_provider builds them)
    return str(getattr(provider, "name", "") or type(provider).__name__)


def _cache_key(provider: Provider, repo: str, branch: str) -> tuple[str, str, str]:
    return (_provider_key(provider), repo.lower(), branch)


def _cached_queue(provider: Provider, repo: str, branch: str) -> tuple[bool, MergeQueue | None]:
    """(known, queue) from the cache; an expired entry is unknown."""
    with _pm()._queue_cache_lock:
        hit = _pm()._queue_cache.get(_cache_key(provider, repo, branch))
    if hit is None or hit[0] <= time.monotonic():
        return False, None
    return True, hit[1]


def _remember_queue(provider: Provider, repo: str, branch: str, queue: MergeQueue | None) -> None:
    with _pm()._queue_cache_lock:
        _pm()._queue_cache[_cache_key(provider, repo, branch)] = (time.monotonic() + _pm()._QUEUE_CACHE_TTL_S, queue)


def _forget_queue(provider: Provider, repo: str, branch: str) -> None:
    with _pm()._queue_cache_lock:
        _pm()._queue_cache.pop(_cache_key(provider, repo, branch), None)


def _repo_has_known_queue(provider: Provider, repo: str) -> bool:
    """Whether a branch of ``repo`` is known (cached, unexpired) to require a merge queue — without a request."""
    now = time.monotonic()
    name, slug = _provider_key(provider), repo.lower()
    with _pm()._queue_cache_lock:
        return any(
            k[0] == name and k[1] == slug and v[0] > now and v[1] is not None for k, v in _pm()._queue_cache.items()
        )


def clear_queue_cache() -> None:
    """Forget every detected merge queue (tests; a changed ruleset otherwise applies after the TTL)."""
    with _pm()._queue_cache_lock:
        _pm()._queue_cache.clear()


def detect_merge_queue(provider: Provider, repo: str, branch: str) -> MergeQueue | None:
    """The merge queue ``branch`` requires (``None``: none), cached per repo and branch for a short time.

    Raises what the host raises (:class:`HostingNotSupported` on a host without merge queues)."""
    known, queue = _cached_queue(provider, repo, branch)
    if not known:
        queue = provider.merge_queue(repo, branch)
        _remember_queue(provider, repo, branch, queue)
    return queue


def _trigger_head(ctx: dict, pr_number: int) -> str:
    """The checked head the run may bind a merge to for ``pr_number`` ("" for another PR or no checked head).

    Precedence, shared by the merge-queue and direct paths: a gate-approved head (advanced through the run's own
    update-branch edges), then a head this run pushed itself and checked again (:data:`VERIFIED_HEAD_CTX`, set by an
    approving ``pr_review`` after its fix rounds), then the trigger's ``pr_head_sha`` (advanced through the run's own
    update-branch edges). The trigger head was judged by earlier steps (checks, gates), so a push after the trigger
    must not be merged or queued in its place. A head someone else pushed is never a checked head of this run."""
    if str(ctx.get("pr_number") or "").strip() != str(pr_number):
        return ""
    head = str(
        _pm().approved_head(ctx, pr_number) or ctx.get(VERIFIED_HEAD_CTX) or ctx.get("pr_head_sha") or ""
    ).strip()
    return _pm().advance_update_branch_head(head, ctx.get(_pm().UPDATE_BRANCH_EDGES_CTX))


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
            queue = _pm().detect_merge_queue(self.provider, self.repo, pr.base_ref)
        except _HOST_ERRORS as e:
            return _pm()._host_failure(e, self.pr_number)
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
        if self.step.get("update_branch") or _pm()._repo_has_known_queue(self.provider, self.repo):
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
                queue = _pm().detect_merge_queue(self.provider, self.repo, pr.base_ref)
            else:
                known, queue = _pm()._cached_queue(self.provider, self.repo, pr.base_ref)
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
        _pm()._forget_queue(self.provider, self.repo, pr.base_ref)
        try:
            queue = _pm().detect_merge_queue(self.provider, self.repo, pr.base_ref)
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
                return _pm()._host_failure(e, self.pr_number)
        try:
            queue = self.provider.merge_queue(self.repo, pr.base_ref) or MergeQueue()
        except _HOST_ERRORS:
            queue = MergeQueue()  # the refusal is proof enough; only the queue's merge method stays unknown
        _pm()._remember_queue(self.provider, self.repo, pr.base_ref, queue)
        return self.enqueue(pr, queue)

    def _check_breaking_before_queue(self, pr: PullRequest) -> tuple[dict | None, str, str]:
        """Run the breaking-marker check before enqueueing: ``(result, report_text, summary_note)``.

        The queue builds its squash commit from the PR title, so with ``breaking_mismatch: commits`` the PR title
        is edited to carry ``!`` before enqueueing; the log notes that the body and its footers could not be set.
        A failed edit is an ``outcome`` failure and nothing is enqueued."""
        result, title, body, report, summary_note = _pm()._breaking_check(
            self.provider, self.repo, self.pr_number, pr, self.step, self.emit, self._ctx
        )
        if result is not None:
            return _pm()._with_output(result, "\n".join(report)), "", summary_note
        mode = str(self.step.get(_pm().BREAKING_MISMATCH_KEY) or _pm().BREAKING_MISMATCH_DEFAULT).strip().lower()
        if mode == _pm().BREAKING_MISMATCH_COMMITS and (title != pr.title or body != pr.body):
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
                    return _pm()._with_output(failed(message, FailureKind.OUTCOME), "\n".join(report)), "", summary_note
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
        status, failure = self._queue_status()
        if failure is not None:
            return failure
        settled = self._settled_verdict(status, pr, notes)  # type: ignore[arg-type]
        if settled is not None:
            return settled
        return self._enqueue_new(pr, notes, cached=cached)

    def _queue_status(self) -> tuple[MergeQueueStatus | None, dict | None]:
        try:
            return self.provider.merge_queue_status(self.repo, self.pr_number), None
        except _HOST_ERRORS as e:
            return None, _pm()._host_failure(e, self.pr_number)

    def _settled_verdict(self, status: MergeQueueStatus, pr: PullRequest, notes: str) -> dict | None:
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
        return None

    def _enqueue_new(self, pr: PullRequest, notes: str, *, cached: bool) -> dict:
        n = self.pr_number
        if not pr.head_sha:
            return failed(t("steps.pr_merge.queue_no_head", pr_number=n), FailureKind.UNKNOWN)
        if (failure := self._head_moved_failure(pr.head_sha)) is not None:
            return failure
        breaking_failure, report_text, summary_note = self._check_breaking_before_queue(pr)
        if breaking_failure is not None:
            return breaking_failure
        _pm()._ensure_not_canceled(self._ctx)
        try:
            entry = self.provider.enqueue_pr(self.repo, n, expected_head_sha=pr.head_sha)
        except EnqueueRejected as e:
            if cached:
                raise _StaleQueue(e.detail) from e
            return _pm()._with_output(
                failed(t("steps.pr_merge.queue_rejected", pr_number=n, detail=e.detail[:300]), FailureKind.OUTCOME),
                report_text,
            )
        except _HOST_ERRORS as e:
            return _pm()._with_output(_pm()._host_failure(e, n), report_text)
        text = t("steps.pr_merge.queue_queued", pr_number=n, position=_position(entry.position))
        return _pm()._with_output(
            self._passed(f"{text}{notes}{summary_note} {pr.url}".rstrip(), VERDICT_QUEUED), report_text
        )

    def _head_moved_failure(self, actual: str) -> dict | None:
        """A failure when ``actual`` is a known head other than the bound one (``None``: no binding or no head)."""
        expected = self.expected_head or self.approved_head
        if not expected or not actual or expected == actual:
            return None
        if self.approved_head:
            return _pm()._approval_stale_failure(self.pr_number, expected, actual)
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
            _pm()._warn(self.emit, note)
        return "".join(f" ({note})" for note in notes)

    @staticmethod
    def _passed(summary: str, verdict: str) -> dict:
        return {"ok": True, "summary": summary, "verdict": verdict}


def _position(position: int | None) -> str:
    return str(position) if position is not None else "?"
