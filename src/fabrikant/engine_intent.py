"""Trigger/approval intent formatting for the run engine (extracted from ``engine``).

Pure helpers that describe what a run/ step will do and why it pauses for approval:
trigger links, step intent text, permission formatting and the approval context /
condition / reason. No run state is read or written here; the engine resolves the
``run_ctx`` variables and passes them in.
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import replace

from . import connections
from .approval import ApprovalRequest
from .backends import agent_backend_name
from .context import _PLACEHOLDER_RE, _cap, _cond_matches, _substitute
from .i18n import t as _t
from .runmodel import CREATED_ISSUES_VAR, MAX_CREATED_ISSUES


def _trigger_link(spec: dict, trigger: str, kind: str, path: str) -> str:
    """GitHub link to the trigger object (``on_<kind>:#N``, optional ``@sha``) if the repo is known."""
    m = re.match(rf"on_{kind}:#(\d+)", trigger or "")
    repo = spec.get("github")
    if not m or not repo:
        return ""
    return f"https://github.com/{repo}/{path}/{m.group(1)}"


def _issue_link(spec: dict, trigger: str) -> str:
    """GitHub link to the trigger issue (on_issue:#N), if the repo is known.

    Only for on_issue triggers; otherwise empty (no issue context). The link gives
    the approver/debugging a direct path to the origin of the run."""
    return _trigger_link(spec, trigger, "issue", "issues")


def _pr_link(spec: dict, trigger: str, run_ctx: dict | None) -> str:
    """Link to the run's PR: `pr_url` from the run variables (on_pr scheduler,
    pr step), otherwise from the on_pr trigger + spec repo (older runs without `pr_url`)."""
    url = str((run_ctx or {}).get("pr_url") or "")
    return url or _trigger_link(spec, trigger, "pr", "pull")


def _format_permissions(perms: list[dict | str] | None) -> list[str]:
    """Permission rules (step.permissions) as a readable list, e.g. 'edit * → allow'.

    Shows the approver WHICH permissions the agent step gets (containment)."""
    out = []
    for p in perms or []:
        if isinstance(p, dict):
            out.append(f"{p.get('permission', '?')} {p.get('pattern', '*')} → {p.get('action', '?')}")
        else:
            out.append(str(p))
    return out


def _as_list(v: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Spec value as a list (``labels: x`` and ``labels: [x, y]`` are both allowed)."""
    if v in (None, ""):
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def _issue_intent(step: dict) -> str:
    """Issue step concretely: number + label diff, so the approver sees what changes
    (e.g. ``Issue #42: +ready for development −needs approval``)."""
    head = f"Issue #{step['number']}" if step.get("number") else f"Issue {step.get('repo', '')}"
    action = step.get("action", "")
    if action != "label":
        return f"{head}: {action}"
    diff = [f"+{lbl}" for lbl in _as_list(step.get("labels"))]
    diff += [f"−{lbl}" for lbl in _as_list(step.get("remove_labels"))]
    return f"{head}: {' '.join(diff) or 'labels unchanged'}"


def _step_intent(step: dict, run_ctx: dict | None = None) -> str:
    """Short description of what the step will do (approval context: 'what').

    Derived deterministically from the spec — no LLM, no untrusted content.
    With run_ctx, {variables} (e.g. {issue_number}, {label}) are resolved to the
    runtime values so the approver sees the actual command.
    Unknown placeholders stay unchanged (safe: no crash, no wrong value)."""
    t = step.get("type")
    if t == "shell":
        cmd = " ".join(str(step.get("cmd", "")).split())
        intent = f"Shell-Befehl: {cmd}"
    elif t == "agent":
        with contextlib.suppress(connections.InvalidConnection):
            step = connections.apply_to_step(step, with_secret=False)  # display only: no decrypting
        backend = agent_backend_name(step)
        model = (step.get("model") or os.environ.get("FABRIKANT_AGENT_MODEL", "")).strip()
        bits = [f"Agent-Backend: {backend or '(unset)'}"]
        if model:
            bits.append(f"model: {model}")
        intent = " · ".join(bits)
    elif t == "git":
        parts = []
        if step.get("fetch"):
            parts.append("fetch")
        if step.get("branch"):
            parts.append(f"branch {step['branch']}")
        if step.get("commit"):
            parts.append("commit")
        if step.get("push"):
            parts.append("push")
        intent = f"Git: {', '.join(parts) or 'no-op'}"
    elif t == "pr":
        intent = f"PR anlegen: {step.get('repo', '')} (base {step.get('base', 'main')})"
    elif t == "http":
        intent = f"HTTP {step.get('method', 'GET')} {step.get('url', '')}"
    elif t == "llm":
        intent = "LLM-Call"
    elif t == "review":
        intent = "Cross-Model-Review"
    elif t == "pr_review":
        intent = f"PR-Review (Reviewer-Identity): {step.get('repo', '')}"
    elif t == "pr_merge":
        intent = f"PR mergen ({step.get('method', 'squash')}): {step.get('repo', '')}"
    elif t == "issue":
        intent = _issue_intent(step)
    elif t == "human_gate":
        intent = _t("engine.criticality_check_human_approval_if")
    elif t == "escalation":
        intent = "Escalation to a human (ADR 0059): wait, then resume"
    elif t == "report":
        intent = f"Report: {step.get('write', '(log only)')}"
    elif t == "notify":
        intent = "Benachrichtigung"
    elif t == "state":
        intent = f"State {step.get('action', '')} {step.get('key', '')}"
    elif t == "verify":
        intent = "Verify-Checks"
    else:
        intent = f"Step-Typ: {t}"
    if run_ctx:
        intent = _substitute(intent, run_ctx)
    return intent


def _approval_context(
    spec: dict,
    trigger: str,
    *,
    reason: str,
    step: dict | None = None,
    tier: int | None = None,
    run_ctx: dict | None = None,
    condition: str = "",
) -> ApprovalRequest:
    """Approval request: what happens, why, which permissions, which issue/PR.

    Written into the run record (record['approval']) and shown in log/UI/chat
    so the approver knows WHAT is approved and WHY
    (which step, which agent permissions, which triggering issue, which PR, which tier).
    run_ctx resolves {variables} in the 'what' text (e.g. {issue_number} → 42).
    The optional step field `approval_reason` (template, e.g. "{reasoning}" from
    a previous llm step) provides the domain rationale ('why')."""
    pr = _pr_link(spec, trigger, run_ctx)
    req = ApprovalRequest(
        reason=reason,
        condition=condition,
        issue=_issue_link(spec, trigger),
        pr=pr,
        pr_title=str((run_ctx or {}).get("pr_title") or "") if pr else "",
    )
    if step is not None:
        req = replace(
            req,
            step=step.get("name", ""),
            why=_approval_reason(step, run_ctx),
            what=_step_intent(step, run_ctx),
            permissions=_format_permissions(step.get("permissions")),
        )
    if tier is not None:
        what = _t("approval.tier_what", tier=tier)
        # What the run produced: the tier gate lists the issues it created, so the sign-off
        # decides on real output, not only on the tier's abstract rule.
        if created := str((run_ctx or {}).get(CREATED_ISSUES_VAR) or "").strip():
            refs = created.split()
            issues = ", ".join(refs[:MAX_CREATED_ISSUES])
            if len(refs) > MAX_CREATED_ISSUES:  # never silently cut the sign-off list
                issues += " " + _t("approval.created_issues_more", n=len(refs) - MAX_CREATED_ISSUES)
            what += "\n" + _t("approval.created_issues", issues=issues)
        req = replace(req, tier=tier, what=what)
    return req


def _approval_condition(step: dict, ctx: dict) -> str | None:
    """Whether the step pauses BEFORE its execution — and why.

    None → no gate. "" → static `approval: true`. Otherwise the satisfied
    condition from `approval_when` (ADR 0017), e.g. "label = close":
    `approval_when: {var: value | [values]}` pauses only if EVERY variable
    (AND) has one of the values (OR). Missing variable → no match."""
    if step.get("approval"):
        return ""
    cond = step.get("approval_when")
    if not cond:
        return None
    if not _cond_matches(cond, ctx):
        return None
    return ", ".join(f"{var} = {ctx[var]}" for var in cond)


def _approval_reason(step: dict, run_ctx: dict | None) -> str:
    """The step's `approval_reason` with resolved {variables}; "" if not set.

    If a referenced variable is missing in the run, the result is "" instead of a raw
    "{reasoning}" in the approval context."""
    tmpl = step.get("approval_reason")
    run_ctx = run_ctx or {}
    if not isinstance(tmpl, str) or any(v not in run_ctx for v in _PLACEHOLDER_RE.findall(tmpl)):
        return ""
    return _cap(_substitute(tmpl, run_ctx).strip())


def _emit_approval(emit, approval: ApprovalRequest) -> None:
    """Write the approval context to the run log (more context than just the step name)."""
    for line in approval.lines():
        emit(f"  {line}")
