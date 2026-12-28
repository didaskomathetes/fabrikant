"""Direct merge, refusal classification and post-merge branch cleanup for ``pr_merge``.

Extracted from :mod:`fabrikant.steps.pr_merge`; names are re-exported there and
collaborators (waits, warning emitter, host faces) resolve through that facade.
"""

from __future__ import annotations

import contextlib
import inspect
import time
import urllib.error
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

from .. import gitops
from ..failures import Failure, GitError, classify_http, failed
from ..gitops.auth import origin_url
from ..hosting import HostingNotSupported, Provider, PullRequest, current_spec
from ..hosting.base import Commit, HostingRefused
from ..i18n import t
from ..runmodel import FailureKind
from . import pr_merge_breaking as breaking
from .pr_merge_breaking import BreakingInfo
from .pr_merge_queue import QUEUE_NEVER, _QueueMerge
from .pr_merge_update import _HOST_ERRORS, UPDATE_CHECKS_TIMEOUT_KEY, Emit, _RequiredChecksReader

_MERGE_METHODS = ("squash", "merge", "rebase")
_MERGE_REFUSED_STATUSES = frozenset({405, 409})  # GitHub: not mergeable or conflict/head changed
DELETE_BRANCH_KEY = "delete_branch"  # step key: false keeps the work branch after the merge (default true)
BREAKING_MISMATCH_KEY = "breaking_mismatch"  # step key: breaking mismatch mode (default host, `ask` from 0.6.0)
#: Merge like ``pr``, but the host builds the squash title and message from its repository setting.
BREAKING_MISMATCH_HOST = "host"
BREAKING_MISMATCH_ASK, BREAKING_MISMATCH_PR, BREAKING_MISMATCH_COMMITS, BREAKING_MISMATCH_FAIL = (
    "ask",
    "pr",
    "commits",
    "fail",
)
BREAKING_MISMATCH_DEFAULT = BREAKING_MISMATCH_HOST
_BREAKING_MISMATCH_MODES = (
    BREAKING_MISMATCH_HOST,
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
_QUEUE_REFUSAL_STATUS = 405  # GitHub: "Changes must be made through the merge queue" (a ruleset violation)
_QUEUE_REFUSAL_TEXT = "merge queue"


def _pm() -> ModuleType:
    """The :mod:`fabrikant.steps.pr_merge` facade, resolved lazily (it imports this module)."""
    from . import pr_merge

    return pr_merge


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
            return _pm()._warn(
                emit, t("steps.pr_merge.branch_kept", branch=branch, detail=t("steps.pr_merge.branch_protected"))
            )
        if root is not None and gitops.remote_branch_head(root, branch) not in (None, pr.head_sha):
            return _pm()._warn(
                emit, t("steps.pr_merge.branch_kept", branch=branch, detail=t("steps.pr_merge.branch_moved"))
            )
        provider.delete_branch(repo, branch)
    except (*_HOST_ERRORS, GitError) as e:
        return _pm()._warn(emit, t("steps.pr_merge.branch_kept", branch=branch, detail=str(e)[:300]))
    note = f" ({t('steps.pr_merge.branch_deleted', branch=branch)})"
    if root is not None:
        try:
            gitops.drop_merged_branch(root, branch)
        except GitError as e:
            note += _pm()._warn(emit, t("steps.pr_merge.local_branch_kept", branch=branch, detail=str(e)[:300]))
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


def _mismatch_mode(step: dict) -> str:
    return str(step.get(BREAKING_MISMATCH_KEY) or BREAKING_MISMATCH_DEFAULT).strip().lower()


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
    mode = _mismatch_mode(step)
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
    note(t("steps.pr_merge.breaking_ignored", mode=mode, commits=listing))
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
    result, title, message, report, summary_note = _pm()._breaking_check(
        provider, repo, pr_number, current, step, merge.emit, ctx
    )
    report_text = "\n".join(report)
    if result is not None:
        result["output"] = report_text
        return result, {}, report_text, unsupported_warned, summary_note
    if _mismatch_mode(step) == BREAKING_MISMATCH_HOST:
        return None, {}, report_text, unsupported_warned, summary_note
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
    checked_head: str,
    approved: bool,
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
        expected = sha or checked_head
        if expected and e.code in (409, 422):
            with contextlib.suppress(*_HOST_ERRORS):
                current = provider.get_pr(repo, pr_number)
                if current.head_sha and current.head_sha != expected and not current.merged:
                    return (
                        None,
                        _pm()._head_moved_failure(pr_number, expected, current.head_sha, approved=approved),
                        False,
                    )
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
                    _pm()._wait_timeout_failure(
                        pr_number, checks_timeout_s, t("steps.pr_merge.blocker_checks_in_progress")
                    ),
                    False,
                )
            # Inside the timeout: re-read the PR and its required checks before retrying — a check
            # that turned red fails here at once, green (or unreadable) retries the merge, still
            # pending/missing waits out the rest of the deadline in `_wait_before_merge`.
            _pm()._sleep_until(_pm()._UPDATE_CHECKS_POLL_INTERVAL_S, deadline, ctx)
            wait_failure, last_pr = _pm()._wait_before_merge(
                provider,
                repo,
                pr_number,
                deadline,
                None,
                reader,
                checks_timeout_s,
                expected_head=expected,
                expected_approved=approved,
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
    approval_head = _pm().approved_head(ctx, pr_number)
    checked_head = approval_head or _pm()._trigger_head(ctx or {}, pr_number)
    approved = bool(approval_head)
    checks_timeout = step.get(UPDATE_CHECKS_TIMEOUT_KEY)  # an int >= 0 (validated at spec load)
    checks_timeout_s = _pm()._UPDATE_CHECKS_WAIT_TIMEOUT_S if checks_timeout is None else int(checks_timeout)
    # One deadline for every checks wait of this step — the update-branch wait, the pre-merge wait and
    # any 405 retry wait share it (None = timeout 0: no waiting anywhere, a 405 fails at once).
    deadline = time.monotonic() + checks_timeout_s if checks_timeout_s > 0 else None
    reader = _pm()._RequiredChecksReader(provider, repo, pr_number)
    updated_head, note, failure = _pm()._apply_update_branch(
        provider, repo, pr_number, checked_head, step, checks_timeout_s, deadline, reader, merge, ctx
    )
    if failure is not None:
        return failure
    sha: str | None = updated_head or checked_head or None
    if not updated_head:
        # No head was created (and waited on) by an update-branch: wait for the current head's checks here.
        wait_failure, last_pr = _pm()._wait_before_merge(
            provider,
            repo,
            pr_number,
            deadline,
            merge._read,
            reader,
            checks_timeout_s,
            expected_head=checked_head,
            ctx=ctx,
            expected_approved=approved,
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
        _pm()._ensure_not_canceled(ctx)
        current: PullRequest | None = None
        if squash or sha:
            try:
                current = provider.get_pr(repo, pr_number)
            except _HOST_ERRORS as e:
                return _pm()._host_failure(e, pr_number)
            if sha and current.head_sha and current.head_sha != sha and not current.merged:
                return _pm()._head_moved_failure(pr_number, sha, current.head_sha, approved=approved)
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
            checked_head=checked_head,
            approved=approved,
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


def _merge_refusal(e: urllib.error.HTTPError) -> Failure:
    """Merge API error → class: 405 (not mergeable) / 409 (conflict, head changed) are a real
    result (``outcome``); otherwise the HTTP class (5xx/429 transient, 401/403 environment)."""
    return Failure(FailureKind.OUTCOME) if e.code in _MERGE_REFUSED_STATUSES else classify_http(e.code, e.headers)
