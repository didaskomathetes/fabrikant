"""Fix rounds and pending-fix gate state for the ``pr_review`` step (internal).

Owns fix-step construction, fix checks and sandboxing, the fix agent invocation and
push, pending-fix encoding/decoding and the gate pause/resume path. Patchable
collaborators resolve through the :mod:`fabrikant.steps.pr_review` facade.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

from .. import connections
from ..context import TRUNCATED_MARKER
from ..runmodel import StepStatus
from ..steprecords import LIVE_EXTRAS_CTX, ExtraRecord, RecordKind, extra_record_name, parse_record_kind

if TYPE_CHECKING:
    from ..hosting import Provider
    from .pr_review_loop import _LoopState


def _pr() -> ModuleType:
    """The :mod:`fabrikant.steps.pr_review` facade, resolved lazily (tests patch ``pr_review.*``)."""
    from . import pr_review

    return pr_review


_FIX_TEMPLATE = (
    "You are the developer of this branch. An independent reviewer requested changes.\n"
    "Fix the findings below in the current working directory. Keep the fix minimal and\n"
    "consistent with the codebase. Do NOT commit — the pipeline commits and pushes.\n\n"
    "Findings:\n{findings}\n\n"
    "PR diff (context):\n---\n{diff}\n---\n"
)
# Fixed English fallback inside the fix prompt (model prompts never depend on FABRIKANT_LANG).
NO_FINDINGS_FOR_PROMPT = "- (no findings)"
PENDING_FIX_CTX = "pr_review_pending_fix"
DEFAULT_FIX_TIMEOUT_S = 1800  # Agent session of a fix round (instead of agent default; local models are slow)
DEFAULT_FIX_CHECK_TIMEOUT_S = 900  # per fix_checks command (lint/test)
FIX_CHECKS_SANDBOXED_KEY = "fix_checks_sandboxed"  # step key (bool): run fix_checks in the agent container
ESCALATE_ON_FIX_FAILURE_KEY = (
    "escalate_on_fix_failure"  # step key (bool): write an exhausted escalation on red fix_checks
)
_CHECK_TAIL_LINES = 15  # Output tail of a failed check in the error message
_EXTRAS_CTX = "_pr_review_extras"  # ctx key (list[ExtraRecord]): records of this invocation
_BASE_CTX = "_pr_review_base"  # ctx key (dict): fields of the step's own (first) round record


def _extras(ctx: dict) -> list[ExtraRecord]:
    """The extra visible records collected during this pr_review step invocation."""
    return ctx.setdefault(_EXTRAS_CTX, [])


def _next_extra_name(ctx: dict, step_name: str, kind: RecordKind) -> str:
    """Next numbered English record name for ``kind`` (counts stored and current records of that kind)."""
    existing = ctx.get("_step_existing_extras") or []
    stored_kinds = [
        parse_record_kind(e.get("kind")) if isinstance(e, dict) else getattr(e, "kind", None) for e in existing
    ]
    kinds = stored_kinds + [e.kind for e in _extras(ctx)]
    n = 1 + sum(record_kind == kind for record_kind in kinds)
    return extra_record_name(step_name, kind, n)


def _publish_extras(ctx: dict) -> None:
    """Publish the current extra records live to the engine when the step runs inside one."""
    live = ctx.get(LIVE_EXTRAS_CTX)
    if live is not None:
        live.publish(_extras(ctx))


def _add_running_extra(ctx: dict, name: str, step_type: str, kind: RecordKind) -> int:
    """Add and publish a running placeholder extra record; returns its index."""
    extras = _extras(ctx)
    extras.append(ExtraRecord(name=name, type=step_type, status=StepStatus.RUNNING.value, duration_s=0.0, kind=kind))
    idx = len(extras) - 1
    _publish_extras(ctx)
    return idx


def _replace_extra(ctx: dict, idx: int, extra: ExtraRecord) -> None:
    """Replace an extra record in place and publish it."""
    extras = _extras(ctx)
    if 0 <= idx < len(extras):
        extras[idx] = extra
    else:
        extras.append(extra)
    _publish_extras(ctx)


def _drop_extra(ctx: dict, idx: int) -> None:
    """Remove an aborted running placeholder extra and publish the remaining records."""
    extras = _extras(ctx)
    if 0 <= idx < len(extras):
        extras.pop(idx)
        _publish_extras(ctx)


def _snapshot_files(ctx: dict, base: str) -> dict[str, tuple[str, str | None]]:
    """Dirty-path status codes and content digests before/after a fix session."""
    root = Path(base)
    out: dict[str, tuple[str, str | None]] = {}
    # Use --porcelain=v1 (same output as --porcelain) so snapshot calls stay distinguishable from
    # the post-session status gate in simple test fakes that match the plain form exactly.
    try:
        status = str(_pr()._git(ctx, base, "status", "--porcelain=v1", "--untracked-files=all") or "")
    except Exception as e:  # noqa: BLE001 - not a git worktree / unavailable git: no changed-file detail
        if isinstance(e, _pr().cancellation.RunCanceled):
            raise
        status = ""
    for line in status.splitlines():
        if not line.strip():
            continue
        # `_git` strips the output's leading whitespace, so the first line's XY prefix may have lost
        # its leading space (`" M a.txt"` -> `"M a.txt"`); parse both stable formats.
        if len(line) > 3 and line[2] == " ":
            code, rel = line[:2], line[3:].strip()
        elif len(line) > 2 and line[1] == " ":
            code, rel = line[:1], line[2:].strip()
        else:
            code, _, rel = line.partition(" ")
            rel = rel.strip()
        if not rel:
            continue
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1]
        try:
            digest = hashlib.sha256((root / rel).read_bytes()).hexdigest()
        except OSError:
            digest = None
        out[rel] = (code, digest)
    return out


def _changed_files(before: dict[str, tuple[str, str | None]], after: dict[str, tuple[str, str | None]]) -> list[str]:
    """Paths a fix session created or changed (status code or content digest differs)."""
    return sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))


def _fix_record_output(output: str, changed: list[str], outcome: str) -> str:
    files = "\n".join(changed) if changed else _pr().t("steps.pr_review.fix_record_no_changes")
    changed_label = _pr().t("steps.pr_review.fix_record_changed_files")
    outcome_line = _pr().t("steps.pr_review.fix_record_outcome", outcome=outcome)
    return f"{output}\n\n{changed_label}\n{files}\n\n{outcome_line}".strip()


def _record_fix(extras: list[ExtraRecord], idx: int, res: dict, duration: float, output: str, summary: str) -> None:
    """Replace a fix-session record once its commit/push outcome is known."""
    extras[idx] = ExtraRecord.from_result(
        extras[idx].name,
        extras[idx].type,
        {**res, "output": output, "summary": summary},
        duration,
        kind=extras[idx].kind,
    )


def _fix_step(ctx: dict, step: dict) -> dict:
    """Step def of the fix round: builder backend/model/connection instead of reviewer (ADR 0010).

    ``step`` is the resolved reviewer step. Its connection fields stay only if the fix round runs on the reviewer's
    backend and they are not another account's: a secret never reaches a backend it was not resolved for.
    On another backend than the builder's (without one: the reviewer's), the builder's model and variant do not
    apply: ``fix_model``/``fix_variant`` win, otherwise the backend's default connection supplies the model."""
    builder_backend = str(ctx.get("last_agent_backend") or "").strip()
    builder_connection = str(ctx.get(connections.BUILDER_CONNECTION_VAR) or "").strip()
    reviewer_backend = str(step.get("backend") or _pr().DEFAULT_REVIEW_BACKEND).strip()
    backend = str(
        step.get("fix_backend") or builder_backend or os.environ.get("FABRIKANT_AGENT_BACKEND") or reviewer_backend
    ).strip()
    another_backend = backend != (builder_backend or reviewer_backend or backend)
    if another_backend:
        model = step.get("fix_model") or ""
        variant = step.get("fix_variant") or ""
    else:
        # Empty model → _step_agent_backend falls back to FABRIKANT_AGENT_MODEL.
        model = step.get("fix_model") or ctx.get("last_agent_model") or ""
        variant = step.get("fix_variant") or ctx.get("last_agent_variant") or ""
    out = {
        **step,
        "backend": backend,
        "model": str(model).strip(),
        "variant": str(variant).strip(),
        "timeout": int(step.get("fix_timeout") or _pr().DEFAULT_FIX_TIMEOUT_S),
    }
    if another_backend:
        # Another backend than the builder's (without one: the reviewer's): that backend's default connection.
        return connections.apply_to_step(connections.without_connection(out))
    if builder_connection:
        return connections.apply_to_step({**connections.without_connection(out), "connection": builder_connection})
    if builder_backend and (step.get("connection") or reviewer_backend != backend):
        # The builder ran without a connection; the reviewer's belongs to another account or backend.
        return connections.without_connection(out)
    return out


