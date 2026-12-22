"""Comment collection, issue references, follow-ups and replies for pr-status.

Handles new-comment filtering, issue-reference checking, follow-up issues, reply context,
reply drafts, planning and posting."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

try:
    from ._pr_status_common import (
        BUILDER_ESCALATION_KINDS,
        ESCALATE_MARKER_RE,
        HUMAN_INPUT_NOTICE_RE,
        HUMAN_LABEL,
        REPLY_MARKER_RE,
        ReasonCode,
        _strip_markers,
        has_label,
    )
    from ._pr_status_gh import (
        RESOLVE_MUTATION,
        _gh_json,
        _gh_text,
        _login,
        fetch_paged,
        fetch_threads,
        thread_for_comment,
        warn,
    )
except ImportError:
    _dir = str(Path(__file__).resolve().parent)
    if _dir not in sys.path:
        sys.path.insert(0, _dir)
    from _pr_status_common import (  # pyright: ignore[reportMissingImports]
        BUILDER_ESCALATION_KINDS,
        ESCALATE_MARKER_RE,
        HUMAN_INPUT_NOTICE_RE,
        HUMAN_LABEL,
        REPLY_MARKER_RE,
        ReasonCode,
        _strip_markers,
        has_label,
    )
    from _pr_status_gh import (  # pyright: ignore[reportMissingImports]
        RESOLVE_MUTATION,
        _gh_json,
        _gh_text,
        _login,
        fetch_paged,
        fetch_threads,
        thread_for_comment,
        warn,
    )

# ── New comments ──


def load_replied(path: Path) -> dict:
    """State `{"<key>": true}`; missing/broken → {}."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def collect_comments(num: int, issue: list[dict], reviews: list[dict], inline: list[dict]) -> list[dict]:
    """All three comment sources normalized. State keys: `<num>-<id>` (PR comment,
    compatible with the old state), `<num>-review-<id>`, `<num>-inline-<id>`."""
    items = [
        {"key": f"{num}-{c['id']}", "kind": "comment", "created": c.get("created_at", ""), "src": c} for c in issue
    ]
    items += [
        {"key": f"{num}-review-{r['id']}", "kind": "review", "created": r.get("submitted_at", ""), "src": r}
        for r in reviews
        if (r.get("body") or "").strip()  # reviews with inline comments only have no text of their own
    ]
    for c in inline:
        item = {"key": f"{num}-inline-{c['id']}", "kind": "inline", "created": c.get("created_at", ""), "src": c}
        item |= {"path": c.get("path"), "line": c.get("line") or c.get("original_line")}
        item["in_reply_to"] = c.get("in_reply_to_id")
        items.append(item)
    for item in items:
        src = item.pop("src")
        item |= {"id": src["id"], "author": _login(src), "body": src.get("body") or "", "url": src.get("html_url", "")}
        item["bot"] = ((src.get("user") or src.get("author") or {}).get("type") or "") == "Bot"
    return sorted(items, key=lambda i: i["created"])


# Receipts of machine reviewers (e.g. Codex): a summary per round or a status comment, the findings
# are inline comments. Counted as new comments, the builder would answer a receipt every round
# ("nothing to act on").
BOT_RECEIPT_MARKERS = ("<!-- codex-review-receipt", "<!-- codex-pull-request-review-summary")
_RE_URL_RE = re.compile(r"^\s*Re:\s*<?(\S+?)>?\s*$", re.MULTILINE)


def marker_replied_keys(items: list[dict]) -> set[str]:
    """Keys that our own replies (marker) mark as answered: explicitly via `re=`, otherwise
    implicitly — inline reply → thread root (`in_reply_to`), PR comment → `Re: <url>` line."""
    by_url = {i["url"]: i["key"] for i in items if i.get("url")}
    keys: set[str] = set()
    for i in items:
        marks = list(REPLY_MARKER_RE.finditer(i["body"]))
        if not marks:
            continue
        for m in marks:
            keys.update(k for k in (m.group(1) or "").split(",") if k)
        if i.get("in_reply_to"):
            keys.add(i["key"].rsplit("-", 1)[0] + f"-{i['in_reply_to']}")
        keys.update(by_url[u] for u in _RE_URL_RE.findall(i["body"]) if u in by_url)
    return keys


def is_bot_receipt(item: dict) -> bool:
    """Summary/receipt of a machine reviewer without findings of its own (PR comment or review text)."""
    return item["bot"] and item["kind"] != "inline" and any(m in item["body"] for m in BOT_RECEIPT_MARKERS)


