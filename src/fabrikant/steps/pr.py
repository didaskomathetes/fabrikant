"""Step: pr (create a PR) — via the hosting provider (ADR 0062).

Idempotent (duplicate protection): if an open PR already exists for the head
branch, it is reused — GitHub allows only one open PR per head branch
anyway, so the create call would fail. Important for re-runs/resumes of the same issue.

Conflict recovery (cheap path): while a run waits (review, human gate) the base can move
and the reused PR falls behind it. The step reads the PR in full (`get_pr`; list responses
lack mergeability) and, if it is behind the base (`compare().behind_by`), calls
`update-branch` bound to the head it read, waits until the host reports the new head and
records it as this run's head (`pr_verified_head_sha`, see `pr_merge`); the run's worktree is fast-forwarded to
it, so later pushes stay fast-forwards. A worktree with local commits or changes leaves the PR alone (`pr_merge`
updates it after all pushes). It never updates a
PR that is in the merge queue (an update would drop it). A real conflict cannot be resolved
this way: the step notes it and continues; the merge step reports it. A 422 for a head
that moved meanwhile is no conflict and leaves the PR alone. A host without update-branch
(GitLab, ADR 0062) skips it — the host merges the base in itself at merge time.

Empty head: if `head` has no commits ahead of `base` (e.g. the agent found nothing to
do, `ship` was a no-op), the host rejects the create with 422. The step checks
this beforehand via the compare API and then ends the run successfully (`done`)
instead of with an error — subsequent steps (review, merge) would have no PR.

Labels: `POST /pulls` has no labels parameter (GitHub silently
ignores it) — they are set afterwards on the pull/merge request, also
for reused PRs (additive, idempotent; heals PRs without labels).

Title safety: dotted slice references (``#165.6``) are rendered without
``#`` (``165.6``) so a closing-keyword prefix like ``fix:`` cannot close
parent issue #165 on merge.

The step talks to the hosting provider (ADR 0062), not the GitHub API directly:
GitHub and GitLab use the same path.

Step def:
    type: pr
    repo: <required, "owner/name">
    base: <optional, default: main>
    head: <optional, default: current branch>
    title: <optional, {vars}-substituted>
    body: <optional, {vars}-substituted>
    labels: <optional, list or comma-separated string; e.g. [fabrikant] or "bug,p1" — review loops often filter by label>
"""

from __future__ import annotations

import urllib.error
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from ..context import _substitute
from ..failures import ConfigError, failed
from ..gitops import _git_fetch, repo_lock
from ..hosting import HostingNotSupported, Provider, PullRequest, get_provider
from ..i18n import t
from ..issue_context import neutralize_slice_refs
from ..runmodel import FailureKind
from ..validation import validate_branch_name
from .git import _git
from .pr_merge import (
    VERIFIED_HEAD_CTX,
    conflicts_with_base,
    record_update_branch,
    verify_update_branch_head,
    wait_for_updated_pr,
)

# update-branch answers 422 for a real merge conflict and for a stale expected_head_sha.
_UPDATE_REJECTED_STATUS = 422


class _UpdateNotObserved(Exception):
    """update-branch was accepted, but the host did not report the new head in time."""


def _step_pr(ctx: dict, step: dict) -> dict:
    repo_cfg = step.get("repo")  # "owner/name"
    if not repo_cfg:
        raise ConfigError(t("steps.pr.pr_step_repo_owner_name"))
    provider = get_provider(repo_cfg)
    base_branch = _substitute(step.get("base", "main"), ctx)
    head_branch = (
        _substitute(step["head"], ctx)
        if step.get("head")
        else _git(ctx, Path(ctx["workdir"]), "rev-parse", "--abbrev-ref", "HEAD")
    )
    validate_branch_name(base_branch)
    validate_branch_name(head_branch)
    # Duplicate check before create: open PR with the same head branch →
    # reuse (re-runs/resumes do not create a second PR).
    labels = normalize_labels(parse_labels(step.get("labels")))
    existing = _find_open_pr(provider, repo_cfg, head_branch)
    if existing is not None:
        _export_pr(ctx, existing, with_head=False)  # list entries may carry a stale head; get_pr below is authoritative
        _label(provider, repo_cfg, existing.number, labels)
        summary = t("steps.pr.pr_already_exists_head_reused", v1=existing.number, head_branch=head_branch)
        try:
            note = _bring_up_to_base(ctx, provider, repo_cfg, existing.number, head_branch)
        except HostingNotSupported:
            note = ""  # a host without get_pr/compare/update-branch (GitLab, plugins) merges the base in itself
        except _UpdateNotObserved:
            return failed(t("steps.pr.update_branch_head_timeout", number=existing.number), FailureKind.TRANSIENT)
        if note:
            summary = f"{summary}; {note}"
        return {"ok": True, "summary": summary}
    if _commits_ahead(provider, repo_cfg, base_branch, head_branch) == 0:
        return {
            "ok": True,
            "done": True,
            "summary": t("steps.pr.no_commits_on_compared_to", head_branch=head_branch, base_branch=base_branch),
        }
    title = neutralize_slice_refs(_substitute(step.get("title", "fabrikant: {loop} {run_id}"), ctx))
    body = _substitute(step.get("body", t("steps.pr.created_by_fabrikant_loop_trigger")), ctx)
    pr = provider.create_pr(repo_cfg, title=title, head=head_branch, base=base_branch, body=body)
    _export_pr(ctx, pr)
    _label(provider, repo_cfg, pr.number, labels)
    return {"ok": True, "summary": f"PR #{pr.number} {pr.url}"}