def _run_fix_checks(ctx: dict, step: dict, emit) -> dict | None:
    """Run ``fix_checks`` in the workdir. None = all green (or none); otherwise the error result.

    Uses the shell step (redaction, timeout group, exit-code classes); a red check is a
    real result (``outcome``), environment errors (126/127/75/78) keep their class. The checks execute
    code the fix agent wrote: ``fix_checks_sandboxed`` takes the shell step's sandbox path. The step def
    handed over never carries a ``github_identity``. Each executed command is recorded as a visible
    extra shell record (status, output and duration), after the fix-session record."""
    timeout = int(step.get("fix_check_timeout") or _pr().DEFAULT_FIX_CHECK_TIMEOUT_S)
    sandboxed = step.get(_pr().FIX_CHECKS_SANDBOXED_KEY) is True
    step_name = str(step.get("name") or step.get("type") or "pr_review")
    for cmd in step.get("fix_checks") or []:
        check_name = _next_extra_name(ctx, step_name, RecordKind.CHECK)
        check = {"cmd": str(cmd), "timeout": timeout, "failure_kind": "outcome", _pr().SANDBOXED_KEY: sandboxed}
        t0 = time.monotonic()
        idx = _add_running_extra(ctx, check_name, "shell", RecordKind.CHECK)
        try:
            res = _pr()._step_shell(ctx, check, emit)
        except BaseException:
            _drop_extra(ctx, idx)
            raise
        dur = time.monotonic() - t0
        ok = bool(res.get("ok", True))
        status = (
            _pr().t("steps.pr_review.fix_check_passed") if ok else _pr().t("steps.pr_review.fix_check_failed_status")
        )
        check_summary = _pr().t("steps.pr_review.fix_check_summary", cmd=cmd, status=status)
        if res.get("summary"):
            check_summary = _pr().t(
                "steps.pr_review.fix_check_summary_detail", summary=check_summary, detail=res["summary"]
            )
        _replace_extra(
            ctx,
            idx,
            ExtraRecord.from_result(
                check_name,
                "shell",
                {**res, "summary": check_summary},
                dur,
                kind=RecordKind.CHECK,
            ),
        )
        if not ok:
            tail = "\n".join(str(res.get("output") or "").strip().splitlines()[-_pr()._CHECK_TAIL_LINES :])
            message = _pr().t(
                "steps.pr_review.fix_check_failed",
                cmd=cmd,
                summary=res.get("summary", ""),
                tail=tail,
            )
            return _pr().failed(
                message.rstrip(),
                _pr().from_result(res),
                exit_code=res.get("exit_code"),
                output=res.get("output", ""),
            )
    return None