def new_comments(
    items: list[dict], replied: dict | None = None, keep_bots: Collection[str] | None = None
) -> list[dict]:
    """Unanswered foreign comments: no own reply marker in the text, key neither in a
    `re=` marker on the PR nor in the (optional, old) state, no bot receipt (`is_bot_receipt`),
    no escalation comment of the host (marker; the human answers in the fabrikant gate), no notice about a
    `human_input` request (the answer reaches the builder from fabrikant, never as a comment).
    `keep_bots` set → bot comments (CI, code review bots) are dropped, except those of these accounts
    (normalized logins, e.g. QA reviewer app and Codex; empty = drop all bots)."""
    done = marker_replied_keys(items) | set(replied or {})
    return [
        i
        for i in items
        if i["key"] not in done
        and not REPLY_MARKER_RE.search(i["body"])
        and not ESCALATE_MARKER_RE.search(i["body"])  # host notice, not review input
        and not HUMAN_INPUT_NOTICE_RE.search(i["body"])  # notice about a human_input request (ADR 0078)
        and not is_bot_receipt(i)
        and (keep_bots is None or not i["bot"] or i["author"] in keep_bots)
    ]


# ── Issue references, candidate list, follow-up issues ──
#
# Agents have no GitHub access. If they want to argue with existing issues, they name them
# structurally (`refs`); the host resolves and checks every number live when posting. Free `#N` in the
# text without backing are defused (code span instead of autolink) — otherwise GitHub links
# every number, including made-up ones. Follow-up issues are also created only by the host.

REF_RELATIONS = {"covered_by": "covered by", "duplicate_of": "duplicate of", "blocked_by": "blocked by"}
DEFER_RELATIONS = frozenset({"covered_by", "duplicate_of"})  # defer a point — only with reviewer consent
MAX_REFS = 3
MAX_REF_WHY = 200
MAX_TITLE_IN_REF = 100
# Deliberately NOT the `fabrikant` trigger label: refine/develop do not pick up follow-ups on their own.
FOLLOWUP_LABEL = "fabrikant-followup"
MAX_FOLLOWUPS_PER_PR = 2
MAX_FOLLOWUP_TITLE = 120
MAX_FOLLOWUP_BODY = 4000
FOLLOWUP_MARKER_RE = re.compile(r"<!-- fabrik(?:ant)?-followup pr=(\d+) re=([\w,-]+) -->")
COMPLETED = "completed"
_FREE_ISSUE_REF_RE = re.compile(r"(?<![\w/&`#])#(\d+)\b")
_FENCE_RE = re.compile(r"(```.*?```)", re.S)
DEFAULT_CLOSED_DAYS = 90
DEFAULT_EXCERPT_CHARS = 300
CLOSING_ISSUES_QUERY = """
query($owner: String!, $name: String!, $num: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $num) { closingIssuesReferences(first: 20) { nodes { number } } }
  }
}"""


@dataclass(frozen=True)
class IssueRef:
    """Structured reference of an agent to an existing issue."""

    issue: int
    relation: str
    why: str = ""

    @classmethod
    def parse(cls, raw: object, where: str) -> IssueRef:
        """Check one reference from agent output (untrusted). ValueError on an invalid shape."""
        issue = raw.get("issue") if isinstance(raw, dict) else None
        relation = raw.get("relation") if isinstance(raw, dict) else None
        why = (raw.get("why") if isinstance(raw, dict) else "") or ""
        if not isinstance(issue, int) or isinstance(issue, bool) or issue <= 0:
            raise ValueError(f"{where}: ref without valid issue number: {raw!r:.80}")
        if relation not in REF_RELATIONS:
            raise ValueError(f"{where}: relation {relation!r} not allowed ({sorted(REF_RELATIONS)})")
        if not isinstance(why, str) or len(why) > MAX_REF_WHY:
            raise ValueError(f"{where}: why must be text of at most {MAX_REF_WHY} characters")
        return cls(issue, relation, _strip_markers(why).strip())

    @classmethod
    def parse_all(cls, raw: object, where: str) -> tuple[IssueRef, ...]:
        """`refs` from agent output (untrusted), lenient: `refs` are optional, one invalid
        entry should not sink the whole review/reply. Invalid entries (and everything beyond
        MAX_REFS) are dropped and reported via `warn`."""
        if raw is None:
            return ()
        if not isinstance(raw, list):
            warn(f"{where}: refs is not a list, discarded: {raw!r:.80}")
            return ()
        refs = []
        for r in raw:
            try:
                refs.append(cls.parse(r, where))
            except ValueError as e:
                warn(f"{e} — reference discarded")
        if len(refs) > MAX_REFS:
            warn(f"{where}: {len(refs)} refs, only the first {MAX_REFS} are used")
        return tuple(refs[:MAX_REFS])


