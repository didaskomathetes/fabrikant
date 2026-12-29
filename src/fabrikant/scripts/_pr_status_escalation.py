"""Escalation decisions, markers, comments and the hosted-provider (GitLab) bridge for pr-status."""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

try:
    from ._pr_status_common import (
        BUILDER_ESCALATION_KINDS,
        DEFAULT_STALL_ROUNDS,
        ESCALATION_KINDS,
        HUMAN_LABEL,
        REVIEW_MARKER_RE,
        has_label,
    )
    from ._pr_status_gh import (
        PAGE_SIZE,
        REVIEWER_LOGIN_ENV,
        _gh_json,
        _gh_text,
        _login,
        fetch_paged,
        normalize_login,
        reviewer_login,
    )
    from ._pr_status_replies import _in_budget, budget_start, escalate_marker
    from ._pr_status_review import VERDICT_APPROVED
except ImportError:
    _dir = str(Path(__file__).resolve().parent)
    if _dir not in sys.path:
        sys.path.insert(0, _dir)
    from _pr_status_common import (  # pyright: ignore[reportMissingImports]
        BUILDER_ESCALATION_KINDS,
        DEFAULT_STALL_ROUNDS,
        ESCALATION_KINDS,
        HUMAN_LABEL,
        REVIEW_MARKER_RE,
        has_label,
    )
    from _pr_status_gh import (  # pyright: ignore[reportMissingImports]
        PAGE_SIZE,
        REVIEWER_LOGIN_ENV,
        _gh_json,
        _gh_text,
        _login,
        fetch_paged,
        normalize_login,
        reviewer_login,
    )
    from _pr_status_replies import _in_budget, budget_start, escalate_marker  # pyright: ignore[reportMissingImports]
    from _pr_status_review import VERDICT_APPROVED  # pyright: ignore[reportMissingImports]

# ── Escalation (ADR 0059) ──

ESCALATE, CONTINUE = "escalate", "continue"


def _verdicts(reviews: list[dict], reviewer: str, since: str = "") -> list[tuple[str, str]]:
    """All (verdict, sha) from marker reviews of the reviewer account, chronological; with `since`
    (see budget_start) only reviews after it. Time from gh JSON (`submittedAt`) or REST."""
    if not reviewer:
        return []
    out = []
    for r in reviews:
        m = REVIEW_MARKER_RE.search(r.get("body") or "")
        stamp = str(r.get("submittedAt") or r.get("submitted_at") or "")
        if m and _login(r) == reviewer and (not since or stamp > since):
            out.append((m.group(1), m.group(2)))
    return out


def _builder_changed(commits: list[dict], since: str, until: str) -> bool:
    """Is there a non-merge commit between `since` (exclusive) and `until` (inclusive)?
    `commits` = `GET pulls/{n}/commits` (chronological). Base syncs (`update-branch`) are
    merge commits and do not count as a change by the builder. Unknown SHAs (force push)
    → True, so that a rewritten branch never counts as a stall."""
    shas = [str(c.get("sha", "")) for c in commits]
    if since not in shas or until not in shas:
        return True
    window = commits[shas.index(since) + 1 : shas.index(until) + 1]
    return any(len(c.get("parents") or []) < 2 for c in window)


def escalation_decision(
    reviews: list[dict],
    commits: list[dict],
    *,
    reviewer: str,
    head: str,
    stall_rounds: int = DEFAULT_STALL_ROUNDS,
    max_rounds: int = 0,
    since: str = "",
) -> dict:
    """Deterministic escalation from review markers and PR commits (ADR 0059 §4). Only what happened
    since `since` counts (start of the current budget, see budget_start) — verdicts and fix commits
    before a resume do not trigger another escalation.

    stalled:   the last `stall_rounds` verdicts are `changes_requested`, and the builder has
               changed no code in between — nor after the last verdict up to the head
               (see _builder_changed).
    exhausted: `max_rounds` > 0 fix commits (`FIX_COMMIT_PREFIX`) used up and the verdict
               at the current head is still `changes_requested`."""
    verdicts = _verdicts(reviews, reviewer, since)
    if not verdicts or verdicts[-1][0] == VERDICT_APPROVED:
        return {"action": CONTINUE, "reason": "no open changes_requested"}
    rounds = max(2, stall_rounds)
    tail = verdicts[-rounds:]
    stuck = (
        len(tail) == rounds
        and all(v == "changes_requested" for v, _ in tail)
        and not any(_builder_changed(commits, a, b) for (_, a), (_, b) in zip(tail, tail[1:], strict=False))
        # Also AFTER the last verdict: if the builder has pushed since (review pending),
        # it is active — no stall (consistent with `exhausted` below, which also
        # checks the current head).
        and not _builder_changed(commits, tail[-1][1], head)
    )
    if stuck:
        shas = " → ".join(sha[:7] for _, sha in tail)
        return {
            "action": ESCALATE,
            "kind": "stalled",
            "reason": f"{rounds} rounds of changes_requested without a code change by the builder ({shas})",
        }
    fixes = sum(1 for c in commits if _in_budget(c, since))
    if max_rounds and fixes >= max_rounds and verdicts[-1] == ("changes_requested", head):
        return {
            "action": ESCALATE,
            "kind": "exhausted",
            "reason": (
                f"{fixes} fix rounds used (limit {max_rounds}) since the last escalation, "
                f"verdict still changes_requested at head {head[:7]}"
            ),
        }
    return {"action": CONTINUE, "reason": f"verdict changes_requested, {fixes} fix round(s), no stall"}