def _escalate_fix_failure(
    ctx: dict,
    step: dict,
    emit,
    provider: Provider | None,
    repo: str,
    pr_number: int,
    findings: list[dict],
    bad: dict,
) -> None:
    """Write the ``exhausted`` escalation marker comment and the project's label after a red fix check.

    The step is the host side (the fix agent holds no token). Best effort: an already labelled PR gets no
    duplicate marker, and a failed write is logged without replacing the original ``outcome`` failure.
    The agent-controlled summary and findings are sanitized (markers, mentions, images) before the
    engine's own ``exhausted`` marker is appended."""
    if not repo or not pr_number:
        return
    label = _pr().escalation_label(_pr().current_spec(), repo)
    try:
        host = provider if provider is not None else _pr().get_provider(repo)
        if label in host.get_pr(repo, pr_number).labels:
            return
        findings_text = _pr()._format_findings(findings) or _pr().t("steps.pr_review.no_findings")
        why = _pr().t(
            "steps.pr_review.fix_escalation_why",
            summary=str(bad.get("summary") or ""),
            findings=findings_text,
        )
        why = _pr()._sanitize_agent_text(why, _pr()._allowed_mentions(step))
        body = _pr().t("steps.pr_review.fix_escalation_comment", why=why)
        host.create_pr_comment(repo, pr_number, body)
        host.add_pr_labels(repo, pr_number, [label])
    except Exception as e:  # noqa: BLE001 — an escalation write must never replace the step failure
        if isinstance(e, _pr().cancellation.RunCanceled):
            raise
        emit(_pr().t("steps.pr_review.fix_escalation_failed", error=str(e)))