@dataclass(frozen=True)
class FollowUp:
    """Follow-up issue proposed by the builder; the host creates it."""

    title: str
    body: str

    @classmethod
    def parse(cls, raw: object, where: str) -> FollowUp | None:
        if raw is None:
            return None
        title = raw.get("title") if isinstance(raw, dict) else None
        body = raw.get("body") if isinstance(raw, dict) else None
        if not isinstance(title, str) or not title.strip() or len(title) > MAX_FOLLOWUP_TITLE:
            raise ValueError(f"{where}: follow_up.title missing or longer than {MAX_FOLLOWUP_TITLE} characters")
        if not isinstance(body, str) or not body.strip() or len(body) > MAX_FOLLOWUP_BODY:
            raise ValueError(f"{where}: follow_up.body missing or longer than {MAX_FOLLOWUP_BODY} characters")
        clean = _strip_markers(body)
        return cls(" ".join(title.split()), FOLLOWUP_MARKER_RE.sub("", clean).strip())


@dataclass(frozen=True)
class RefContext:
    """What the host knows about issues, to check and render references.

    issues: issues resolved live (number → REST object; missing = does not exist).
    closing: issues the PR closes (its own issues — neither blockers nor "already done by").
    followups: follow-up numbers, already existing or created in this run (keys → number)."""

    pr: int = 0
    issues: Mapping[int, dict] = field(default_factory=dict)
    closing: frozenset[int] = frozenset()
    followups: Mapping[str, int] = field(default_factory=dict)

    def allowed_numbers(self, refs: tuple[IssueRef, ...]) -> set[int]:
        return {r.issue for r in refs} | set(self.closing) | set(self.followups.values()) | {self.pr}

    def problem(self, r: IssueRef) -> str:
        """Why the reference is not valid against the resolved issues (``""`` = valid)."""
        item = self.issues.get(r.issue)
        if item is None:
            return f"#{r.issue} does not exist in this repo"
        if "pull_request" in item:
            return f"#{r.issue} is a PR, not an issue"
        if r.issue in self.closing:
            return f"#{r.issue} is this PR's own issue"
        state, reason = item.get("state"), item.get("state_reason")
        if r.relation in DEFER_RELATIONS and not (state == "open" or reason == COMPLETED):
            return f"#{r.issue} is {state}/{reason} — not usable as {r.relation}"
        if r.relation == "blocked_by" and state != "open":
            return f"#{r.issue} is not open — not a blocker"
        return ""

    def valid(self, refs: tuple[IssueRef, ...], where: str) -> tuple[IssueRef, ...]:
        """Only the valid references; report dropped ones via `warn` (see IssueRef.parse_all)."""
        keep = []
        for r in refs:
            if why := self.problem(r):
                warn(f"{where}: {why} — reference discarded")
            else:
                keep.append(r)
        return tuple(keep)

    def render(self, refs: tuple[IssueRef, ...], *, proposed: bool) -> str:
        """Reference lines with title (defused) — the reader sees which issue is meant."""
        lines = []
        for r in refs:
            title = _safe_title(str(self.issues[r.issue].get("title") or ""))
            note = " — proposed, reviewer to confirm" if proposed and r.relation in DEFER_RELATIONS else ""
            why = f": {r.why}" if r.why else ""
            lines.append(f"→ {REF_RELATIONS[r.relation]} #{r.issue} “{title}”{why}{note}")
        return "\n".join(lines)


def _safe_title(title: str) -> str:
    """Issue title (untrusted) for a comment: single line, truncated, without markers/mentions/autolinks."""
    t = " ".join(_strip_markers(title).split())[:MAX_TITLE_IN_REF]
    # A title is plain text: no entity of it may decode (`&commat;name` would mention).
    return _FREE_ISSUE_REF_RE.sub(r"`#\1`", t.replace("&", "&\u200b").replace("@", "@\u200b"))


def defuse_issue_refs(text: str, allowed: set[int]) -> str:
    """Write free `#N` outside code blocks that are not in `allowed` as a code span
    (no autolink to a possibly made-up issue)."""
    parts = _FENCE_RE.split(text)
    for i in range(0, len(parts), 2):  # odd indices = code blocks
        parts[i] = _FREE_ISSUE_REF_RE.sub(
            lambda m: m.group(0) if int(m.group(1)) in allowed else f"`{m.group(0)}`", parts[i]
        )
    return "".join(parts)