def escalation_comment(kind: str, why: str) -> str:
    """Text of the escalation comment (visible + marker for the escalation loop)."""
    return (
        f"**fabrikant: escalated to a human** (`{kind}`)\n\n{why}\n\n"
        "Review, reply and merge are paused until the question is answered in fabrikant "
        "(approval inbox; a comment here does not answer it).\n\n"
        f"{escalate_marker(kind)}"
    )


def escalate(
    repo: str, num: int, kind: str, why: str, human_label: str = HUMAN_LABEL, *, builder: bool = False
) -> dict:
    """Post a comment with marker and set the label; idempotent via the label.

    `builder=True` (builder draft, ADR 0059 §3) restricts `kind` to
    BUILDER_ESCALATION_KINDS — only the host may set `stalled`/`exhausted`/`access`.
    This gives the agent no additional rights."""
    allowed = BUILDER_ESCALATION_KINDS if builder else ESCALATION_KINDS
    if kind not in allowed:
        raise ValueError(f"unknown escalation kind {kind!r} (allowed: {allowed})")
    if (provider := hosting_provider(repo)) is not None:
        return _escalate_merge_request(provider, repo, num, kind, why, human_label)
    item = _gh_json("api", f"repos/{repo}/issues/{num}")
    if has_label(item, human_label):
        return {"escalated": False, "reason": f"Label '{human_label}' already set"}
    res = _gh_json(
        "api",
        "--method",
        "POST",
        f"repos/{repo}/issues/{num}/comments",
        "--input",
        "-",
        stdin=json.dumps({"body": escalation_comment(kind, why)}),
    )
    _gh_text("api", "-X", "POST", f"repos/{repo}/issues/{num}/labels", "-f", f"labels[]={human_label}")
    return {"escalated": True, "kind": kind, "url": res.get("html_url", "")}


def escalation_check(
    repo: str, num: int, *, stall_rounds: int, max_rounds: int, apply: bool, human_label: str = HUMAN_LABEL
) -> dict:
    """`escalation-check`: decision from the PR state, escalate right away with `apply`."""
    if (provider := hosting_provider(repo)) is not None:
        return _escalation_check_merge_request(
            provider, repo, num, stall_rounds=stall_rounds, max_rounds=max_rounds, apply=apply, human_label=human_label
        )
    pr = _gh_json("pr", "view", str(num), "--repo", repo, "--json", "headRefOid,reviews,labels")
    if human_label and has_label(pr, human_label):
        return {"action": CONTINUE, "reason": f"Label '{human_label}' already set"}
    result = escalation_decision(
        pr.get("reviews") or [],
        fetch_paged(f"repos/{repo}/pulls/{num}/commits"),
        reviewer=reviewer_login(),
        head=str(pr.get("headRefOid") or ""),
        stall_rounds=stall_rounds,
        max_rounds=max_rounds,
        since=budget_start(fetch_paged(f"repos/{repo}/issues/{num}/comments")),
    )
    if apply and result["action"] == ESCALATE:
        result |= escalate(repo, num, result["kind"], result["reason"], human_label)
    return result


# ── Hosts other than GitHub (ADR 0062) ──

HOSTING_ENV = "FABRIKANT_HOSTING"
GITLAB_HOST_ENV = "FABRIKANT_GITLAB_HOST"
GITLAB_BASE_URL_ENV = "FABRIKANT_GITLAB_BASE_URL"
GITHUB = "github"
GITHUB_HOST = "github.com"
GITHUB_SSH_HOST = "ssh.github.com"  # SSH through the HTTPS port
# Commands that work on every host fabrikant supports; the rest drive `gh` and are GitHub-only.
PROVIDER_COMMANDS = ("escalation-check", "escalate")
EX_USAGE = 2