def _run_fix_checks_and_escalate(
    ctx: dict,
    step: dict,
    emit: Callable[[str], None],
    provider: Provider | None,
    repo: str,
    pr_number: int,
    findings: list[dict],
    outcome: Callable[[str, str], None],
) -> dict | None:
    """Run ``fix_checks``, record a red result, escalate an ``outcome`` failure when enabled, and return it."""
    bad = _pr()._run_fix_checks(ctx, step, emit)
    if not bad:
        return None
    outcome(_pr().t("steps.pr_review.fix_outcome_check_failed"), str(bad.get("summary") or ""))
    if step.get(_pr().ESCALATE_ON_FIX_FAILURE_KEY) is True and bad.get("failure_kind") == _pr().FailureKind.OUTCOME:
        _pr()._escalate_fix_failure(ctx, step, emit, provider, repo, pr_number, findings, bad)
    return bad


def _fix_round_no_changes(
    res: dict,
    findings: list[dict],
    *,
    dirty: bool,
    head_after: str,
    head_before: str,
) -> dict | None:
    """Pause result when the fix round changed nothing; None when the tree or HEAD moved."""
    if dirty or head_after != head_before:
        return None
    # A fix round that changed nothing after changes_requested is anomalous: the agent either
    # failed to act or is blocked on a decision only a human can make (e.g. an ADR change).
    # Never kill the run silently — pause on a run gate that carries the agent's message.
    from ..decisions import step_run  # loads the kind registry only when a request is made
    from ..secrets import redact_cached

    explanation = redact_cached(str(res.get("output") or "").strip())
    why = _pr()._cap(explanation or _pr().t("steps.pr_review.pr_review_fix_round_no_message"))
    findings_line = _pr()._cap(_pr()._summarize_findings(findings), 800)
    what = _pr()._cap(
        _pr().t("steps.pr_review.pr_review_fix_round_human_what", findings=findings_line),
        step_run.TEXT_MAX_CHARS - len(TRUNCATED_MARKER),
    )
    return {
        "ok": True,
        "needs_approval": True,
        "approval": {"reason": "gate", "why": why, "what": what},
        "summary": _pr().t("steps.pr_review.pr_review_fix_round_without"),
    }


def _commit_and_push_fix(
    ctx: dict,
    step: dict,
    base: str,
    dirty: bool,
    outcome: Callable[[str, str], None],
) -> dict:
    """Commit the fix round's remaining changes and push the branch through the push policy."""
    if dirty:
        # Stage repo-wide: workdir can be a monorepo subpath (`.` misses e.g. `.github/`).
        # A builder that committed its fix and left a clean tree needs no engine commit.
        _pr()._git(ctx, base, "add", _pr().STAGE_ALL)
        _pr()._git(
            ctx,
            base,
            "commit",
            "-m",
            _pr()._substitute(step.get("fix_commit", "fabrikant: review fixes ({run_id})"), ctx),
        )
    branch = _pr()._git(ctx, base, "rev-parse", "--abbrev-ref", "HEAD")
    try:
        pushed = _pr().push_branch(base, branch)  # the push policy: the run's branch, never a protected one
    except _pr().PushRefused as e:
        out = _pr().t("steps.pr_review.fix_outcome_push_refused", reason=e)
        outcome(out, _pr().t("steps.pr_review.fix_round_not_pushed", reason=e))
        return _pr().failed(
            _pr().t("steps.pr_review.pr_review_blocked_fix_push", branch=branch, reason=e),
            _pr().FailureKind.ENVIRONMENT,
        )
    except _pr().PushNeedsDecision as needs:  # protected paths (ADR proposal 0078): a request, not a wait
        outcome(
            _pr().t("steps.pr_review.fix_outcome_push_decision"),
            _pr().t("steps.pr_review.fix_round_push_decision"),
        )
        return _pr().request_push_decision(ctx, needs, wait=False)
    sha = _pr()._git(ctx, base, "rev-parse", "HEAD")  # after API push: the signed commit
    summary = _pr().t("steps.pr_review.fix_round_committed", pushed=pushed)
    outcome(_pr().t("steps.pr_review.fix_outcome_committed_pushed", pushed=pushed), summary)
    return {"ok": True, "sha": sha, "summary": summary}