def _export_pr(ctx: dict, pr: PullRequest, *, with_head: bool = True) -> None:
    """PR data for subsequent steps (pr_review, pr_merge, human_gate) into the ctx:
    ``pr_number``, ``pr_url``, ``pr_title`` (approval context, ADR 0011) and, when ``with_head``
    is set, ``pr_head_sha``. A reused PR's list entry can carry a stale head, so that path exports
    the authoritative head from its full read in :func:`_bring_up_to_base` instead."""
    ctx["pr_number"] = str(pr.number)
    if pr.url:
        ctx["pr_url"] = pr.url
    if pr.title:
        ctx["pr_title"] = pr.title
    if with_head and pr.head_sha:
        ctx["pr_head_sha"] = pr.head_sha


def _bring_up_to_base(ctx: dict, provider: Provider, repo: str, number: int, branch: str) -> str:
    """Cheap conflict recovery for a reused PR that fell behind its base (see the module docstring).

    The run's worktree must sit cleanly on the head read: it is fast-forwarded to the new head afterwards, so later
    pushes from it stay fast-forwards. Otherwise the PR is left alone (``pr_merge`` updates it after all pushes).

    Returns a summary note (``""`` = nothing to do). Raises :class:`_UpdateNotObserved` when the host accepted
    ``update-branch`` but did not report the new head in time, and :class:`HostingNotSupported` for a host without
    one of the operations; other host errors propagate (the engine classifies them)."""
    pr = provider.get_pr(repo, number)  # list responses often lack mergeable/mergeable_state
    # The full read is authoritative (the list head may be stale); never overwrite a trigger-bound head.
    if pr.head_sha and not str(ctx.get("pr_head_sha") or "").strip():
        ctx["pr_head_sha"] = pr.head_sha
    if conflicts_with_base(pr):
        return t("steps.pr.pr_reused_pr_conflicts_with_base")  # update-branch would be rejected (422)
    head = pr.head_sha
    if not (head and pr.base_ref) or not provider.compare(repo, pr.base_ref, head).behind_by:
        return ""
    if _in_merge_queue(provider, repo, number):
        return t("steps.pr.pr_reused_pr_queued")
    worktree = _run_worktree(ctx)
    if worktree is not None and not _clean_at(ctx, worktree, head):
        return ""  # local commits/changes on another head: an update would make their push a non-fast-forward
    try:
        provider.update_branch(repo, number, expected_head_sha=head)
    except urllib.error.HTTPError as e:
        if e.code != _UPDATE_REJECTED_STATUS:
            raise
        if provider.get_pr(repo, number).head_sha != head:
            return ""  # stale expected_head_sha: someone pushed meanwhile — no conflict, and not our head to update
        return t("steps.pr.pr_reused_pr_conflicts_with_base")
    updated = wait_for_updated_pr(provider, repo, number, head, ctx=ctx)
    if updated is None:
        raise _UpdateNotObserved
    own = verify_update_branch_head(provider, repo, number, head, updated.head_sha)
    if own is False:
        return t("steps.pr.pr_reused_pr_update_head_moved", head=(updated.head_sha or "?")[:12])
    if worktree is not None:
        _fast_forward(ctx, worktree, branch, updated.head_sha)
    _record_updated_head(ctx, head, updated.head_sha, record_edge=own is True)
    return t("steps.pr.pr_reused_pr_update_branch", head=updated.head_sha[:12])