def hosting_kind(repo: str) -> str:
    """Provider name for `repo`, chosen like fabrikant's `get_provider` (this script may run without the package):
    `FABRIKANT_HOSTING`, else the host of a URL (`github.com` → GitHub, any other → GitLab), else GitHub.
    Ends the script for a URL without a readable host."""
    explicit = os.environ.get(HOSTING_ENV, "").strip().lower()
    if explicit:
        return explicit
    ref = repo.strip()
    if ref.lower().startswith("file://") or ref.startswith(("/", "./", "../", "~/")):
        return GITHUB
    if ref.startswith("git@"):
        host = ref.partition("@")[2].partition(":")[0].lower()
    elif "://" in ref:
        try:
            parts = urllib.parse.urlsplit(ref)
            host = parts.hostname
            _ = parts.port  # an invalid port raises: the host is then not the real one
            if "@" in parts.path:  # a `/` in the password cut the host off
                host = None
        except ValueError:
            host = None
        if not host:
            raise SystemExit("pr-status: the repository URL has no readable host")
        host = host.lower()
    else:
        return GITHUB
    return GITHUB if host in (GITHUB_HOST, GITHUB_SSH_HOST) else "gitlab"


def _import_get_provider(kind: str):
    """`fabrikant.hosting.get_provider`; the package is searched next to this script as well (installed wheel)."""
    try:
        from fabrikant.hosting import get_provider
    except ImportError:
        sys.path.append(str(Path(__file__).resolve().parents[2]))
        try:
            from fabrikant.hosting import get_provider
        except ImportError as e:
            raise SystemExit(
                f"pr-status: {kind} needs the fabrikant package ({e}); run this script with the Python "
                "of the fabrikant installation"
            ) from e
    return get_provider


def hosting_provider(repo: str):
    """fabrikant's hosting provider for `repo`, or None on GitHub (there the commands use `gh`)."""
    kind = hosting_kind(repo)
    if kind == GITHUB:
        return None
    spec = {
        key: value
        for key, value in (
            ("hosting", kind),
            ("gitlab_host", os.environ.get(GITLAB_HOST_ENV, "").strip()),
            ("gitlab_base_url", os.environ.get(GITLAB_BASE_URL_ENV, "").strip()),
        )
        if value
    }
    return _import_get_provider(kind)(repo, spec=spec, role="reviewer")


def _utc(stamp: str) -> str:
    """ISO 8601 time in GitHub's form (`2026-12-01T10:00:00Z`): comparable as text across sources and zones."""
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return stamp
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _all_pr_comments(provider, repo: str, num: int) -> list[dict]:
    """All notes of the merge request, oldest first, shaped like GitHub's issue comments / reviews."""
    out: list[dict] = []
    page = 1
    while True:
        batch = provider.list_pr_comments(repo, num, page=page, per_page=PAGE_SIZE)
        out.extend(
            {
                "body": c.body,
                "user": {"login": c.author},
                "created_at": _utc(c.created_at),
                "submitted_at": _utc(c.created_at),
            }
            for c in batch
        )
        if len(batch) < PAGE_SIZE:
            return out
        page += 1


def _pr_commit_dicts(provider, repo: str, num: int) -> list[dict]:
    """Commits of the merge request, oldest first, shaped like GitHub's `pulls/{n}/commits`."""
    return [
        {
            "sha": c.sha,
            "parents": [{"sha": parent} for parent in c.parents],
            "commit": {"message": c.message, "committer": {"date": _utc(c.committed_at)}},
        }
        for c in provider.pr_commits(repo, num)
    ]


def _escalate_merge_request(provider, repo: str, num: int, kind: str, why: str, human_label: str) -> dict:
    """`escalate` through the provider: note with marker + label on the merge request; idempotent via the label."""
    pr = provider.get_pr(repo, num)
    if human_label in pr.labels:
        return {"escalated": False, "reason": f"Label '{human_label}' already set"}
    comment = provider.create_pr_comment(repo, num, escalation_comment(kind, why))
    provider.add_pr_labels(repo, num, [human_label])
    return {"escalated": True, "kind": kind, "url": comment.url or pr.url}


def _escalation_check_merge_request(
    provider, repo: str, num: int, *, stall_rounds: int, max_rounds: int, apply: bool, human_label: str
) -> dict:
    """`escalation-check` through the provider: verdict markers from the reviewer account's notes."""
    pr = provider.get_pr(repo, num)
    if human_label and human_label in pr.labels:
        return {"action": CONTINUE, "reason": f"Label '{human_label}' already set"}
    notes = _all_pr_comments(provider, repo, num)
    reviewer = normalize_login(os.environ.get(REVIEWER_LOGIN_ENV, "").strip() or provider.authenticated_login())
    if not reviewer:
        raise RuntimeError(f"escalation-check: reviewer login unknown; set {REVIEWER_LOGIN_ENV}")
    result = escalation_decision(
        notes,
        _pr_commit_dicts(provider, repo, num),
        reviewer=reviewer,
        head=pr.head_sha,
        stall_rounds=stall_rounds,
        max_rounds=max_rounds,
        since=budget_start(notes),
    )
    if apply and result["action"] == ESCALATE:
        result |= _escalate_merge_request(provider, repo, num, result["kind"], result["reason"], human_label)
    return result