def _fix_round(
    findings: list[dict],
    diff: str,
    ctx: dict,
    step: dict,
    emit,
    extra_name: str | None = None,
    *,
    provider: Provider | None = None,
    repo: str = "",
    pr_number: int = 0,
) -> dict:
    """Developer agent (builder) fixes the findings in the worktree + commit + push (→ ``sha``).

    Work counts when the tree is dirty or ``HEAD`` moved during the session: a builder-made commit is
    pushed without an extra engine commit, while uncommitted changes are committed by the engine.
    When ``extra_name`` is given, the session is recorded as a visible extra record (agent output,
    changed files captured before and after the session, usage, duration and commit/push outcome)."""
    flist = _pr()._format_findings(findings) or NO_FINDINGS_FOR_PROMPT
    template = _pr()._FIX_TEMPLATE
    prompt = (
        _pr()._substitute(template, {**_pr().prompt_values(ctx), "findings": flist, "diff": _pr()._cap(diff)})
        + _pr()._requirements(ctx)
        + _pr().render_extra_context(ctx, step, emit)
    )
    prompt = _pr().with_human_decision(_pr().with_run_note(prompt, ctx, template), ctx)
    try:
        fix_step = _pr()._fix_step(ctx, step)
    except connections.InvalidConnection as e:
        return _pr().failed(str(e), _pr().FailureKind.ENVIRONMENT)
    if extra_name is not None:
        fix_step = {**fix_step, "name": extra_name}
    base = ctx["workdir"]
    before = _snapshot_files(ctx, base)
    head_before = _pr()._git(ctx, base, "rev-parse", "HEAD")
    placeholder_idx = _add_running_extra(ctx, extra_name, "agent", RecordKind.FIX) if extra_name is not None else -1
    t0 = time.monotonic()
    try:
        res = _pr()._step_agent_backend(ctx, fix_step, emit, fix_step["backend"], prompt)
    except BaseException:
        if placeholder_idx >= 0:
            _drop_extra(ctx, placeholder_idx)
        raise
    agent_duration = time.monotonic() - t0
    changed: list[str] = []
    settled = False

    def outcome(out: str, summary: str) -> None:
        nonlocal settled
        if placeholder_idx < 0:
            return
        settled = True
        record_output = _fix_record_output(str(res.get("output") or ""), changed, out)
        _record_fix(_extras(ctx), placeholder_idx, res, agent_duration, record_output, summary)
        _publish_extras(ctx)

    # The record stays `running` until the outcome is known: the run log gets each end only once. If the rest
    # raises, the finished session is recorded with an outcome that says so.
    try:
        changed = _changed_files(before, _snapshot_files(ctx, base))
        session = _FixSession(base, head_before, res, findings)
        return _settle_fix_round(ctx, step, emit, session, outcome, provider, repo, pr_number)
    finally:
        if not settled:
            outcome(_pr().t("steps.pr_review.fix_outcome_aborted"), str(res.get("summary") or ""))


@dataclass(frozen=True)
class _FixSession:
    """A finished fix session: where it worked, on which head and findings, and its step result."""

    base: str
    head_before: str
    res: dict
    findings: list[dict]


def _settle_fix_round(
    ctx: dict,
    step: dict,
    emit: Callable[[str], None],
    session: _FixSession,
    outcome: Callable[[str, str], None],
    provider: Provider | None,
    repo: str,
    pr_number: int,
) -> dict:
    """After the fix session: check, commit and push its work; ``outcome`` records how it ended."""
    base, head_before, res, findings = session.base, session.head_before, session.res, session.findings
    if not res.get("ok"):
        outcome(_pr().t("steps.pr_review.fix_outcome_agent_failed"), str(res.get("summary") or ""))
        return res
    status = _pr()._git(ctx, base, "status", "--porcelain")
    head_after = _pr()._git(ctx, base, "rev-parse", "HEAD")
    dirty = bool(status.strip())
    no_changes = _fix_round_no_changes(res, findings, dirty=dirty, head_after=head_after, head_before=head_before)
    if no_changes:
        outcome(_pr().t("steps.pr_review.fix_outcome_no_changes"), str(no_changes["summary"]))
        return no_changes
    if bad := _run_fix_checks_and_escalate(ctx, step, emit, provider, repo, pr_number, findings, outcome):
        return bad
    return _commit_and_push_fix(ctx, step, base, dirty, outcome)