def _run_worktree(ctx: dict) -> Path | None:
    """The run's git checkout, or ``None`` for a worktree-free loop (ADR 0020): nothing local to keep in sync."""
    workdir = ctx.get("workdir")
    return Path(workdir) if workdir and (Path(workdir) / ".git").exists() else None


def _clean_at(ctx: dict, worktree: Path, head: str) -> bool:
    """Whether the worktree's HEAD is ``head`` and it has no uncommitted changes."""
    return _git(ctx, worktree, "rev-parse", "HEAD") == head and not _git(ctx, worktree, "status", "--porcelain")


def _fast_forward(ctx: dict, worktree: Path, branch: str, new_head: str) -> None:
    """Fetch ``branch`` and fast-forward the worktree to ``new_head`` (the merge commit update-branch made), so
    later pushes from it (a ``pr_review`` fix round, a ``git push`` step) build on the remote head."""
    with repo_lock(worktree):  # shared repo: not parallel to worktree add (issue #460)
        _git_fetch(worktree, branch)
    _git(ctx, worktree, "merge", "--ff-only", "--quiet", new_head)


def _in_merge_queue(provider: Provider, repo: str, number: int) -> bool:
    """Whether the PR is queued (updating it would drop it from the queue); a host without queues: never."""
    try:
        return provider.merge_queue_status(repo, number).entry is not None
    except HostingNotSupported:
        return False


def _record_updated_head(ctx: dict, old_head: str, new_head: str, *, record_edge: bool = True) -> None:
    """The head update-branch made from ``old_head`` is this run's head for later steps (``pr_merge``'s queue binding,
    reviews) — unless the run was bound to another head (e.g. the trigger's), which a push by someone else replaced:
    that push is never laundered into a head of this run. ``record_edge``: only a verified update-branch merge may
    become an approval-reuse edge (ADR 0104)."""
    bound = str(ctx.get(VERIFIED_HEAD_CTX) or ctx.get("pr_head_sha") or "").strip()
    if not bound or bound == old_head:
        ctx[VERIFIED_HEAD_CTX] = new_head
        if record_edge:
            record_update_branch(ctx, old_head, new_head)


def _find_open_pr(provider: Provider, repo_cfg: str, head_branch: str) -> PullRequest | None:
    """Find the first open PR with head branch `<owner>:<head_branch>`.

    Deterministic duplicate check before create (GitHub allows exactly
    one open PR per head branch). None if none exists.
    """
    owner = repo_cfg.split("/", 1)[0]
    prs = provider.list_prs(repo_cfg, head=f"{owner}:{head_branch}", state="open")
    return prs[0] if prs else None


def _commits_ahead(provider: Provider, repo_cfg: str, base_branch: str, head_branch: str) -> int | None:
    """Number of commits of `head_branch` ahead of `base_branch` (compare API), None if unknown.

    HTTP errors (e.g. 404 because the head branch does not exist on the remote)
    → None: the create path then delivers the clearer host error message."""

    try:
        return provider.compare(repo_cfg, base_branch, head_branch).ahead_by
    except Exception:  # noqa: BLE001 — provider error → create path decides
        return None


def _label(provider: Provider, repo: str, number: int, labels: list[str]) -> None:
    """Label the pull request; nothing to ask of the host without labels."""
    if labels:
        provider.add_pr_labels(repo, number, labels)


def parse_labels(value: object) -> list[Any]:
    """Read a label config field as raw items: YAML list as-is, comma-separated string split, other scalar one label.

    ``None`` yields no labels. Use :func:`normalize_labels` to turn the items into API label strings.
    """
    if value is None:
        return []
    if isinstance(value, str):
        return value.split(",")
    if isinstance(value, Iterable) and not isinstance(value, (Mapping, bytes)):
        return list(value)
    return [value]


def normalize_labels(labels: Iterable[Any]) -> list[str]:
    """labels config items → API list: as strings, empties filtered, deduplicated.

    Order is preserved; non-string values (e.g. numbers, None,
    dicts from YAML) are coerced via `str()`. Empty list → no
    labels call. A bare string is rejected — read label fields with
    :func:`parse_labels` so a comma string is not split into characters.
    """
    if isinstance(labels, (str, bytes)):
        raise TypeError("normalize_labels expects an iterable of labels, not a string; use parse_labels")
    seen: set[str] = set()
    out: list[str] = []
    for x in labels:
        s = str(x).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out