def closing_issues(repo: str, num: int) -> list[int]:
    """Issues that PR `num` closes according to GitHub (`Closes #N`)."""
    owner, name = repo.split("/", 1)
    data = _gh_json(
        "api",
        "graphql",
        "-f",
        f"query={CLOSING_ISSUES_QUERY}",
        "-f",
        f"owner={owner}",
        "-f",
        f"name={name}",
        "-F",
        f"num={num}",
    )
    nodes = data["data"]["repository"]["pullRequest"]["closingIssuesReferences"]["nodes"]
    return [int(n["number"]) for n in nodes]


def resolve_issues(repo: str, numbers: set[int]) -> dict[int, dict]:
    """Resolve issues live (missing/inaccessible ones are left out → count as non-existent)."""
    found = {}
    for n in sorted(numbers):
        try:
            found[n] = _gh_json("api", f"repos/{repo}/issues/{n}")
        except subprocess.CalledProcessError:
            continue
    return found


# ── Review context for the review-pr loop (ADR 0071 s.2) ──
#
# The engine posts the review and the review agent holds no host token: it cannot load the linked
# issue's acceptance criteria or the quality report. These read-only commands do it on the host
# (`cmd` extra_context entries; their output reaches the prompt as untrusted data). GitHub-only.

QUALITY_MARKER_RE = re.compile(r"<!-- fabrikant-quality sha=[0-9a-f]{7,40} -->")
MAX_LINKED_ISSUE_BODY_CHARS = 6000
MAX_QUALITY_REPORT_CHARS = 6000


def linked_issues(repo: str, num: int) -> dict:
    """`linked-issues`: title + body of the issues the PR closes (GitHub's `Closes/Fixes #N`
    resolution, see closing_issues), each body capped. Untrusted data."""
    issues = resolve_issues(repo, set(closing_issues(repo, num)))
    return {
        "issues": [
            {
                "number": issue["number"],
                "title": str(issue.get("title") or ""),
                "body": str(issue.get("body") or "")[:MAX_LINKED_ISSUE_BODY_CHARS],
            }
            for issue in issues.values()
        ]
    }


def quality_report(repo: str, num: int) -> dict:
    """`quality-report`: the latest `fabrikant-quality` comment on the PR, capped; empty report
    if there is none."""
    comments = fetch_paged(f"repos/{repo}/issues/{num}/comments")
    latest = next((c for c in reversed(comments) if QUALITY_MARKER_RE.search(c.get("body") or "")), None)
    if latest is None:
        return {"report": "", "reason": "no fabrikant-quality comment"}
    return {"report": str(latest.get("body") or "")[:MAX_QUALITY_REPORT_CHARS]}


def existing_followups(repo: str, num: int) -> dict[str, int]:
    """Follow-ups the host has already created for PR `num`: keys (`re=`) → issue number."""
    out = {}
    for item in fetch_paged(f"repos/{repo}/issues?state=all&labels={FOLLOWUP_LABEL}"):
        m = FOLLOWUP_MARKER_RE.search(item.get("body") or "")
        if m and int(m.group(1)) == num and "pull_request" not in item:
            out[m.group(2)] = int(item["number"])
    return out


def followup_body(follow_up: FollowUp, *, num: int, keys: str, source_url: str) -> str:
    return (
        f"{follow_up.body}\n\n---\nFollow-up from #{num}"
        + (f" ({source_url})" if source_url else "")
        + ". Created by fabrikant; add the `fabrikant` label to let fabrikant refine and implement it.\n\n"
        + f"<!-- fabrikant-followup pr={num} re={keys} -->"
    )


def issue_candidates(items: list[dict], *, closed_since: str, excerpt: int) -> list[dict]:
    """Candidate list (lookup for agents, untrusted) from REST issues: open ones + those closed
    since `closed_since` (ISO), without PRs. Provider-neutral schema."""
    out = []
    for it in items:
        if "pull_request" in it:
            continue
        if it.get("state") == "closed" and str(it.get("closed_at") or "") < closed_since:
            continue
        body = " ".join(str(it.get("body") or "").split())
        out.append(
            {
                "id": str(it.get("number")),
                "number": it.get("number"),
                "url": it.get("html_url", ""),
                "title": it.get("title", ""),
                "state": it.get("state", ""),
                "state_reason": it.get("state_reason") or "",
                "labels": [str(lbl.get("name", "")) for lbl in it.get("labels") or []],
                "excerpt": body[:excerpt],
            }
        )
    return sorted(out, key=lambda c: c["number"] or 0)


