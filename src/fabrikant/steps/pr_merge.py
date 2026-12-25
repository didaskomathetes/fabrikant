"""Step: pr_merge — merge a PR (developer token, default squash).

Dual-identity pipeline (ADR 0010): the app (developer) merges after the
reviewer approval. Branch protection ("require 1 review") is thus the
hard merge gate, which GitHub itself enforces.

The step's implementation is split across sibling modules: update-branch/waits and
approved-head binding (:mod:`fabrikant.steps.pr_merge_update`), merge queues
(:mod:`fabrikant.steps.pr_merge_queue`) and direct merge + branch cleanup
(:mod:`fabrikant.steps.pr_merge_direct`). This module is the facade and the step
entrypoint; names are re-exported identically and collaborators resolve through it.

Step def:
    type: pr_merge
    repo: owner/name
    pr: {pr_number}        # optional; default: ctx variable pr_number (pr step)
    method: squash         # squash | merge | rebase (default: squash)
    update_branch: false   # true: bring the PR branch up to the base before merging (default false)
    update_branch_checks_timeout: 1800  # s to wait for the required checks of the head being merged (0 = don't wait)
    queue: auto | always | never        # merge queues (issue #399; default auto)
    delete_branch: false   # false keeps the work branch after the merge (default true; issue #558)
    breaking_mismatch: host | ask | pr | commits | fail  # breaking-change mismatch mode (default host)

See the module docstrings for the update-branch/approved-head, merge-queue and
direct-merge/cleanup behavior (including conflicts, cancellation and branch deletion).
"""

from __future__ import annotations

import urllib.error

from ..context import _substitute
from ..failures import ConfigError, classify_http, failed
from ..hosting import HostingNotSupported, HostingRefused, Provider, get_provider
from ..i18n import t
from ..runmodel import FailureKind
from .pr_merge_direct import (
    _BREAKING_MISMATCH_MODES,
    _BREAKING_REQUEST_MAX_CHARS,
    _MERGE_METHODS,
    _MERGE_REFUSED_STATUSES,
    _QUEUE_REFUSAL_STATUS,
    _QUEUE_REFUSAL_TEXT,
    BREAKING_MISMATCH_ASK,
    BREAKING_MISMATCH_CHECKED_CTX,
    BREAKING_MISMATCH_COMMITS,
    BREAKING_MISMATCH_DEFAULT,
    BREAKING_MISMATCH_FAIL,
    BREAKING_MISMATCH_HOST,
    BREAKING_MISMATCH_KEY,
    BREAKING_MISMATCH_PR,
    DELETE_BRANCH_KEY,
    _accepts_keyword,
    _breaking_ask_decision,
    _breaking_check,
    _breaking_gate_what,
    _checkout_root,
    _delete_work_branch,
    _direct_squash_text,
    _is_checks_in_progress,
    _is_queue_refusal,
    _merge_directly,
    _merge_pr_once,
    _merge_refusal,
    _mismatch_mode,
    _mismatch_signature,
    _never_delete_branches,
    _supports_commit_message,
    _warn,
    _with_output,
)
from .pr_merge_queue import (
    _QUEUE_CACHE_TTL_S,
    _QUEUE_MODES,
    QUEUE_ALWAYS,
    QUEUE_AUTO,
    QUEUE_NEVER,
    VERDICT_MERGED,
    VERDICT_QUEUED,
    VERDICT_REMOVED,
    VERIFIED_HEAD_CTX,
    _cache_key,
    _cached_queue,
    _forget_queue,
    _host_failure,
    _position,
    _provider_key,
    _queue_cache,
    _queue_cache_lock,
    _QueueMerge,
    _remember_queue,
    _repo_has_known_queue,
    _StaleQueue,
    _trigger_head,
    clear_queue_cache,
    detect_merge_queue,
)
from .pr_merge_update import (
    _HOST_ERRORS,
    _MERGEABLE_STATE_BEHIND,
    _MERGEABLE_STATE_BLOCKED,
    _MERGEABLE_STATE_DIRTY,
    _MERGEABLE_STATES_PENDING,
    _REVIEW_APPROVED,
    _REVIEW_CHANGES_REQUESTED,
    _REVIEW_REQUIRED,
    _UPDATE_CHECKS_POLL_INTERVAL_S,
    _UPDATE_CHECKS_WAIT_TIMEOUT_S,
    _UPDATE_CONFLICT_STATUS,
    _UPDATE_HOST_ERROR_BACKOFF_MAX_S,
    _UPDATE_HOST_ERROR_BACKOFF_S,
    _UPDATE_MAX_ROUNDS,
    _UPDATE_POLL_INTERVAL_S,
    _UPDATE_WAIT_TIMEOUT_S,
    APPROVED_HEAD_CTX,
    APPROVED_HEAD_NUMBER_CTX,
    UPDATE_BRANCH_EDGES_CTX,
    UPDATE_CHECKS_TIMEOUT_KEY,
    Emit,
    _all_required_checks_green,
    _approval_stale_failure,
    _BranchUpdate,
    _checks_for_head,
    _checks_outstanding,
    _checks_pending,
    _conflict,
    _ensure_not_canceled,
    _head_moved_failure,
    _host_error_detail,
    _host_error_failure,
    _HostErrorBackoff,
    _MergeWaitConfig,
    _MergeWaitResult,
    _pending_blocker,
    _probable_unresolved_threads,
    _RequiredChecksReader,
    _review_failure,
    _run_merge_wait,
    _sleep_until,
    _update_branch_if_behind,
    _UpdateBranchError,
    _wait_before_merge,
    _wait_checks_failure,
    _wait_checks_result,
    _wait_fetch_pr,
    _wait_host_error,
    _wait_pr_result,
    _wait_timeout_failure,
    advance_update_branch_head,
    approved_head,
    conflicts_with_base,
    record_update_branch,
    update_branch_edges,
    verify_update_branch_head,
    wait_for_updated_pr,
)

