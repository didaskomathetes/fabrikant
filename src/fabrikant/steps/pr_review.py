"""Step: pr_review — LLM review of the PR diff + GitHub review via reviewer token.

Dual-identity pipeline (ADR 0010): the reviewer is the **personal user**
(PAT, `GITHUB_REVIEWER_TOKEN`) — GitHub forbids self-approval, so
the review identity must differ from the PR author (GitHub app).

Flow per round:
  1. Fetch the PR diff
  2. Cross-model LLM review (verdict contract from ADR 0003)
  3. Post the verdict as a host review (APPROVE / REQUEST_CHANGES; COMMENT on own PRs and with
     ``comment_only: true``, so the loop never approves or blocks a PR)
  4. changes_requested → developer agent fixes in the worktree, pushes, re-review
     (bounded: `max_rounds` fix rounds, then step fail)

ADR 0071 s.2 (the engine posts, the agent holds no token): the review carries the reviewed
commit as ``commit_id`` (head binding — a push during the review is not posted), a verdict
marker (ADR 0024, stamped with the run id — at most one review per run and SHA), and inline comments from the findings
(``path``/``line``/``suggestion``; lines outside the diff move to the summary). Own PRs get a
``COMMENT`` review. With ``max_rounds: 0`` (review-only) a posted ``changes_requested`` is a
successful run with that verdict; a review that could not be posted is a failure.

Whatever the review session of step 2 changes in the worktree is discarded
(:mod:`fabrikant.review_worktree`), so a fix round commits only what the developer agent did.

Convergence (ADR 0039): the reviewer reports at most `max_findings` findings
(most severe first). From round 2 on it gets the previous round's findings and checks
first whether they are fixed; new findings then only count if they
are high or a regression of the fixes. Findings may carry a `suggestion`
that the developer receives as a hint.

JSON verdict contract (safeguard for local models, cf. #80): local
reviewer models (e.g. Qwen via opencode/llama.cpp) occasionally deliver no
valid JSON verdict (unescaped characters in the JSON). `_parse_verdict` is tolerant
(first `{` to last `}`); additionally an unparseable verdict is retried a bounded
number of times (`VERDICT_RETRIES`) before the round counts as failed. A finding
without usable text — no `text` under any of the common keys (`description`,
`title`, …) or an empty prose entry — invalidates the verdict the same way: it is
retried, so the posted review and the fix round never carry an empty `- [severity]`
line. The same
applies to a session that exited non-zero but delivered prose without an error event
(`prose_failure` — a local model that ends with review text); its failure class is
`outcome`, not `unknown`. A backend error is not retried (own retry logic, ADR 0012).

The fix rounds are written by the **builder** (ADR 0010), not the reviewer:
backend/model/variant/connection of the last agent step (`last_agent_backend`/`last_agent_model`/
`last_agent_variant`/`last_agent_connection`), overridable via
`fix_backend`/`fix_model`/`fix_variant`. The builder's connection name (never its secret) is
recorded by the engine; a `fix_backend` selecting another backend resolves that backend's own
connection instead and, without `fix_model`/`fix_variant`, uses the model of that connection (else
the server's configuration) and drops the builder's variant.

If issue context is present (`issue_number`/`issue_title`/`issue_body`), the
reviewer checks the diff against the acceptance criteria — without it it only judges the
inner consistency of the diff (PR #201: README described a workflow that was never
committed and was approved). The issue is marked as untrusted data
(§1.4).

AC verification (ADR 0013 stage 2): the verdict carries per criterion
`acceptance: [{criterion, status: met|unmet|unverifiable, evidence}]` (in the
run record under `step.review`). At least one `unmet` forces
`changes_requested` (deterministically, even against an `approved` verdict) →
bounded fix rounds. `unverifiable` does not block, but is traceable in the review text
and in the run record. Invalid `acceptance` JSON is
rejected (no verdict → step fail), not silently ignored.

After a fix push the next round waits until GitHub reports the PR head on the
pushed commit. GitHub updates the PR asynchronously — without waiting
the round would review the old diff and report already fixed findings again.

Step def:
    type: pr_review
    repo: owner/name
    pr: {pr_number}        # optional; default: ctx variable pr_number (pr step)
    model: <required, review model — cold critic, ≠ builder model>
    max_rounds: 2          # fix rounds after changes_requested (default 2; 0 = review-only, ADR 0071 s.2)
    max_findings: 5        # upper bound of findings per round (default 5)
    comment_only: false    # optional; post COMMENT reviews instead of APPROVE / REQUEST_CHANGES
    prompt_file: …         # optional; replaces the built-in review template (ADR 0071 s.2)
    allowed_mentions: [login, …] # optional; logins whose `@mentions` in agent text still notify
                           # (default: none — the PR author is always allowed; other names get a
                           # zero-width space, images are not rendered)
    fix_backend: …         # optional; default: backend of the builder agent step
    fix_model: …           # optional; default: model of the builder agent step; on another fix_backend,
                           # the default connection's model else the server configuration
    fix_variant: …         # optional; default: `variant` of the builder agent step (opencode);
                           # not inherited on another fix_backend
    fix_timeout: 1800      # optional; timeout of the fix-round agent session in s (default 1800)
    fix_checks: [cmd, …]   # optional; shell checks (e.g. lint/test) after the fix, BEFORE commit/push
    fix_check_timeout: 900 # optional; timeout per fix check in s (default 900)
    fix_checks_sandboxed: false # optional; run fix_checks like a `sandboxed: true` shell step (ADR 0054)
    escalate_on_fix_failure: false # optional; on a red fix check, post an `exhausted` escalation marker + label

`fix_checks` run in the step workdir after the fix agent has made changes. If
one fails, nothing is committed or pushed and the step fails (`outcome`) with the
output tail of the check — so after `ship` no unchecked builder code reaches the PR any more.
With `fix_checks_sandboxed: true` and `FABRIKANT_SANDBOX` on they run in the agent container, without any
GitHub identity; with the sandbox off they run on the host.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field

from .. import cancellation, pushtarget
from ..apicommit import push_branch
from ..context import _cap, _substitute
from ..failures import ConfigError, failed, from_result
from ..hosting import Provider, PullRequest, get_provider
from ..hosting.select import current_spec
from ..i18n import t
from ..inert import MENTION_AT, ZWSP, defuse_at_entities
from ..pushpolicy import PushNeedsDecision, PushRefused
from ..review_worktree import discarding_changes
from ..runmodel import FailureKind
from ..spec_sources import resolve_relative
from ..steprecords import EXTRA_RECORDS_KEY
from .agent import _step_agent_backend
from .escalation import GRANT_ROUNDS_CTX, escalation_label
from .extra_context import prompt_values, render_extra_context, with_human_decision, with_run_note
from .git import STAGE_ALL, _git, request_push_decision
from .pr_merge import APPROVED_HEAD_CTX, APPROVED_HEAD_NUMBER_CTX, VERIFIED_HEAD_CTX
from .pr_review_fix import (
    _BASE_CTX,
    _CHECK_TAIL_LINES,
    _EXTRAS_CTX,
    _FIX_TEMPLATE,
    DEFAULT_FIX_CHECK_TIMEOUT_S,
    DEFAULT_FIX_TIMEOUT_S,
    ESCALATE_ON_FIX_FAILURE_KEY,
    FIX_CHECKS_SANDBOXED_KEY,
    NO_FINDINGS_FOR_PROMPT,
    PENDING_FIX_CTX,
    _add_running_extra,
    _after_fix_round,
    _changed_files,
    _commit_and_push_fix,
    _decode_pending_fix,
    _drop_extra,
    _encode_pending_fix,
    _escalate_fix_failure,
    _extras,
    _fix_record_output,
    _fix_round,
    _fix_round_no_changes,
    _fix_step,
    _FixSession,
    _next_extra_name,
    _PendingFix,
    _publish_extras,
    _record_fix,
    _replace_extra,
    _resume_pending_fix,
    _run_fix_checks,
    _run_fix_checks_and_escalate,
    _settle_fix_round,
    _snapshot_files,
    _take_pending_fix,
)
from .pr_review_loop import (
    _EXPLICIT_TOOL_KEYS,
    _HEAD_SYNC_INTERVAL_S,
    _HEAD_SYNC_TIMEOUT_S,
    _PREVIOUS_TEMPLATE,
    _SCOPE_TEMPLATE,
    COMMENT_ONLY_KEY,
    DEFAULT_MAX_FINDINGS,
    READ_ONLY_REVIEWER,
    REVIEWER_DENIED_TOOLS,
    REVIEWER_PERMISSIONS,
    REVIEWER_SANDBOX_CODEX,
    REVIEWER_TOOLS_CLAUDE_CODE,
    REVIEWER_TOOLS_COPILOT,
    VERDICT_RETRIES,
    ReadOnlyDefault,
    _apply_acceptance_gate,
    _approved_result,
    _exhausted_result,
    _LoopState,
    _merge_usage,
    _post_round,
    _Posted,
    _record_own_head,
    _record_review,
    _resolve_pr_number,
    _review_base_template,
    _review_diff,
    _review_loop,
    _review_only_result,
    _review_record_summary,
    _review_round,
    _Reviewed,
    _reviewer_step,
    _settle_round,
    _wait_for_head,
)
from .pr_review_posting import (
    _ANY_FABRIKANT_MARKER_RE,
    _HTML_IMAGE_RE,
    _HUNK_HEADER_RE,
    _MENTION_RE,
    _REQUIREMENTS_TEMPLATE,
    _SEVERITY_RANK,
    _SHORTENED_NOTE,
    COMMENT_EVENT,
    MAX_INLINE,
    MAX_INLINE_BODY_CHARS,
    MAX_REVIEW_BODY_CHARS,
    REVIEW_EVENTS,
    REVIEW_MARKER_RE,
    _allowed_mentions,
    _already_reviewed,
    _cap_review_body,
    _code_fence,
    _defuse_images,
    _diff_hunks,
    _finding_in_hunk,
    _format_acceptance,
    _format_findings,
    _http_status,
    _login_key,
    _neutralise_mentions,
    _post_verdict,
    _rank_findings,
    _requirements,
    _review_body,
    _review_marker,
    _reviewer_login,
    _sanitize_agent_text,
    _split_findings_inline,
    _strip_markers,
    _verdict_label,
)
from .review import (
    _REVIEW_TEMPLATE,
    DEFAULT_REVIEW_BACKEND,
    _check_cold_critic,
    _finding_label,
    _parse_verdict,
    _resolve_backend,
    _review_field,
    _summarize_findings,
)
from .shell import SANDBOXED_KEY, _step_shell

__all__ = [
    "APPROVED_HEAD_CTX",
    "APPROVED_HEAD_NUMBER_CTX",
    "COMMENT_EVENT",
    "COMMENT_ONLY_KEY",
    "ConfigError",
    "DEFAULT_FIX_CHECK_TIMEOUT_S",
    "DEFAULT_FIX_TIMEOUT_S",
    "DEFAULT_MAX_FINDINGS",
    "DEFAULT_REVIEW_BACKEND",
    "ESCALATE_ON_FIX_FAILURE_KEY",
    "FIX_CHECKS_SANDBOXED_KEY",
    "FailureKind",
    "GRANT_ROUNDS_CTX",
    "MAX_INLINE",
    "MAX_INLINE_BODY_CHARS",
    "MAX_REVIEW_BODY_CHARS",
    "MENTION_AT",
    "NO_FINDINGS_FOR_PROMPT",
    "PENDING_FIX_CTX",
    "Provider",
    "PullRequest",
    "PushNeedsDecision",
    "PushRefused",
    "READ_ONLY_REVIEWER",
    "REVIEWER_DENIED_TOOLS",
    "REVIEWER_PERMISSIONS",
    "REVIEWER_SANDBOX_CODEX",
    "REVIEWER_TOOLS_CLAUDE_CODE",
    "REVIEWER_TOOLS_COPILOT",
    "REVIEW_EVENTS",
    "REVIEW_MARKER_RE",
    "ReadOnlyDefault",
    "SANDBOXED_KEY",
    "STAGE_ALL",
    "VERDICT_RETRIES",
    "VERIFIED_HEAD_CTX",
    "ZWSP",
    "_ANY_FABRIKANT_MARKER_RE",
    "_BASE_CTX",
    "_CHECK_TAIL_LINES",
    "_EXPLICIT_TOOL_KEYS",
    "_EXTRAS_CTX",
    "_add_running_extra",
    "_changed_files",
    "_drop_extra",
    "_extras",
    "_fix_record_output",
    "_merge_usage",
    "_next_extra_name",
    "_publish_extras",
    "_record_fix",
    "_record_review",
    "_replace_extra",
    "_review_record_summary",
    "_settle_fix_round",
    "_snapshot_files",
    "_FIX_TEMPLATE",
    "_HEAD_SYNC_INTERVAL_S",
    "_HEAD_SYNC_TIMEOUT_S",
    "_HTML_IMAGE_RE",
    "_HUNK_HEADER_RE",
    "_LoopState",
    "_MENTION_RE",
    "_FixSession",
    "_PendingFix",
    "_Posted",
    "_PREVIOUS_TEMPLATE",
    "_REQUIREMENTS_TEMPLATE",
    "_REVIEW_TEMPLATE",
    "_Reviewed",
    "_SCOPE_TEMPLATE",
    "_SEVERITY_RANK",
    "_SHORTENED_NOTE",
    "_after_fix_round",
    "_allowed_mentions",
    "_already_reviewed",
    "_apply_acceptance_gate",
    "_approved_result",
    "_cap",
    "_cap_review_body",
    "_check_cold_critic",
    "_code_fence",
    "_commit_and_push_fix",
    "_decode_pending_fix",
    "_defuse_images",
    "_diff_hunks",
    "_encode_pending_fix",
    "_escalate_fix_failure",
    "_exhausted_result",
    "_finding_in_hunk",
    "_finding_label",
    "_fix_round",
    "_fix_round_no_changes",
    "_fix_step",
    "_format_acceptance",
    "_format_findings",
    "_git",
    "_http_status",
    "_login_key",
    "_neutralise_mentions",
    "_parse_verdict",
    "_post_round",
    "_post_verdict",
    "_rank_findings",
    "_record_own_head",
    "_requirements",
    "_resolve_backend",
    "_resolve_pr_number",
    "_resume_pending_fix",
    "_review_base_template",
    "_review_body",
    "_review_diff",
    "_review_field",
    "_review_loop",
    "_review_marker",
    "_review_only_result",
    "_review_round",
    "_reviewer_login",
    "_reviewer_step",
    "_run_fix_checks",
    "_run_fix_checks_and_escalate",
    "_sanitize_agent_text",
    "_settle_round",
    "_split_findings_inline",
    "_step_agent_backend",
    "_step_pr_review",
    "_step_shell",
    "_strip_markers",
    "_substitute",
    "_summarize_findings",
    "_take_pending_fix",
    "_verdict_label",
    "_wait_for_head",
    "cancellation",
    "current_spec",
    "dataclass",
    "defuse_at_entities",
    "discarding_changes",
    "escalation_label",
    "failed",
    "field",
    "from_result",
    "get_provider",
    "json",
    "os",
    "push_branch",
    "prompt_values",
    "pushtarget",
    "re",
    "render_extra_context",
    "request_push_decision",
    "resolve_relative",
    "t",
    "time",
    "with_human_decision",
    "with_run_note",
]


def _step_pr_review(ctx: dict, step: dict, emit) -> dict:
    repo = str(step.get("repo") or "").strip()
    if not repo:
        raise ConfigError(t("steps.pr_review.pr_review_repo_owner_name"))
    _reviewer_step(step, _resolve_backend(step))  # fail closed before any host call: no read-only reviewer
    # Dual identity (ADR 0010): dev provider for diff/head polling, reviewer provider
    # for posting the review (self-approval is forbidden). GitLab: `dev` reads, `reviewer` posts.
    dev_provider = get_provider(repo, role="dev")
    reviewer_provider = get_provider(repo, role="reviewer")
    pr_number = _resolve_pr_number(ctx, step, repo, dev_provider)
    # ADR 0059: an escalation approval grants a fresh round budget
    # (ctx variable GRANT_ROUNDS_CTX) — a resumed run is not exhausted immediately.
    base_rounds = max(0, int(step.get("max_rounds", 2)))
    max_rounds = base_rounds + int(ctx.get(GRANT_ROUNDS_CTX, 0) or 0)
    # ADR 0071 s.2: max_rounds 0 = review-only (a posted changes_requested is a successful run).
    # A grant adds fix rounds, but must not turn a review-only loop into one without a builder step.
    review_only = base_rounds == 0
    ctx[_EXTRAS_CTX] = []
    ctx[_BASE_CTX] = {}
    try:
        pending = _take_pending_fix(ctx, max_rounds, review_only)
        state = _LoopState()
        early: dict | None = None
        if pending is not None:
            resumed, early = _resume_pending_fix(pending, ctx, step, emit, dev_provider, repo, pr_number)
            if resumed is not None:
                state = resumed
        if early is not None:
            res = early
        else:
            res = _review_loop(
                ctx, step, emit, dev_provider, reviewer_provider, repo, pr_number, max_rounds, review_only, state
            )
        extras = ctx.get(_EXTRAS_CTX) or []
        base = ctx.get(_BASE_CTX)
    finally:
        ctx.pop(_EXTRAS_CTX, None)
        ctx.pop(_BASE_CTX, None)
    if base:
        first_summary = str(base.get("summary") or "")
        final_summary = str(res.get("summary") or "")
        if final_summary and first_summary and final_summary != first_summary:
            base = {**base, "summary": f"{final_summary} · {first_summary}"}
        res["_base_record"] = base
    if extras:
        res[EXTRA_RECORDS_KEY] = [extra.to_dict() for extra in extras]
    return res