def write_issue_candidates(repo: str, out: Path, *, closed_days: int, excerpt: int) -> dict:
    """`issue-candidates`: write the candidate list to `out`."""
    since = (datetime.now(UTC) - timedelta(days=closed_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    items = fetch_paged(f"repos/{repo}/issues?state=open") + fetch_paged(
        f"repos/{repo}/issues?state=closed&since={since}"
    )
    seen: dict[int, dict] = {it["number"]: it for it in items}
    candidates = issue_candidates(list(seen.values()), closed_since=since, excerpt=excerpt)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(candidates, ensure_ascii=False, indent=1))
    return {"written": str(out), "issues": len(candidates), "closed_since": since}


# ── PR reply: gate (before the agent) and posting (after the push) ──

REPLY_DIR_COMMENTS = "comments.json"
REPLY_DIR_CONTEXT = "context.json"
REPLY_DIR_DRAFTS = "replies.json"
FIX_COMMIT_PREFIX = "fabrikant: address review"  # commit message of the fix commits (round counter)
DEFAULT_MAX_REPLY_COMMENTS = 5
DEFAULT_MAX_FIX_ROUNDS = 3
COMMIT_PLACEHOLDER = "{commit}"
MAX_REPLY_CHARS = 6000
_COMMENT_FIELDS = ("key", "kind", "id", "author", "created", "body", "url", "path", "line", "in_reply_to")


def reply_context(
    pr: dict,
    comments: list[dict],
    fix_commits: list[dict],
    *,
    head_prefix: str,
    max_comments: int,
    max_rounds: int,
    human_label: str = HUMAN_LABEL,
) -> tuple[dict, list[dict]]:
    """(result, comments for the agent) from the PR state and the new comments."""
    head_ref = str(pr.get("headRefName") or "")
    if head_prefix and not head_ref.startswith(head_prefix):
        return {"action": "skip", "reason": f"branch {head_ref!r} is not a {head_prefix}* PR"}, []
    if human_label and has_label(pr, human_label):
        return {"action": "skip", "reason": f"Label '{human_label}' — waiting for a human (ADR 0059)"}, []
    if not comments:
        return {"action": "skip", "code": ReasonCode.NO_NEW_COMMENTS, "reason": "no new comments"}, []
    # Humans first (stable sort, otherwise chronological): an instruction from the team lands in the next
    # round, even if machine reviewers would already fill the limit.
    by_priority = sorted(comments, key=lambda c: bool(c.get("bot")))
    picked = [{k: c.get(k) for k in _COMMENT_FIELDS} for c in by_priority[:max_comments]]
    ctx = {
        "action": "reply",
        "reason": f"{len(picked)} of {len(comments)} new comment(s)",
        "pr": pr.get("number"),
        "head_ref": head_ref,
        "head_sha": pr.get("headRefOid", ""),
        "base_ref": pr.get("baseRefName", ""),
        "fix_rounds": len(fix_commits),
        "fix_allowed": len(fix_commits) < max_rounds,
        "fix_commits": fix_commits,  # earlier fix commits: cite them in a re-run instead of {commit}
    }
    return ctx, picked


def _commit_message(c: dict) -> str:
    return str((c.get("commit") or {}).get("message") or "")


def _commit_date(c: dict) -> str:
    """Committer time (ISO, UTC) of a `GET pulls/{n}/commits` entry; GitHub signs API commits on push,
    so the time is the push."""
    return str(((c.get("commit") or {}).get("committer") or {}).get("date") or "")


def budget_start(issue_comments: list[dict]) -> str:
    """Start of the current fix budget (ADR 0059 §5, fresh budget after a resume): time of the last
    escalation comment (marker), otherwise ``""`` (= since the PR started). While the label is set,
    no fix commit is made — "since the last escalation" therefore means "since the last resume",
    and every resume gives the builder `max_rounds` rounds again."""
    stamps = [str(c.get("created_at") or "") for c in issue_comments if ESCALATE_MARKER_RE.search(c.get("body") or "")]
    return max(stamps, default="")


def _in_budget(c: dict, since: str) -> bool:
    return _commit_message(c).startswith(FIX_COMMIT_PREFIX) and (not since or _commit_date(c) > since)


def _fix_commits(repo: str, num: int, since: str = "") -> list[dict]:
    """Fix commits of the PR (`FIX_COMMIT_PREFIX`) in the current budget (after `since`, see budget_start):
    [{sha (short), message (first line)}]."""
    return [
        {"sha": str(c.get("sha", ""))[:7], "message": _commit_message(c).splitlines()[0]}
        for c in fetch_paged(f"repos/{repo}/pulls/{num}/commits")
        if _in_budget(c, since)
    ]


def write_reply_context(
    repo: str,
    num: int,
    out: Path,
    *,
    keep_bots: Collection[str],
    head_prefix: str,
    max_comments: int,
    max_rounds: int,
    human_label: str = HUMAN_LABEL,
) -> dict:
    """`reply-context`: write the gate files (see module doc)."""
    fields = "number,headRefName,headRefOid,baseRefName,labels"
    pr = _gh_json("pr", "view", str(num), "--repo", repo, "--json", fields)
    limits = {"head_prefix": head_prefix, "max_comments": max_comments, "max_rounds": max_rounds}
    gate = reply_context(pr, [], [], **limits, human_label=human_label)[0]
    if gate.get("code") != ReasonCode.NO_NEW_COMMENTS:
        return gate  # branch prefix or escalation: do not even load the comments
    issue_comments = fetch_paged(f"repos/{repo}/issues/{num}/comments")
    items = collect_comments(
        num,
        issue_comments,
        fetch_paged(f"repos/{repo}/pulls/{num}/reviews"),
        fetch_paged(f"repos/{repo}/pulls/{num}/comments"),
    )
    fresh = new_comments(items, keep_bots=keep_bots)
    fixes = _fix_commits(repo, num, budget_start(issue_comments)) if fresh else []
    ctx, picked = reply_context(pr, fresh, fixes, **limits, human_label=human_label)
    if ctx["action"] == "reply":
        # For references and follow-ups (the agent cannot ask GitHub): own issues + existing follow-ups.
        ctx["closing_issues"] = closing_issues(repo, num)
        ctx["followups"] = [{"keys": k, "number": n} for k, n in existing_followups(repo, num).items()]
        ctx["followups_left"] = max(0, MAX_FOLLOWUPS_PER_PR - len(ctx["followups"]))
        out.mkdir(parents=True, exist_ok=True)
        (out / REPLY_DIR_COMMENTS).write_text(json.dumps(picked, ensure_ascii=False, indent=2))
        (out / REPLY_DIR_CONTEXT).write_text(json.dumps(ctx, ensure_ascii=False, indent=2))
        (out / REPLY_DIR_DRAFTS).unlink(missing_ok=True)  # never post drafts of an earlier run
    return ctx


@dataclass(frozen=True)
class ReplyDraft:
    """One reply draft of the agent: answers `keys` (from comments.json) with `body`."""

    keys: tuple[str, ...]
    body: str
    resolve: bool = False
    escalate: str = ""  # ADR 0059: "blocked" | "scope" — the host sets the label afterwards
    refs: tuple[IssueRef, ...] = ()  # references to existing issues (the host checks them live)
    follow_up: FollowUp | None = None  # follow-up issue (the host creates it)

    @classmethod
    def parse(cls, raw: object, known: dict[str, dict]) -> ReplyDraft:
        """Check a draft (agent output = untrusted). ValueError on an invalid draft."""
        if not isinstance(raw, dict):
            raise ValueError(f"Draft is not an object: {raw!r:.80}")
        keys = raw.get("keys")
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
            raise ValueError(f"Draft without valid keys: {raw!r:.80}")
        if unknown := [k for k in keys if k not in known]:
            raise ValueError(f"unknown keys {unknown} (only from comments.json)")
        body = raw.get("body")
        if not isinstance(body, str) or not body.strip():
            raise ValueError(f"Draft for {keys} without text")
        if len(body) > MAX_REPLY_CHARS:
            raise ValueError(f"Draft for {keys} too long ({len(body)} > {MAX_REPLY_CHARS} characters)")
        escalate = raw.get("escalate") or ""
        if escalate not in ("", *BUILDER_ESCALATION_KINDS):
            raise ValueError(f"Draft for {keys}: escalate {escalate!r} not allowed ({BUILDER_ESCALATION_KINDS})")
        body = _strip_markers(body).strip()
        where = f"Draft for {keys}"
        raw_refs = raw.get("refs")
        refs = IssueRef.parse_all(raw_refs, where)
        follow_up = FollowUp.parse(raw.get("follow_up"), where)
        # A deferred point is not done: deferral references/follow-ups resolve no thread
        # — the reviewer decides that in the next round. A dropped reference may have been
        # a deferral: then do not resolve either.
        dropped = raw_refs is not None and (not isinstance(raw_refs, list) or len(refs) < len(raw_refs))
        deferred = follow_up or dropped or any(r.relation in DEFER_RELATIONS for r in refs)
        resolve = bool(raw.get("resolve")) and not deferred
        return cls(tuple(keys), body, resolve, escalate, refs, follow_up)

    @property
    def key_str(self) -> str:
        return ",".join(self.keys)

    def thread(self, known: dict[str, dict]) -> int | None:
        """Root of the inline thread if all keys belong to exactly one — then reply in the thread,
        otherwise a PR comment with a `Re:` reference to all of them."""
        roots = {_thread_root(known[k]) if known[k]["kind"] == "inline" else None for k in self.keys}
        return next(iter(roots)) if len(roots) == 1 else None

    def render(self, known: dict[str, dict], commit: str, refs: RefContext | None = None) -> str:
        """Final text: `{commit}` replaced, unbacked `#N` defused, reference (`Re:`) outside a
        thread, checked references and follow-up link, marker at the end."""
        ctx = refs or RefContext()
        body = defuse_issue_refs(self.body.replace(COMMIT_PLACEHOLDER, commit), ctx.allowed_numbers(self.refs))
        if self.thread(known) is None:
            re_lines = "\n".join(f"Re: {known[k]['url']}" for k in self.keys if known[k].get("url"))
            body = f"{re_lines}\n\n{body}" if re_lines else body
        extra = [ctx.render(self.refs, proposed=True)] if self.refs else []
        if self.follow_up:
            number = ctx.followups.get(self.key_str)
            extra.append(f"→ follow-up #{number}" if number else "→ follow-up (pending)")
        if extra:
            body = f"{body}\n\n" + "\n".join(extra)
        keys = self.key_str
        escalation = f"\n{escalate_marker(self.escalate, keys)}" if self.escalate else ""
        return f"{body}\n\n<!-- fabrikant-reply re={keys} -->{escalation}"


def escalate_marker(kind: str, re_keys: str = "") -> str:
    """Escalation marker (ADR 0059); `re_keys` = comma-separated comment keys (optional)."""
    return f"<!-- fabrikant-escalate kind={kind}{f' re={re_keys}' if re_keys else ''} -->"


def _thread_root(comment: dict) -> int | None:
    return int(comment.get("in_reply_to") or comment["id"])


def plan_replies(
    drafts_raw: object,
    comments: list[dict],
    *,
    commit: str,
    answered: set[str],
    refs: RefContext | None = None,
    followups_left: int = MAX_FOLLOWUPS_PER_PR,
) -> tuple[list[tuple[ReplyDraft, str | None]], list[str], list[str]]:
    """(drafts to post with their text, skipped keys, unanswered keys). An already answered draft
    that asks for resolution stays in the list with text None: only its thread is resolved (again),
    in case the resolution failed after the reply was posted. ValueError on
    invalid drafts, `{commit}` without a new commit, or more new follow-ups than `followups_left`.
    Invalid issue references (against `refs`) are dropped with a warning."""
    known = {c["key"]: c for c in comments}
    ctx = refs or RefContext()
    if not isinstance(drafts_raw, list):
        raise ValueError("replies.json must be a list of drafts")
    drafts = [ReplyDraft.parse(d, known) for d in drafts_raw]
    if not commit and any(COMMIT_PLACEHOLDER in d.body for d in drafts):
        raise ValueError(f"Draft mentions {COMMIT_PLACEHOLDER}, but this run committed nothing")
    covered = {k for d in drafts for k in d.keys}
    if dup := [k for k in covered if sum(k in d.keys for d in drafts) > 1]:
        raise ValueError(f"keys answered more than once: {sorted(dup)}")
    drafts = [replace(d, refs=ctx.valid(d.refs, f"Draft for {list(d.keys)}")) for d in drafts]
    new_followups = [d for d in drafts if d.follow_up and d.key_str not in ctx.followups]
    if len(new_followups) > followups_left:
        raise ValueError(
            f"{len(new_followups)} new follow-ups, {followups_left} still allowed (max. {MAX_FOLLOWUPS_PER_PR} per PR)"
            " — escalate (scope) if more work remains"
        )
    todo: list[tuple[ReplyDraft, str | None]] = [
        (d, d.render(known, commit, ctx) if not set(d.keys) <= answered else None)
        for d in drafts
        if not set(d.keys) <= answered or d.resolve
    ]
    skipped = sorted(k for d in drafts if set(d.keys) <= answered for k in d.keys)
    unanswered = [c["key"] for c in comments if c["key"] not in covered]
    return todo, skipped, unanswered


def _post_comment(repo: str, num: int, text: str, root: int | None) -> dict:
    """Reply in the inline thread (`root`) or as a PR comment."""
    endpoint = (
        f"repos/{repo}/pulls/{num}/comments/{root}/replies"
        if root is not None
        else f"repos/{repo}/issues/{num}/comments"
    )
    return _gh_json("api", "--method", "POST", endpoint, "--input", "-", stdin=json.dumps({"body": text}))


def _create_followups(
    repo: str, num: int, drafts: list[ReplyDraft], known: dict[str, dict], have: dict[str, int]
) -> dict[str, int]:
    """Create missing follow-up issues (label FOLLOWUP_LABEL, marker for idempotency) → keys → number."""
    out = dict(have)
    for d in drafts:
        if not d.follow_up or d.key_str in out:
            continue
        source = next((known[k].get("url", "") for k in d.keys if known[k].get("url")), "")
        payload = {
            "title": d.follow_up.title,
            "body": followup_body(d.follow_up, num=num, keys=d.key_str, source_url=source),
            "labels": [FOLLOWUP_LABEL],
        }
        res = _gh_json("api", "--method", "POST", f"repos/{repo}/issues", "--input", "-", stdin=json.dumps(payload))
        out[d.key_str] = int(res["number"])
    return out


def post_replies(repo: str, num: int, directory: Path, *, commit: str, human_label: str = HUMAN_LABEL) -> dict:
    """`post-replies`: check and post the drafts (see module doc).

    Two phases, so that an invalid draft leaves no orphaned follow-up issues behind:
    first check everything (including issue references resolved live and the follow-up limit), then
    create the follow-ups, then post. If a draft escalates, the host then sets the label `human_label`."""
    comments = json.loads((directory / REPLY_DIR_COMMENTS).read_text())
    context_path = directory / REPLY_DIR_CONTEXT
    context = json.loads(context_path.read_text()) if context_path.exists() else {}
    drafts_path = directory / REPLY_DIR_DRAFTS
    drafts_raw = json.loads(drafts_path.read_text()) if drafts_path.exists() else []
    known = {c["key"]: c for c in comments}
    parsed = [ReplyDraft.parse(d, known) for d in drafts_raw] if isinstance(drafts_raw, list) else []
    have = existing_followups(repo, num) if any(d.follow_up for d in parsed) else {}
    ctx = RefContext(
        pr=num,
        issues=resolve_issues(repo, {r.issue for d in parsed for r in d.refs}),
        closing=frozenset(int(n) for n in context.get("closing_issues") or []),
        followups=have,
    )
    items = collect_comments(
        num,
        fetch_paged(f"repos/{repo}/issues/{num}/comments"),
        fetch_paged(f"repos/{repo}/pulls/{num}/reviews"),
        fetch_paged(f"repos/{repo}/pulls/{num}/comments"),
    )
    answered = marker_replied_keys(items)
    left = max(0, MAX_FOLLOWUPS_PER_PR - len(set(have.values())))
    plan_replies(
        drafts_raw, comments, commit=commit, answered=answered, refs=ctx, followups_left=left
    )  # phase 1: check
    ctx = replace(ctx, followups=_create_followups(repo, num, parsed, known, have))
    todo, skipped, unanswered = plan_replies(
        drafts_raw, comments, commit=commit, answered=answered, refs=ctx, followups_left=left
    )
    posted = []
    for draft, text in todo:
        root = draft.thread(known)
        if text is not None:
            res = _post_comment(repo, num, text, root)
            posted.append({"keys": list(draft.keys), "url": res.get("html_url", "")})
        if (
            root is not None
            and draft.resolve
            and commit
            and (thread := thread_for_comment(fetch_threads(repo, num), root))
            and not thread.get("isResolved")
        ):
            _gh_json("api", "graphql", "-f", f"query={RESOLVE_MUTATION}", "-f", f"id={thread['id']}")
    result: dict = {"posted": posted, "skipped": skipped, "unanswered": unanswered}
    created = {k: n for k, n in ctx.followups.items() if k not in have}
    if created:
        result["followups"] = created
    escalations = [d.escalate for d in parsed if d.escalate]
    if escalations and human_label:
        _gh_text("api", "-X", "POST", f"repos/{repo}/issues/{num}/labels", "-f", f"labels[]={human_label}")
        result["escalated"] = escalations[0]
    return result
