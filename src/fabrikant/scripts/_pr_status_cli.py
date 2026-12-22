"""pr-status — deterministic PR decisions for review-pr/pr-reply (ADR 0024).

The loop agents should not assemble reviews themselves nor derive merge approval
or "new comments" from raw JSON (LLM guessing = self-loops,
double posts, wrong merges). This script encapsulates that via `gh`:

  post-review <num> --repo R --payload state/review-<num>.json [--comment-only] [--sha SHA]
      Post one GitHub review (summary + inline comments) — only for the
      current head SHA, idempotent per SHA, at most MAX_INLINE inline comments.
      Optional `"refs"` in the payload (as for post-replies, checked live) → section "Referenced issues";
      free `#N` without backing are defused. Without a marker in the body: `"verdict": "approved" |
      "changes_requested"` + `--sha` (reviewed commit) → the host builds the marker; fabrikant markers in
      the body (forged by the agent) are stripped.
      `--comment-only`: always COMMENT instead of APPROVE/REQUEST_CHANGES — for repos in
      which the verdict stays advisory and humans approve (team repos with CODEOWNERS).
      Inline lines outside the diff hunks are moved into the summary beforehand;
      422 from GitHub → fallback without any inline comments.
  review-check <num> --repo R [--sha SHA] [--run RUN_ID]
      Check AFTER the review agent: has the reviewer account posted a marker review for SHA (default:
      current head)? An agent can report "done" without having posted. With `--run` (default:
      `$FABRIKANT_RUN_ID`, which shell and one-shot CLI agent steps carry automatically and the shared
      `opencode serve` backend receives in its prompt to pass via `--run`) only a review stamped with this
      run's id counts — another loop's review on the same head SHA must not pass this run.
      → {"reviewed": bool, "reason": "...", "head": "<sha>"}; exit 1 if not reviewed.
      If the head has moved on since SHA, that counts as ok (the agent then deliberately posts nothing;
      the next run reviews the new head).
  merge-check <num> --repo R
      → {"action": "merge" | "resolve_conflicts" | "wait", "reason": "..."}
      (mergeStateStatus mapping is explicit: MERGE_STATES / REBASE_STATES / WAIT_STATES).
      If the PR adds an ADR with a number already taken on the base → "wait"
      (ADR 0032; repair: `scripts/check-adr-numbers.py fix`). Label
      'needs approval' → "wait": such PRs are merged only by the approval loop (ADR 0011).
      Label `needs human` (`--human-label`) → "wait": escalated (ADR 0059).
  sync-base <num> --repo R [--conflict-label L] [--merge-queue keep|skip]
      Keep the PR up to date with its base (no merge, no review): if the branch is behind, GitHub
      updates it via `update-branch` (the merge commit is signed by GitHub); on a conflict the PR
      gets the label L (default `fabrikant-conflict`), which an agent loop resolves; once it is
      up to date again, the label is removed.
      → {"action": "updated" | "up_to_date" | "conflict" | "pending", "reason": "...", "head": "<sha>"}
      `--merge-queue keep|skip` (off by default; issue #399), for a base branch with a GitHub merge queue:
      `keep` never updates a PR that is in the queue (an update gives it a new head, which drops it from
      the queue) → action "queued"; `skip` also leaves behind PRs alone, since the queue tests every PR merged
      with the latest base → action "queue_managed". Conflicts are labelled in both modes.
  new-comments <num> --repo R [--state state/replied-comments.json] [--ignore-bots [--keep-bot LOGIN]...]
      → [{"key", "kind", "id", "author", "created", "body", ...}] (chronological)
      Answered = the key is listed in a reply marker `re=` on the PR (stateless: survives
      throwaway worktrees and the sandbox) or, if given, in the old state file.
      `--keep-bot` is repeatable (e.g. QA reviewer app + Codex). Receipts of machine reviewers
      (BOT_RECEIPT_MARKERS: summary without findings of its own) never count — their findings are inline.
  reply-context <num> --repo R --out DIR [--head-prefix P] [--keep-bot LOGIN]... [--max-comments N] [--max-rounds N]
      Gate of the pr-reply loop (host, before the agent): new comments (at most N, humans before bots) to
      DIR/comments.json, PR state + fix rounds to DIR/context.json.
      → {"action": "reply" | "skip", "reason": "...", ...}; escalated PRs (`--human-label`) → skip.
  post-replies <num> --repo R --dir DIR [--commit SHA]
      Post the agent's reply drafts (DIR/replies.json) (host, after the push): only for
      keys from DIR/comments.json, thread/URL from the same file (never from the agent), `{commit}` =
      new commit of this run, marker `re=<keys>` appended, idempotent via the markers.
      `"resolve": true` resolves the thread (only with `--commit`); an already answered draft
      only retries a still open thread's resolution, without a second reply.
      A draft with `"escalate": "blocked" | "scope"` escalates (ADR 0059): escalation marker
      on the comment, then the host sets the label.
      `"refs": [{"issue": N, "relation": "covered_by"|"duplicate_of"|"blocked_by", "why": "…"}]`: references to
      existing issues — resolved and checked live (exists, not a PR, not the PR's own issue, matching
      state), rendered with their title; deferrals are only proposals (the thread stays open). Invalid
      references are dropped (warning `::fabrikant-warning::` on stderr, thread stays open). Free `#N`
      without backing are defused to code spans. `"follow_up": {"title", "body"}`: the host creates an
      issue with the label `fabrikant-followup` (at most 2 per PR, idempotent via marker) and links it.
      → {"posted": [...], "skipped": [...], "unanswered": [...], "followups": {...}?, "escalated": "<kind>"?};
      exit 1 on invalid drafts.
  escalation-check <num> --repo R [--stall-rounds N] [--max-rounds N] [--escalate] [--human-label L]
      Deterministic escalation (ADR 0059, no LLM): `stalled` = the last N verdicts of the
      reviewer are `changes_requested` without a non-merge commit in between;
      `exhausted` = `--max-rounds` fix commits used up and still `changes_requested` at the head.
      Counting starts at the last escalation comment: every resume grants a new budget.
      → {"action": "escalate" | "continue", "kind": "...", "reason": "..."}; `--escalate` then
      sets label + marker comment (see `escalate`).
  escalate <num> --repo R --kind K --why TEXT [--human-label L] [--builder]
      Escalation to a human (ADR 0059): comment with marker + label L (default
      `needs human`). Idempotent: if the item already has the label, nothing happens.
      `--builder` (builder draft, ADR 0059 §3): `--kind` only from BUILDER_ESCALATION_KINDS
      (`blocked`/`scope`) — only the host may set `stalled`/`exhausted`/`access`.
  issue-candidates <num> --repo R --out FILE [--closed-days N] [--excerpt N]
      Candidate list for agents (no GitHub access in the sandbox): open issues + issues closed in the
      last N days (no PRs) with title, state, labels, text excerpt → FILE. Untrusted data.
  linked-issues <num> --repo R
      Title + body (acceptance criteria) of the issues the PR closes (`Closes/Fixes #N`, resolved
      by GitHub), JSON, untrusted — `cmd` extra_context of the review-pr loop (ADR 0071 s.2: the
      review agent holds no token, the host loads the requirements). GitHub-only.
  quality-report <num> --repo R
      Latest `fabrikant-quality` comment on the PR (sonar-pr-report), JSON, untrusted —
      same purpose. GitHub-only.
  threads <num> --repo R
      → open (unresolved) review threads
  resolve-thread <num> --repo R --comment-id <id>
      Mark the review thread containing this inline comment as resolved.

Hosts other than GitHub (GitLab, ADR 0062): `escalation-check` and `escalate` — what the bundled templates
`review-pr` and `escalation` need — go through fabrikant's hosting provider instead of `gh`, on the merge
request `<num>`. The provider comes from `FABRIKANT_HOSTING`, `FABRIKANT_GITLAB_HOST` and
`FABRIKANT_GITLAB_BASE_URL` (a shell step sets them from the spec) or the host of a `--repo` URL; it needs the
`fabrikant` package (the Python of the fabrikant installation). The other commands are GitHub-only and say so.
On GitLab, verdicts are merge request notes with the review marker; the reviewer is the token's account.

Reviewer account: `FABRIKANT_REVIEWER_LOGIN` (required for GitHub App tokens — they may not
query `/user`), otherwise `gh api user`. Bot logins are normalized
(`app/<name>` from gh JSON ≡ `<name>[bot]` from REST ≡ `<name>`).

Non-fatal problems are reported on stderr as `::fabrikant-warning::<text>` (WARNING_MARKER), so
stdout stays parseable JSON. Network blips of `gh` are retried (GH_RETRY_DELAYS_S); if a network
error persists, the script exits with 75 (EX_TEMPFAIL → failure class `transient`, run retry).

Markers (HTML comments, invisible in the rendered text):
  <!-- fabrikant-review verdict=approved|changes_requested sha=<40 hex>[ run=<run_id>] -->
      Verdict in the review body. Valid only from the reviewer account (`gh api user`) and
      only for the current head SHA — new commits need a new review. `run=` stamps the run that
      posted it (optional in old markers, which stay parseable): `post-review` and `review-check`
      scope idempotency / the posted check by it when a run id is known, so two review loops on
      the same PR and SHA each need — and post — their own review.
      Needed because GitHub forbids approve/request-changes on one's own PRs.
  <!-- fabrikant-reply re=<key>[,<key>…] -->   (old form: <!-- fabrikant-reply -->)
      Reply of the pr-reply loop. Such comments are never "new" (no self-loop); the keys
      in `re=` count as answered.
  <!-- fabrikant-followup pr=<num> re=<key>,… -->
      In the body of a follow-up issue: origin (PR + comment keys), idempotency and limit per PR.
  <!-- fabrikant-escalate kind=<kind>[ re=<key>,…] -->
      Escalation to a human (ADR 0059); only the host writes it (agent text is
      stripped of all fabrikant markers). The escalation loop shows the latest one.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

try:
    from ._pr_status_common import DEFAULT_STALL_ROUNDS, ESCALATION_KINDS, HUMAN_LABEL
    from ._pr_status_escalation import (
        EX_USAGE,
        GITHUB,
        PROVIDER_COMMANDS,
        escalate,
        escalation_check,
        hosting_kind,
    )
    from ._pr_status_gh import (
        RESOLVE_MUTATION,
        _gh_json,
        fetch_paged,
        fetch_threads,
        normalize_login,
        open_threads,
        reviewer_login,
        thread_for_comment,
    )
    from ._pr_status_replies import (
        DEFAULT_CLOSED_DAYS,
        DEFAULT_EXCERPT_CHARS,
        DEFAULT_MAX_FIX_ROUNDS,
        DEFAULT_MAX_REPLY_COMMENTS,
        collect_comments,
        linked_issues,
        load_replied,
        new_comments,
        post_replies,
        quality_report,
        write_issue_candidates,
        write_reply_context,
    )
    from ._pr_status_review import (
        ACTION_WAIT,
        CONFLICT_LABEL,
        MERGE_QUEUE_MODES,
        adr_collision,
        merge_decision,
        post_review,
        review_check,
        sync_base,
    )
except ImportError:
    _dir = str(Path(__file__).resolve().parent)
    if _dir not in sys.path:
        sys.path.insert(0, _dir)
    from _pr_status_common import DEFAULT_STALL_ROUNDS, ESCALATION_KINDS, HUMAN_LABEL  # pyright: ignore[reportMissingImports]
    from _pr_status_escalation import (  # pyright: ignore[reportMissingImports]
        EX_USAGE,
        GITHUB,
        PROVIDER_COMMANDS,
        escalate,
        escalation_check,
        hosting_kind,
    )
    from _pr_status_gh import (  # pyright: ignore[reportMissingImports]
        RESOLVE_MUTATION,
        _gh_json,
        fetch_paged,
        fetch_threads,
        normalize_login,
        open_threads,
        reviewer_login,
        thread_for_comment,
    )
    from _pr_status_replies import (  # pyright: ignore[reportMissingImports]
        DEFAULT_CLOSED_DAYS,
        DEFAULT_EXCERPT_CHARS,
        DEFAULT_MAX_FIX_ROUNDS,
        DEFAULT_MAX_REPLY_COMMENTS,
        collect_comments,
        linked_issues,
        load_replied,
        new_comments,
        post_replies,
        quality_report,
        write_issue_candidates,
        write_reply_context,
    )
    from _pr_status_review import (  # pyright: ignore[reportMissingImports]
        ACTION_WAIT,
        CONFLICT_LABEL,
        MERGE_QUEUE_MODES,
        adr_collision,
        merge_decision,
        post_review,
        review_check,
        sync_base,
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    cmds = {
        name: sub.add_parser(name)
        for name in (
            "post-review",
            "review-check",
            "merge-check",
            "sync-base",
            "new-comments",
            "threads",
            "resolve-thread",
            "reply-context",
            "post-replies",
            "escalation-check",
            "escalate",
            "issue-candidates",
            "linked-issues",
            "quality-report",
        )
    }
    for sp in cmds.values():
        sp.add_argument("num", type=int)
        sp.add_argument("--repo", required=True)
    cmds["post-review"].add_argument("--payload", type=Path, required=True)
    cmds["post-review"].add_argument("--comment-only", action="store_true")
    cmds["post-review"].add_argument("--sha", default="", help="reviewed commit; marker from `verdict` + SHA")
    for rc in ("post-review", "review-check"):
        cmds[rc].add_argument(
            "--run", default="", help="run id stamped into / matched on the marker (default: $FABRIKANT_RUN_ID)"
        )
    cmds["review-check"].add_argument("--sha", default="", help="reviewed head (default: current head)")
    cmds["new-comments"].add_argument("--state", type=Path, help="old state file (optional, additional)")
    cmds["new-comments"].add_argument("--ignore-bots", action="store_true", help="leave out bot comments")
    cmds["new-comments"].add_argument(
        "--keep-bot",
        action="append",
        default=[],
        help="bot login that counts despite --ignore-bots (repeatable, e.g. QA reviewer app + Codex)",
    )
    cmds["resolve-thread"].add_argument("--comment-id", type=int, required=True)
    cmds["sync-base"].add_argument("--conflict-label", default=CONFLICT_LABEL)
    cmds["sync-base"].add_argument(
        "--merge-queue",
        choices=MERGE_QUEUE_MODES,
        default="",
        help="base with a merge queue: keep = never update a queued PR; skip = also leave behind PRs to the queue",
    )
    cmds["reply-context"].add_argument("--out", type=Path, required=True)
    cmds["reply-context"].add_argument("--head-prefix", default="")
    cmds["reply-context"].add_argument("--keep-bot", action="append", default=[])
    cmds["reply-context"].add_argument("--max-comments", type=int, default=DEFAULT_MAX_REPLY_COMMENTS)
    cmds["reply-context"].add_argument("--max-rounds", type=int, default=DEFAULT_MAX_FIX_ROUNDS)
    cmds["post-replies"].add_argument("--dir", type=Path, required=True)
    cmds["post-replies"].add_argument("--commit", default="", help="new commit of this run (empty = none)")
    for name in ("merge-check", "reply-context", "post-replies", "escalation-check", "escalate"):
        cmds[name].add_argument("--human-label", default=HUMAN_LABEL, help="Escalation label (ADR 0059)")
    cmds["escalation-check"].add_argument("--stall-rounds", type=int, default=DEFAULT_STALL_ROUNDS)
    cmds["escalation-check"].add_argument("--max-rounds", type=int, default=0, help="0 = no exhausted check")
    cmds["escalation-check"].add_argument("--escalate", action="store_true", help="on a hit, label + comment")
    cmds["escalate"].add_argument("--kind", required=True, choices=ESCALATION_KINDS)
    cmds["escalate"].add_argument("--why", required=True)
    cmds["escalate"].add_argument(
        "--builder",
        action="store_true",
        help="Builder draft (ADR 0059 §3): --kind only from BUILDER_ESCALATION_KINDS",
    )
    cmds["issue-candidates"].add_argument("--out", type=Path, required=True)
    cmds["issue-candidates"].add_argument("--closed-days", type=int, default=DEFAULT_CLOSED_DAYS)
    cmds["issue-candidates"].add_argument("--excerpt", type=int, default=DEFAULT_EXCERPT_CHARS)
    args = p.parse_args(argv)
    repo, num = args.repo, args.num
    if args.cmd not in PROVIDER_COMMANDS and (kind := hosting_kind(repo)) != GITHUB:
        print(
            f"pr-status: {args.cmd} works on GitHub only (repo {repo} is on {kind}); "
            f"on {kind}: {', '.join(PROVIDER_COMMANDS)}",
            file=sys.stderr,
        )
        return EX_USAGE

    result: object
    if args.cmd == "post-review":
        payload = json.loads(args.payload.read_text())
        result = post_review(repo, num, payload, comment_only=args.comment_only, sha=args.sha, run_id=args.run)
    elif args.cmd == "review-check":
        pr = _gh_json("pr", "view", str(num), "--repo", repo, "--json", "headRefOid,reviews")
        result = review_check(pr, reviewer_login(), args.sha, args.run)
        json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
        print()
        return 0 if result["reviewed"] else 1
    elif args.cmd == "merge-check":
        fields = "mergeStateStatus,headRefOid,reviews,baseRefName,labels"
        pr = _gh_json("pr", "view", str(num), "--repo", repo, "--json", fields)
        collision = adr_collision(repo, num, pr)
        result = (
            {"action": ACTION_WAIT, "code": collision.code, "reason": collision.reason}
            if collision
            else merge_decision(pr, reviewer_login(), len(open_threads(fetch_threads(repo, num))), args.human_label)
        )
    elif args.cmd == "sync-base":
        result = sync_base(repo, num, args.conflict_label, args.merge_queue)
    elif args.cmd == "new-comments":
        items = collect_comments(
            num,
            fetch_paged(f"repos/{repo}/issues/{num}/comments"),
            fetch_paged(f"repos/{repo}/pulls/{num}/reviews"),
            fetch_paged(f"repos/{repo}/pulls/{num}/comments"),
        )
        # Explicit instead of `reviewer_login()`: as a builder app, `gh api user` must not be queried.
        keep_bots = {normalize_login(b) for b in args.keep_bot} if args.ignore_bots else None
        result = new_comments(items, load_replied(args.state) if args.state else None, keep_bots)
    elif args.cmd == "reply-context":
        result = write_reply_context(
            repo,
            num,
            args.out,
            keep_bots={normalize_login(b) for b in args.keep_bot},
            head_prefix=args.head_prefix,
            max_comments=args.max_comments,
            max_rounds=args.max_rounds,
            human_label=args.human_label,
        )
    elif args.cmd == "post-replies":
        try:
            result = post_replies(repo, num, args.dir, commit=args.commit, human_label=args.human_label)
        except ValueError as e:
            print(f"post-replies: {e}", file=sys.stderr)
            return 1
    elif args.cmd == "escalation-check":
        result = escalation_check(
            repo,
            num,
            stall_rounds=args.stall_rounds,
            max_rounds=args.max_rounds,
            apply=args.escalate,
            human_label=args.human_label,
        )
    elif args.cmd == "escalate":
        result = escalate(repo, num, args.kind, args.why, args.human_label, builder=args.builder)
    elif args.cmd == "issue-candidates":
        result = write_issue_candidates(repo, args.out, closed_days=args.closed_days, excerpt=args.excerpt)
    elif args.cmd == "linked-issues":
        result = linked_issues(repo, num)
    elif args.cmd == "quality-report":
        result = quality_report(repo, num)
    elif args.cmd == "threads":
        result = open_threads(fetch_threads(repo, num))
    else:
        thread = thread_for_comment(fetch_threads(repo, num), args.comment_id)
        if thread is None:
            print(f"no review thread with comment {args.comment_id}", file=sys.stderr)
            return 1
        _gh_json("api", "graphql", "-f", f"query={RESOLVE_MUTATION}", "-f", f"id={thread['id']}")
        result = {"resolved": True, "thread": thread["id"]}
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
    print()
    return 0
