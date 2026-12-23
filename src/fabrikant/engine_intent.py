"""Trigger/approval intent formatting for the run engine (extracted from ``engine``).

Pure helpers that describe what a run/ step will do and why it pauses for approval:
trigger links, step intent text, permission formatting and the approval context /
condition / reason. No run state is read or written here; the engine resolves the
``run_ctx`` variables and passes them in.
"""

from __future__ import annotations

import re
from dataclasses import replace

from .approval import ApprovalRequest
from .context import _PLACEHOLDER_RE, _cap, _cond_matches, _substitute
from .i18n import t as _t
from .runmodel import CREATED_ISSUES_VAR, MAX_CREATED_ISSUES
from .steps import registry as _step_registry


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
    pr step), otherwise from the on_pr trigger + spec repo (older runs without `pr_url`),
    else from a `pr_number` variable + the project repo (manual run on a PR)."""
    ctx = run_ctx or {}
    url = str(ctx.get("pr_url") or "")
    if url:
        return url
    link = _trigger_link(spec, trigger, "pr", "pull")
    if link:
        return link
    number = str(ctx.get("pr_number") or "").strip()
    repo = spec.get("github")
    return f"https://github.com/{repo}/pull/{number}" if number.isdigit() and repo else ""


_PR_URL_NUMBER_RE = re.compile(r"/(?:pull|merge_requests)/(\d+)(?:[/?#]|$)")


def _pr_number_from_url(url: object) -> str:
    """PR/MR number from a web URL (GitHub ``/pull/N`` or GitLab ``/-/merge_requests/N``); "" if none."""
    match = _PR_URL_NUMBER_RE.search(str(url or ""))
    return match.group(1) if match else ""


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


def _issue_intent(step: dict, run_ctx: dict | None = None) -> str:
    """Issue step concretely: number + label diff, plus a create_from_file preview."""
    return _step_registry._issue_intent(step, run_ctx)


def _step_intent(step: dict, run_ctx: dict | None = None) -> str:
    """Short description of what the step will do (approval context: 'what').

    Delegates to the step-type builder in :mod:`fabrikant.steps.registry`
    (catalog texts, default for unknown types). Derived deterministically from
    the spec — no LLM; a `create_from_file` issue step previews validated local
    file entries (untrusted text, never substituted)."""
    return _step_registry.intent_for(step, run_ctx)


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
    ctx = run_ctx or {}
    pr = _pr_link(spec, trigger, run_ctx)
    head_sha = ""
    if pr or str(ctx.get("pr_number") or "").strip():
        # The reviewed head: a head the run updated itself (update-branch) replaces the trigger's.
        head_sha = str(ctx.get("pr_verified_head_sha") or ctx.get("pr_head_sha") or "")
    req = ApprovalRequest(
        reason=reason,
        condition=condition,
        issue=_issue_link(spec, trigger),
        pr=pr,
        pr_title=str((run_ctx or {}).get("pr_title") or "") if pr else "",
        head_sha=head_sha,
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