@dataclass(frozen=True)
class _PendingFix:
    """A paused changes_requested round: everything a resume needs to finish the fix."""

    findings: list[dict]
    head: str
    round_i: int
    review: dict
    usage: dict | None


def _encode_pending_fix(pending: _PendingFix) -> str:
    """JSON for the persisted pending fix round."""
    return json.dumps(
        {
            "findings": pending.findings,
            "head": pending.head,
            "round": pending.round_i,
            "review": pending.review,
            "usage": pending.usage,
        },
        ensure_ascii=False,
    )


def _decode_pending_fix(raw: object) -> _PendingFix | None:
    """Parse the persisted pending fix; malformed input (wrong types, bad JSON) → ``None``."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    findings = data.get("findings")
    head = data.get("head")
    round_i = data.get("round")
    review = data.get("review")
    usage = data.get("usage")
    if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
        return None
    if not isinstance(head, str) or not head.strip():
        return None
    if not isinstance(round_i, int) or isinstance(round_i, bool) or round_i < 0:
        return None
    if not isinstance(review, dict) or (usage is not None and not isinstance(usage, dict)):
        return None
    return _PendingFix(findings=findings, head=head, round_i=round_i, review=review, usage=usage)


def _take_pending_fix(ctx: dict, max_rounds: int, review_only: bool) -> _PendingFix | None:
    """Consume the persisted pending fix (always popped). Rejected when malformed, out of range,
    review-only or without fix rounds left."""
    pending = _pr()._decode_pending_fix(ctx.pop(_pr().PENDING_FIX_CTX, None))
    if pending is None or review_only or pending.round_i >= max_rounds:
        return None
    return pending


def _after_fix_round(fix: dict, ctx: dict, state: _LoopState, pending: _PendingFix) -> dict | None:
    """Handle the result of a fix round: persist pending state on a human gate, return a failure result,
    or update the loop state after a successful push (dropping stale approval bindings)."""
    if fix.get("needs_approval"):
        ctx[_pr().PENDING_FIX_CTX] = _pr()._encode_pending_fix(pending)
        return {**fix, "review": pending.review, "usage": pending.usage}
    ctx.pop(_pr().PENDING_FIX_CTX, None)
    if not fix.get("ok"):
        return _pr().failed(
            _pr().t(
                "steps.pr_review.fix_round_failed",
                round=pending.round_i + 1,
                summary=fix.get("summary", ""),
            ),
            _pr().from_result(fix),
            review=pending.review,
            usage=pending.usage,
        )
    # A successful fix push moves the head: an approved head bound by the gate that resumed this
    # round (or an earlier gate) is stale now. Drop it so a later pr_merge merges the verified
    # head (or refuses an unapproved foreign head) instead of failing as "approval stale".
    ctx.pop(_pr().APPROVED_HEAD_CTX, None)
    ctx.pop(_pr().APPROVED_HEAD_NUMBER_CTX, None)
    state.round_i = pending.round_i + 1
    state.pushed_sha = str(fix.get("sha") or "")
    state.previous = pending.findings
    return None


def _resume_pending_fix(
    pending: _PendingFix,
    ctx: dict,
    step: dict,
    emit,
    dev_provider: Provider,
    repo: str,
    pr_number: int,
) -> tuple[_LoopState | None, dict | None]:
    """Continue a paused fix round after approval without re-reviewing the same head.

    Returns ``(state, result)``: state ``None`` when the PR head moved since the gate (fresh review loop);
    otherwise ``result`` is the step result when the resumed fix paused or failed, ``None`` to continue."""
    pr = dev_provider.get_pr(repo, pr_number)
    if pr.head_sha != pending.head:
        return None, None
    if (target := _pr().pushtarget.current()) is not None:
        target.bind_pr_head(pr.head_ref)
    diff = dev_provider.pr_diff(repo, pr_number)
    step_name = str(step.get("name") or step.get("type") or "pr_review")
    fix = _pr()._fix_round(
        pending.findings,
        diff,
        ctx,
        step,
        emit,
        extra_name=_pr()._next_extra_name(ctx, step_name, RecordKind.FIX),
        provider=dev_provider,
        repo=repo,
        pr_number=pr_number,
    )
    state = _pr()._LoopState()
    return state, _pr()._after_fix_round(fix, ctx, state, pending)