__all__ = [
    "APPROVED_HEAD_CTX",
    "APPROVED_HEAD_NUMBER_CTX",
    "BREAKING_MISMATCH_ASK",
    "BREAKING_MISMATCH_CHECKED_CTX",
    "BREAKING_MISMATCH_COMMITS",
    "BREAKING_MISMATCH_DEFAULT",
    "BREAKING_MISMATCH_FAIL",
    "BREAKING_MISMATCH_HOST",
    "BREAKING_MISMATCH_KEY",
    "BREAKING_MISMATCH_PR",
    "DELETE_BRANCH_KEY",
    "Emit",
    "QUEUE_ALWAYS",
    "QUEUE_AUTO",
    "QUEUE_NEVER",
    "UPDATE_BRANCH_EDGES_CTX",
    "UPDATE_CHECKS_TIMEOUT_KEY",
    "VERDICT_MERGED",
    "VERDICT_QUEUED",
    "VERDICT_REMOVED",
    "VERIFIED_HEAD_CTX",
    "_BREAKING_MISMATCH_MODES",
    "_BREAKING_REQUEST_MAX_CHARS",
    "_BranchUpdate",
    "_HOST_ERRORS",
    "_HostErrorBackoff",
    "_MERGEABLE_STATES_PENDING",
    "_MERGEABLE_STATE_BEHIND",
    "_MERGEABLE_STATE_BLOCKED",
    "_MERGEABLE_STATE_DIRTY",
    "_MERGE_METHODS",
    "_MERGE_REFUSED_STATUSES",
    "_MergeWaitConfig",
    "_MergeWaitResult",
    "_QUEUE_CACHE_TTL_S",
    "_QUEUE_MODES",
    "_QUEUE_REFUSAL_STATUS",
    "_QUEUE_REFUSAL_TEXT",
    "_QueueMerge",
    "_REVIEW_APPROVED",
    "_REVIEW_CHANGES_REQUESTED",
    "_REVIEW_REQUIRED",
    "_RequiredChecksReader",
    "_StaleQueue",
    "_UPDATE_CHECKS_POLL_INTERVAL_S",
    "_UPDATE_CHECKS_WAIT_TIMEOUT_S",
    "_UPDATE_CONFLICT_STATUS",
    "_UPDATE_HOST_ERROR_BACKOFF_MAX_S",
    "_UPDATE_HOST_ERROR_BACKOFF_S",
    "_UPDATE_MAX_ROUNDS",
    "_UPDATE_POLL_INTERVAL_S",
    "_UPDATE_WAIT_TIMEOUT_S",
    "_UpdateBranchError",
    "_accepts_keyword",
    "_all_required_checks_green",
    "_apply_update_branch",
    "_approval_stale_failure",
    "_breaking_ask_decision",
    "_breaking_check",
    "_breaking_gate_what",
    "_cache_key",
    "_cached_queue",
    "_checkout_root",
    "_checks_for_head",
    "_checks_outstanding",
    "_checks_pending",
    "_conflict",
    "_delete_work_branch",
    "_direct_squash_text",
    "_ensure_not_canceled",
    "_forget_queue",
    "_head_moved_failure",
    "_host_error_detail",
    "_host_error_failure",
    "_host_failure",
    "_is_checks_in_progress",
    "_is_queue_refusal",
    "_merge",
    "_merge_directly",
    "_merge_pr_once",
    "_mismatch_mode",
    "_merge_refusal",
    "_mismatch_signature",
    "_never_delete_branches",
    "_pending_blocker",
    "_position",
    "_probable_unresolved_threads",
    "_provider_key",
    "_queue_cache",
    "_queue_cache_lock",
    "_remember_queue",
    "_repo_has_known_queue",
    "_review_failure",
    "_run_merge_wait",
    "_sleep_until",
    "_step_pr_merge",
    "_supports_commit_message",
    "_trigger_head",
    "_update_branch_if_behind",
    "_wait_before_merge",
    "_wait_checks_failure",
    "_wait_checks_result",
    "_wait_fetch_pr",
    "_wait_host_error",
    "_wait_pr_result",
    "_wait_timeout_failure",
    "_warn",
    "_with_output",
    "advance_update_branch_head",
    "approved_head",
    "clear_queue_cache",
    "conflicts_with_base",
    "detect_merge_queue",
    "record_update_branch",
    "update_branch_edges",
    "verify_update_branch_head",
    "wait_for_updated_pr",
]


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


def _apply_update_branch(
    provider: Provider,
    repo: str,
    pr_number: int,
    checked_head: str,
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
        if updated_head and updated_head != checked_head:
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
