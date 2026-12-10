"""Step: pr (create a PR) — via the hosting provider (ADR 0062).

Idempotent (duplicate protection): if an open PR already exists for the head
branch, it is reused — GitHub allows only one open PR per head branch
anyway, so the create call would fail. Important for re-runs/resumes of the same issue.

Conflict recovery (cheap path): while a run waits (review, human gate) the base can move
and the reused PR becomes not mergeable. The step then calls `update-branch` (with
`expected_head_sha`) so the host brings the branch up to the base — the run continues
with the updated head (CI reruns on the new commit). A real conflict (HTTP 422) cannot
be resolved this way: the step notes it and continues; the merge step (`pr_merge` with
`update_branch`) reports the conflict. A host without update-branch (GitLab, ADR 0062)
skips it — the host merges the base in itself at merge time.

Empty head: if `head` has no commits ahead of `base` (e.g. the agent found nothing to
do, `ship` was a no-op), the host rejects the create with 422. The step checks
this beforehand via the compare API and then ends the run successfully (`done`)
instead of with an error — subsequent steps (review, merge) would have no PR.

Labels: `POST /pulls` has no labels parameter (GitHub silently
ignores it) — they are set afterwards on the pull/merge request, also
for reused PRs (additive, idempotent; heals PRs without labels).

The step talks to the hosting provider (ADR 0062), not the GitHub API directly:
GitHub and GitLab use the same path.

Step def:
    type: pr
    repo: <required, "owner/name">
    base: <optional, default: main>
    head: <optional, default: current branch>
    title: <optional, {vars}-substituted>
    body: <optional, {vars}-substituted>
    labels: <optional, list; e.g. [fabrikant] — review loops often filter by label>
"""

from __future__ import annotations

import urllib.error
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ..context import _substitute
from ..failures import ConfigError
from ..hosting import HostingNotSupported, Provider, PullRequest, get_provider
from ..i18n import t
from ..validation import validate_branch_name
from .git import _git

# update-branch answers 422 for a real merge conflict (and a stale expected_head_sha);
# GitHub's `mergeable_state` for a branch that conflicts with the base.
_UPDATE_CONFLICT_STATUS = 422
_MERGEABLE_STATE_DIRTY = "dirty"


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
    labels = _normalize_labels(step.get("labels") or [])
    existing = _find_open_pr(provider, repo_cfg, head_branch)
    if existing is not None:
        _export_pr(ctx, existing)
        _label(provider, repo_cfg, existing.number, labels)
        summary = t("steps.pr.pr_already_exists_head_reused", v1=existing.number, head_branch=head_branch)
        if note := _resolve_reuse_conflict(provider, repo_cfg, existing):
            summary = f"{summary}; {note}"
        return {"ok": True, "summary": summary}
    if _commits_ahead(provider, repo_cfg, base_branch, head_branch) == 0:
        return {
            "ok": True,
            "done": True,
            "summary": t("steps.pr.no_commits_on_compared_to", head_branch=head_branch, base_branch=base_branch),
        }
    title = _substitute(step.get("title", "fabrikant: {loop} {run_id}"), ctx)
    body = _substitute(step.get("body", t("steps.pr.created_by_fabrikant_loop_trigger")), ctx)
    pr = provider.create_pr(repo_cfg, title=title, head=head_branch, base=base_branch, body=body)
    _export_pr(ctx, pr)
    _label(provider, repo_cfg, pr.number, labels)
    return {"ok": True, "summary": f"PR #{pr.number} {pr.url}"}


def _export_pr(ctx: dict, pr: PullRequest) -> None:
    """PR data for subsequent steps (pr_review, pr_merge, human_gate) into the ctx:
    ``pr_number``, ``pr_url`` and ``pr_title`` (approval context, ADR 0011)."""
    ctx["pr_number"] = str(pr.number)
    if pr.url:
        ctx["pr_url"] = pr.url
    if pr.title:
        ctx["pr_title"] = pr.title


def _resolve_reuse_conflict(provider: Provider, repo: str, pr: PullRequest) -> str:
    """Cheap conflict recovery for a reused PR: the base moved while the run waited, so the host reports the PR
    not mergeable. Trigger ``update-branch`` (bound to the head we read) so the host brings the branch up to the
    base; the run continues with the updated head (CI reruns on the new commit).

    Returns a summary note (``""`` = nothing to do / done). A real conflict (HTTP 422) cannot be resolved this way
    — the note says so and the merge step (``pr_merge`` with ``update_branch``) reports the conflict. A host without
    update-branch (GitLab) skips it: the host merges the base in itself at merge time. Other host errors propagate
    (the engine classifies them); this path stays best-effort only for the conflict case."""
    if pr.mergeable is not False and pr.raw.get("mergeable_state") != _MERGEABLE_STATE_DIRTY:
        return ""
    try:
        provider.update_branch(repo, pr.number, expected_head_sha=pr.head_sha or None)
    except HostingNotSupported:
        return ""  # no update-branch on this host: nothing to bring the branch up to date here
    except urllib.error.HTTPError as e:
        if e.code != _UPDATE_CONFLICT_STATUS:
            raise
        return t("steps.pr.pr_reused_pr_conflicts_with_base", number=pr.number)
    return t("steps.pr.pr_reused_pr_update_branch", number=pr.number)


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


def _normalize_labels(labels: Iterable[Any]) -> list[str]:
    """labels config → API list: as strings, empties filtered, deduplicated.

    Order is preserved; non-string values (e.g. numbers, None,
    dicts from YAML) are coerced via `str()`. Empty list → no
    labels call.
    """
    seen: set[str] = set()
    out: list[str] = []
    for x in labels:
        s = str(x).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out
