"""Review, merge and base-sync decisions for pr-status: verdict markers, ADR collision checks,
merge/sync decisions, review payload construction and review posting/checking."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

try:
    from ._pr_status_common import HUMAN_LABEL, REVIEW_MARKER_RE, ReasonCode, _strip_markers, has_label
    from ._pr_status_gh import _gh_json, _gh_text, _login, fetch_paged, reviewer_login, warn
    from ._pr_status_replies import IssueRef, RefContext, closing_issues, defuse_issue_refs, resolve_issues
except ImportError:
    _dir = str(Path(__file__).resolve().parent)
    if _dir not in sys.path:
        sys.path.insert(0, _dir)
    from _pr_status_common import HUMAN_LABEL, REVIEW_MARKER_RE, ReasonCode, _strip_markers, has_label  # pyright: ignore[reportMissingImports]
    from _pr_status_gh import _gh_json, _gh_text, _login, fetch_paged, reviewer_login, warn  # pyright: ignore[reportMissingImports]
    from _pr_status_replies import IssueRef, RefContext, closing_issues, defuse_issue_refs, resolve_issues  # pyright: ignore[reportMissingImports]

RUN_ID_ENV = "FABRIKANT_RUN_ID"  # env a shell/one-shot agent step (or the operator) carries the current run id in

VERDICT_APPROVED = "approved"
MAX_INLINE = 10  # more inline comments = noise; the rest ends up in the summary
HTTP_UNPROCESSABLE = "HTTP 422"
# Review states that carry a decision (COMMENTED/DISMISSED/PENDING do not).
DECISIVE_REVIEW_STATES = ("APPROVED", "CHANGES_REQUESTED")
REVIEW_EVENTS = {VERDICT_APPROVED: "APPROVE", "changes_requested": "REQUEST_CHANGES"}
COMMENT_EVENT = "COMMENT"  # own PRs (GitHub only allows comment reviews) or --comment-only
OVERFLOW_HEADING = "### Further comments (not inline)"
HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

# mergeStateStatus (GitHub GraphQL) → action. Every known status is mapped
# explicitly; unknown ones (new GitHub values) → wait with its own reason.
ACTION_MERGE, ACTION_REBASE, ACTION_WAIT = "merge", "resolve_conflicts", "wait"
MERGE_STATES = ("CLEAN", "HAS_HOOKS")  # mergeable, checks green (HAS_HOOKS: pre-receive hooks only)
REBASE_STATES = {
    "DIRTY": "Merge conflict",
    "BEHIND": "Branch behind base (rebase needed)",
}
# ADR PRs with this label are merged only by the approval loop after human approval
# (ADR 0011) — pr-reply must not merge them despite a review approve.
APPROVAL_LABEL = "needs approval"
WAIT_STATES = {
    "BLOCKED": "Branch protection blocks the merge (required review/checks) — human needed",
    "UNSTABLE": "Checks not green",
    "DRAFT": "PR is a draft",
    "UNKNOWN": "GitHub is still computing the merge status",
}

# ── ADR number collision (ADR 0032) ──

ADR_DIR = "docs/adr"  # repo-relative, as in `gh pr diff` and the contents API
ADR_FILE_RE = re.compile(r"^(\d{4})-.+\.md$")


def _adr_number(path: str) -> int | None:
    """Number of an ADR file under ADR_DIR (`…/0013-foo.md` → 13), otherwise None."""
    match = ADR_FILE_RE.match(Path(path).name) if Path(path).parent.as_posix() == ADR_DIR else None
    return int(match.group(1)) if match else None


def _added_adr_numbers(files: list[dict]) -> list[int]:
    """Numbers of newly created ADRs from `GET pulls/{n}/files`. Changes and renames
    with the same number do not count; a rename to a different number counts as new."""
    numbers: list[int] = []
    for f in files:
        number = _adr_number(f.get("filename", ""))
        if number is None:
            continue
        status = f.get("status")
        if status == "added" or (status == "renamed" and _adr_number(f.get("previous_filename", "")) != number):
            numbers.append(number)
    return numbers


class AdrProblem(NamedTuple):
    code: ReasonCode
    reason: str


def adr_collision(repo: str, num: int, pr: dict) -> AdrProblem | None:
    """Problem (`code` + description) if PR `num` adds an ADR with a number taken on the base (or
    duplicated within the PR) — also catches PR-vs-PR collisions: once the first PR is
    merged, its number is on the base. Without `baseRefName` → None.

    File list via the paginated REST API (no `gh pr diff`: GitHub rejects diffs of very
    large PRs). If the check fails → description of the error (fail closed:
    merge-check waits instead of aborting with a traceback)."""
    base = pr.get("baseRefName")
    if not base:
        return None
    try:
        base_files = _gh_json("api", f"repos/{repo}/contents/{ADR_DIR}?ref={base}")
        files = fetch_paged(f"repos/{repo}/pulls/{num}/files")
    except (subprocess.CalledProcessError, ValueError) as e:
        return AdrProblem(ReasonCode.ADR_CHECK_FAILED, f"ADR number check failed ({e}) — retry merge-check later")
    taken = {int(m.group(1)) for item in base_files if (m := ADR_FILE_RE.match(item.get("name", "")))}
    seen: set[int] = set()
    for number in _added_adr_numbers(files):
        if number in taken or number in seen:
            return AdrProblem(
                ReasonCode.ADR_COLLISION,
                f"ADR number {number:04d} collides with {base} — scripts/check-adr-numbers.py fix",
            )
        seen.add(number)
    return None


# ── Verdict / merge ──


def review_verdict(reviews: list[dict], reviewer: str) -> tuple[str, str] | None:
    """Latest (verdict, sha) from review markers of the reviewer account, otherwise None.

    Markers from other authors are ignored — otherwise any commenter could
    fake an approval."""
    verdict = None
    for r in reviews:
        m = REVIEW_MARKER_RE.search(r.get("body") or "")
        if m and _login(r) == reviewer:
            verdict = (m.group(1), m.group(2))
    return verdict


def latest_plain_review_state(reviews: list[dict]) -> str:
    """Decisive state of the reviews WITHOUT fabrikant marker ('' if none).

    These are humans or the pr_review step (ADR 0010) — they count additionally.
    Per author only their latest decisive review counts (like GitHub's
    reviewDecision): an earlier CHANGES_REQUESTED is superseded as soon as the same
    author reviews decisively again afterwards — with or without a marker. Otherwise
    an old pr_review verdict would block the PR forever, because all later
    reviews of the same account carry markers. CHANGES_REQUESTED from one author
    beats APPROVED from another."""
    latest: dict[str, dict] = {}
    for r in reviews:
        if r.get("state") in DECISIVE_REVIEW_STATES:
            latest[_login(r)] = r
    plain = {str(r["state"]) for r in latest.values() if not REVIEW_MARKER_RE.search(r.get("body") or "")}
    for state in ("CHANGES_REQUESTED", "APPROVED"):
        if state in plain:
            return state
    return ""


def has_label(item: dict, label: str) -> bool:
    """Does the PR/issue (gh JSON or REST, `labels: [{name}]`) carry the label?"""
    return label in {str(lbl.get("name", "")) for lbl in item.get("labels") or []}


def merge_decision(pr: dict, reviewer: str, open_threads: int, human_label: str = HUMAN_LABEL) -> dict:
    """Merge decision from `gh pr view --json mergeStateStatus,headRefOid,reviews,labels`.

    Approval = review marker 'approved' for the current head SHA, otherwise a
    GitHub review APPROVED. Blocked by CHANGES_REQUESTED without marker
    (human/pr_review step) and by open review threads. Conflict/behind
    (REBASE_STATES) → resolve_conflicts regardless of approval. Label
    APPROVAL_LABEL → always wait (merge only via the approval loop, ADR 0011); `human_label`
    → wait (escalated, ADR 0059)."""
    status = pr.get("mergeStateStatus", "")
    if status in REBASE_STATES:
        return {"action": ACTION_REBASE, "reason": f"{REBASE_STATES[status]} (mergeStateStatus={status})"}
    if has_label(pr, APPROVAL_LABEL):
        return {
            "action": ACTION_WAIT,
            "reason": f"Label '{APPROVAL_LABEL}' — merge only via the approval loop (ADR 0011)",
        }
    if human_label and has_label(pr, human_label):
        return {"action": ACTION_WAIT, "reason": f"Label '{human_label}' — escalated to a human (ADR 0059)"}

    reviews = pr.get("reviews") or []
    plain = latest_plain_review_state(reviews)
    marker = review_verdict(reviews, reviewer)
    head = pr.get("headRefOid", "")
    if plain == "CHANGES_REQUESTED":
        approved, why = False, "GitHub review CHANGES_REQUESTED"
    elif marker is not None and marker[1] != head:
        approved, why = False, f"review marker for old SHA {marker[1][:7]} (head {head[:7]})"
    elif marker is not None:
        approved, why = marker[0] == VERDICT_APPROVED, f"review marker {marker[0]} @ {head[:7]}"
    elif plain == "APPROVED":
        approved, why = True, "GitHub review APPROVED"
    else:
        approved, why = False, "no review"

    if approved and open_threads:
        approved, why = False, f"{why}, but {open_threads} open review threads"
    if not approved:
        return {"action": ACTION_WAIT, "reason": why}
    if status in MERGE_STATES:
        return {"action": ACTION_MERGE, "reason": why}
    blocker = WAIT_STATES.get(status, "unknown merge status")
    return {"action": ACTION_WAIT, "reason": f"{why}, but {blocker} (mergeStateStatus={status})"}


# ── Base sync ──

SYNC_UPDATED, SYNC_CURRENT, SYNC_CONFLICT, SYNC_PENDING = "updated", "up_to_date", "conflict", "pending"
CONFLICT_LABEL = "fabrikant-conflict"
MERGEABLE_STATE_DIRTY = "dirty"  # REST `mergeable_state`: merge conflict with the base


def sync_decision(pr: dict, behind_by: int) -> dict:
    """Action from REST `pulls/{n}` + `behind_by` (compare base...head); "update" = bring up to date.

    `mergeable: null` means GitHub is still computing → pending (the next run decides)."""
    if pr.get("mergeable") is False or pr.get("mergeable_state") == MERGEABLE_STATE_DIRTY:
        return {"action": SYNC_CONFLICT, "reason": "Merge conflict with the base"}
    if pr.get("mergeable") is None:
        return {"action": SYNC_PENDING, "reason": "GitHub is still computing mergeability"}
    if behind_by:
        return {"action": "update", "reason": f"{behind_by} commit(s) behind the base"}
    return {"action": SYNC_CURRENT, "reason": "up to date with base"}


SYNC_QUEUED, SYNC_QUEUE_MANAGED = "queued", "queue_managed"
QUEUE_KEEP, QUEUE_SKIP = "keep", "skip"
MERGE_QUEUE_MODES = (QUEUE_KEEP, QUEUE_SKIP)
# `PullRequest.mergeQueue`: the queue of the PR's base branch (null: none); `mergeQueueEntry`: its place in it.
MERGE_QUEUE_QUERY = """
query($owner: String!, $name: String!, $num: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $num) { mergeQueue { id } mergeQueueEntry { state position } }
  }
}
"""


class MergeQueueUnknown(Exception):
    """The merge-queue state of a PR could not be read."""


def fetch_merge_queue(repo: str, num: int) -> tuple[bool, dict | None]:
    """(the PR's base requires a merge queue, the PR's queue entry or None)."""
    owner, name = repo.split("/", 1)
    data = _gh_json(
        "api",
        "graphql",
        "-f",
        f"query={MERGE_QUEUE_QUERY}",
        "-f",
        f"owner={owner}",
        "-f",
        f"name={name}",
        "-F",
        f"num={num}",
    )
    pr = ((data.get("data") or {}).get("repository") or {}).get("pullRequest")
    if data.get("errors") or not isinstance(pr, dict):
        # an answer without the PR must not read as "no queue": updating a queued PR drops it from the queue
        raise MergeQueueUnknown(str(data.get("errors") or "pull request missing in the answer")[:200])
    return pr.get("mergeQueue") is not None, pr.get("mergeQueueEntry")


def queue_sync_decision(has_queue: bool, entry: dict | None, mode: str) -> dict | None:
    """Replaces an "update" decision for a base with a merge queue (None: update as usual)."""
    if entry:
        position = entry.get("position") or "?"
        return {
            "action": SYNC_QUEUED,
            "reason": f"in the merge queue (position {position}) — update-branch would remove it",
        }
    if has_queue and mode == QUEUE_SKIP:
        return {
            "action": SYNC_QUEUE_MANAGED,
            "reason": "Base uses a merge queue — the queue tests the PR against the current base",
        }
    return None


def _set_label(repo: str, num: int, label: str, *, present: bool, labels: set[str]) -> None:
    """Add/remove a label, only when needed (GitHub creates a missing label when adding it)."""
    if present and label not in labels:
        _gh_text("api", "-X", "POST", f"repos/{repo}/issues/{num}/labels", "-f", f"labels[]={label}")
    elif not present and label in labels:
        _gh_text("api", "-X", "DELETE", f"repos/{repo}/issues/{num}/labels/{label}")


def sync_base(repo: str, num: int, conflict_label: str = CONFLICT_LABEL, merge_queue: str = "") -> dict:
    """Keep the PR up to date with its base: update-branch when behind, conflict label on a conflict.

    ``merge_queue`` (``keep``/``skip``, "" = off): see the usage text; asked only when the PR would be updated."""
    pr = _gh_json("api", f"repos/{repo}/pulls/{num}")
    head = pr["head"]["sha"]
    labels = {str(lbl.get("name", "")) for lbl in pr.get("labels") or []}
    cmp = _gh_json("api", f"repos/{repo}/compare/{pr['base']['ref']}...{head}")
    result = sync_decision(pr, int(cmp.get("behind_by") or 0))
    if result["action"] == "update" and merge_queue:
        try:
            result = queue_sync_decision(*fetch_merge_queue(repo, num), merge_queue) or result
        except MergeQueueUnknown as e:
            result = {"action": SYNC_PENDING, "reason": f"merge queue status unknown, no update ({e})"}
    if result["action"] == "update":
        try:
            _gh_text("api", "-X", "PUT", f"repos/{repo}/pulls/{num}/update-branch", "-f", f"expected_head_sha={head}")
            result["action"] = SYNC_UPDATED
        except subprocess.CalledProcessError as e:
            if HTTP_UNPROCESSABLE not in (e.stderr or ""):
                raise
            # 422: merge conflict — or the head has moved since it was read (expected_head_sha);
            # then the next run decides, instead of waking the conflict agent for nothing.
            conflict = "conflict" in (e.stderr or "").lower()
            result = {
                "action": SYNC_CONFLICT if conflict else SYNC_PENDING,
                "reason": f"update-branch rejected (HTTP 422{', conflict' if conflict else ', head moved'})",
            }
    if result["action"] != SYNC_PENDING:
        _set_label(repo, num, conflict_label, present=result["action"] == SYNC_CONFLICT, labels=labels)
    return {**result, "head": head}


# ── Posting a review ──


def _overflow_section(comments: list[dict]) -> str:
    notes = [f"**`{c.get('path')}:{c.get('line')}`**\n{c.get('body', '')}" for c in comments]
    return OVERFLOW_HEADING + "\n\n" + "\n\n".join(notes)


# ── Posting a review ──


VERDICTS = tuple(REVIEW_EVENTS)  # approved | changes_requested
_SHA_RE = re.compile(r"[0-9a-f]{40}")


def _resolve_run_id(run_id: str = "") -> str:
    """Run id to stamp / match: the explicit argument, else `$FABRIKANT_RUN_ID` (shell and one-shot agent steps carry it)."""
    return (run_id or os.environ.get(RUN_ID_ENV, "")).strip()


def _review_marker(verdict: str, sha: str, run_id: str = "") -> str:
    """Verdict marker (ADR 0024): verdict + reviewed commit, stamped with the posting run if known."""
    run = f" run={run_id}" if run_id else ""
    return f"<!-- fabrikant-review verdict={verdict} sha={sha}{run} -->"


def with_verdict_marker(payload: dict, sha: str, run_id: str = "") -> dict:
    """Payload with verdict marker: if the body has none, the host builds it from the field `verdict` and
    the reviewed head SHA (`sha`, from the host). That way a forgotten marker does not sink a finished
    review; other fabrikant markers in the body (forged by the agent) are stripped. A marker in the body
    takes precedence (old format) — unless a run id is known and the marker is not stamped with it,
    in which case the host stamps this run onto it (verdict/SHA stay the body's). ValueError if both
    are missing or invalid."""
    body = str(payload.get("body") or "")
    run_id = _resolve_run_id(run_id)
    if m := REVIEW_MARKER_RE.search(body):
        if not run_id or m.group(3) == run_id:
            return payload
        marker = _review_marker(m.group(1), m.group(2), run_id)
        return {**payload, "body": body[: m.start()] + marker + body[m.end() :]}
    verdict = str(payload.get("verdict") or "").strip().lower().replace(" ", "_")
    if verdict not in VERDICTS:
        raise ValueError(f"review without verdict: `verdict` must be {' | '.join(VERDICTS)} (is {verdict!r})")
    if not _SHA_RE.fullmatch(sha or ""):
        raise ValueError("Review without marker and without --sha: reviewed commit unknown")
    marker = _review_marker(verdict, sha, run_id)
    return {**payload, "body": f"{_strip_markers(body).rstrip()}\n{marker}"}


def _insert_before_marker(body: str, section: str) -> str:
    """Insert a section before the verdict marker (the marker stays the last line)."""
    m = REVIEW_MARKER_RE.search(body)
    if not m:
        return f"{body}\n\n{section}"
    return f"{body[: m.start()].rstrip()}\n\n{section}\n\n{body[m.start() :]}"


def diff_lines(diff: str) -> dict[str, list[set[int]]]:
    """Commentable lines (new state, RIGHT) from a unified diff: per file
    a set of lines per hunk (`+` and context lines)."""
    hunks: dict[str, list[set[int]]] = {}
    path, lineno, current = "", 0, None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[len("+++ b/") :] if line.startswith("+++ b/") else ""
            current = None
        elif m := HUNK_HEADER_RE.match(line):
            lineno, current = int(m.group(1)), set()
            hunks.setdefault(path, []).append(current)
        elif current is not None and line[:1] in (" ", "+"):
            current.add(lineno)
            lineno += 1
    return hunks


def in_diff(comment: dict, hunks: dict[str, list[set[int]]]) -> bool:
    """Do `line` (and, if given, `start_line`) lie in the same hunk of the file?"""
    wanted = {comment.get("line"), comment.get("start_line", comment.get("line"))}
    return any(wanted <= hunk for hunk in hunks.get(comment.get("path") or "", []))


def build_review(
    payload: dict, *, comment_only: bool, inline: bool = True, hunks: dict[str, list[set[int]]] | None = None
) -> dict:
    """GitHub review request from the agent payload `{"body", "comments"}`.

    - The marker in the body is mandatory (verdict + reviewed SHA = `commit_id`).
    - Event: `comment_only` (own PR or --comment-only) → COMMENT, otherwise APPROVE/REQUEST_CHANGES.
    - Inline comments: only lines in `hunks` (if given, see diff_lines),
      at most MAX_INLINE; the rest (or all with inline=False) goes into the summary as a list."""
    body = payload.get("body") or ""
    m = REVIEW_MARKER_RE.search(body)
    if not m:
        raise ValueError("Review body without fabrikant-review marker")
    verdict, sha = m.group(1), m.group(2)
    event = COMMENT_EVENT if comment_only else REVIEW_EVENTS[verdict]

    comments = [{"side": "RIGHT", **c} for c in payload.get("comments") or []]
    keep: list[dict] = []
    overflow: list[dict] = []
    for c in comments:
        anchored = inline and len(keep) < MAX_INLINE and (hunks is None or in_diff(c, hunks))
        (keep if anchored else overflow).append(c)
    if overflow:
        body = _insert_before_marker(body, _overflow_section(overflow))
    return {"commit_id": sha, "event": event, "body": body, "comments": keep}


REFS_HEADING = "### Referenced issues"


def with_issue_refs(payload: dict, refs: RefContext, issue_refs: tuple[IssueRef, ...]) -> dict:
    """Review payload with checked issue references (`issue_refs`, from `IssueRef.parse_all`; invalid ones
    are dropped) and defused free `#N` (summary and inline comments). The references form their own
    section before the verdict marker. The reviewer decides on their own — their
    `covered_by`/`duplicate_of` are not mere proposals."""
    issue_refs = refs.valid(issue_refs, "Review")
    allowed = refs.allowed_numbers(issue_refs)
    body = defuse_issue_refs(payload.get("body") or "", allowed)
    if issue_refs:
        body = _insert_before_marker(body, f"{REFS_HEADING}\n{refs.render(issue_refs, proposed=False)}")
    comments = [
        {**c, "body": defuse_issue_refs(str(c.get("body") or ""), allowed)} for c in payload.get("comments") or []
    ]
    return {**payload, "body": body, "comments": comments}


def already_reviewed(reviews: list[dict], reviewer: str, sha: str, run_id: str = "") -> bool:
    """Is there already a review by the reviewer with a marker for this SHA? (retry protection)

    With a run id known (`run_id` argument or `$FABRIKANT_RUN_ID`) only a marker stamped with
    exactly that run counts — another run's review on the same SHA does not make this run's
    review unnecessary. Without a run id, any marker for the SHA counts (markers posted before
    `run=` existed stay valid)."""
    run_id = _resolve_run_id(run_id)
    return any(
        _login(r) == reviewer
        and (m := REVIEW_MARKER_RE.search(r.get("body") or ""))
        and m.group(2) == sha
        and (not run_id or m.group(3) == run_id)
        for r in reviews
    )


def review_check(pr: dict, reviewer: str, sha: str = "", run_id: str = "") -> dict:
    """Result of `review-check` from `gh pr view --json headRefOid,reviews` (see module doc)."""
    head = str(pr.get("headRefOid") or "")
    target = sha or head
    if already_reviewed(pr.get("reviews") or [], reviewer, target, run_id):
        return {"reviewed": True, "reason": f"review by {reviewer} for {target[:7]} exists", "head": head}
    if sha and sha != head:
        return {
            "reviewed": True,
            "reason": f"head moved {sha[:7]} → {head[:7]} — next run reviews it",
            "head": head,
        }
    return {"reviewed": False, "reason": f"no review by {reviewer} for {target[:7]} posted", "head": head}


def post_review(
    repo: str, num: int, payload: dict, *, comment_only: bool = False, sha: str = "", run_id: str = ""
) -> dict:
    """Post a review (see build_review); only for the current head SHA,
    idempotent per run and SHA (another run's review on the same SHA does not block this run's),
    inline outside the diff → summary, 422 → without inline.
    `comment_only` forces a COMMENT review (own PRs always get one).
    `sha` = reviewed commit (host); with it, the field `verdict` in the payload suffices (with_verdict_marker).
    `run_id` stamps the marker (default: `$FABRIKANT_RUN_ID`)."""
    run_id = _resolve_run_id(run_id)
    if not run_id:
        warn(
            "post-review: no run id known (--run / $FABRIKANT_RUN_ID) — marker is not stamped; "
            "a review-check with a run id will not match it"
        )
    payload = with_verdict_marker(payload, sha, run_id)
    reviewer = reviewer_login()
    pr = _gh_json("pr", "view", str(num), "--repo", repo, "--json", "author,reviews,headRefOid")
    comment_only = comment_only or _login(pr) == reviewer
    issue_refs = IssueRef.parse_all(payload.get("refs"), "Review")
    ctx = RefContext(
        pr=num,
        issues=resolve_issues(repo, {r.issue for r in issue_refs}),
        closing=frozenset(closing_issues(repo, num)),
    )
    payload = with_issue_refs(payload, ctx, issue_refs)
    hunks = diff_lines(_gh_text("pr", "diff", str(num), "--repo", repo))
    request = build_review(payload, comment_only=comment_only, hunks=hunks)
    sha, head = request["commit_id"], pr.get("headRefOid", "")
    if sha != head:
        # Payload for an old commit: neither post nor report "done" via idempotency.
        return {"posted": False, "stale": True, "reason": f"marker SHA {sha[:7]} ≠ head {head[:7]} — review again"}
    if already_reviewed(pr.get("reviews") or [], reviewer, head, run_id):
        return {"posted": False, "reason": f"review for {head[:7]} already exists"}

    endpoint = f"repos/{repo}/pulls/{num}/reviews"
    try:
        res = _gh_json("api", "--method", "POST", endpoint, "--input", "-", stdin=json.dumps(request))
        return {"posted": True, "url": res.get("html_url", ""), "inline": len(request["comments"])}
    except subprocess.CalledProcessError as e:
        if HTTP_UNPROCESSABLE not in (e.stderr or "") or not request["comments"]:
            raise
    request = build_review(payload, comment_only=comment_only, inline=False)
    res = _gh_json("api", "--method", "POST", endpoint, "--input", "-", stdin=json.dumps(request))
    return {"posted": True, "url": res.get("html_url", ""), "inline": 0, "fallback": "Inline rejected (422)"}
