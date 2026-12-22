#!/usr/bin/env python3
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

import sys
import types
from pathlib import Path

try:
    from . import _pr_status_cli as _cli
    from . import _pr_status_common as _common
    from . import _pr_status_escalation as _escalation
    from . import _pr_status_gh as _gh
    from . import _pr_status_replies as _replies
    from . import _pr_status_review as _review
except ImportError:
    _dir = str(Path(__file__).resolve().parent)
    if _dir not in sys.path:
        sys.path.insert(0, _dir)
    import _pr_status_cli as _cli  # pyright: ignore[reportMissingImports]
    import _pr_status_common as _common  # pyright: ignore[reportMissingImports]
    import _pr_status_escalation as _escalation  # pyright: ignore[reportMissingImports]
    import _pr_status_gh as _gh  # pyright: ignore[reportMissingImports]
    import _pr_status_replies as _replies  # pyright: ignore[reportMissingImports]
    import _pr_status_review as _review  # pyright: ignore[reportMissingImports]

# Re-export every name of the focused modules so the loaded script keeps its public surface.
_SIBLING_MODULES = (_cli, _common, _escalation, _gh, _replies, _review)
for _module in _SIBLING_MODULES:
    for _name, _value in vars(_module).items():
        if not _name.startswith("__"):
            globals().setdefault(_name, _value)
del _module, _name, _value

# Explicit aliases used by the entrypoint (also helpful for type checkers).
GhError = _gh.GhError
EX_TEMPFAIL = _gh.EX_TEMPFAIL
main = _cli.main


class _ReExportModule(types.ModuleType):
    """Module whose attribute writes also reach the sibling module that owns the name (monkeypatches)."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if name.startswith("__"):
            return
        for sibling in _SIBLING_MODULES:
            if name in vars(sibling):
                setattr(sibling, name, value)


def _entry() -> int:
    """CLI entry: a gh error that is still transient after all retries ends with EX_TEMPFAIL,
    so that fabrikant classifies it as `transient` (run retry) instead of `unknown`."""
    try:
        return main()
    except GhError as e:
        if not e.transient:
            raise
        print(f"pr-status: {e}", file=sys.stderr)
        return EX_TEMPFAIL


def _install_reexport_proxy() -> None:
    module = sys.modules.get(__name__)
    if module is not None and vars(module) is globals():
        module.__class__ = _ReExportModule


_install_reexport_proxy()

if __name__ == "__main__":
    sys.exit(_entry())
