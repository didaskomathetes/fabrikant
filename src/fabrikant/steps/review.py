"""Step: review — cross-model cold critic (ADR 0003, issue #12).

Starts an agent session with a **different model** than the builder step
(fresh context, no bias). File changes of that session are discarded
(:mod:`fabrikant.review_worktree`). The reviewer verdict lands in the run record
(`review` field: verdict, findings). `changes_requested` → step fails →
run fails (findings in the summary). So the reviewer can
reset the run, the builder cannot.

Step def:
    type: review
    model: <required, must be ≠ builder model>
    backend: opencode | claude_code | codex   (default: opencode / FABRIKANT_AGENT_BACKEND)
    endpoint: <opencode>
    target: <optional, {vars}-substituted; default: output of the last agent step>
    prompt_file: <optional, replaces the review template>
"""

from __future__ import annotations

import json
import os

from ..context import _substitute
from ..failures import failed
from ..i18n import t as _t
from ..review_worktree import discarding_changes
from ..runmodel import AcceptanceStatus, FailureKind
from ..spec_sources import resolve_relative
from .agent import _step_agent_backend
from .extra_context import prompt_values, render_extra_context, with_human_decision, with_run_note

_REVIEW_TEMPLATE = (
    "You are an independent reviewer with a fresh context. You were NOT part of the work below.\n"
    "Review it critically and respond with ONLY a JSON object (no markdown, no surrounding text):\n"
    '{"verdict": "approved" | "changes_requested",\n'
    ' "findings": [{"severity": "high" | "medium" | "low", "text": "<finding>"}],\n'
    ' "acceptance": [{"criterion": "<criterion>", "status": "met" | "unmet" | "unverifiable", "evidence": "<evidence>"}],\n'
    ' "summary": "<one sentence>"}\n\n'
    '"acceptance" (ADR 0013) is required only when acceptance criteria were given — one entry\n'
    "per criterion; otherwise omit it or use an empty list.\n\n"
    "Work to review:\n---\n{target}\n---\n"
)

# Backend of the review steps if neither step nor FABRIKANT_AGENT_BACKEND sets one.
DEFAULT_REVIEW_BACKEND = "opencode"
# This many findings are named in the summary of a failed review.
SUMMARY_FINDINGS = 5
# Status vocabulary of the AC verification (ADR 0013 stage 2).
ACCEPTANCE_STATUSES = tuple(s.value for s in AcceptanceStatus)
# Keys a finding dict may carry the text under (local models deviate from the JSON
# contract and use e.g. "description"; the first non-empty value wins).
FINDING_TEXT_KEYS = ("text", "description", "title", "finding", "message", "body", "detail")


def _validate_acceptance(raw: object) -> list[dict] | None:
    """Validate the ``acceptance`` field of the verdict (ADR 0013 stage 2).

    Returns the normalized list ``[{criterion, status, evidence}]``;
    missing field → ``[]``. Invalid structure (not a list, entry not a
    dict, empty criterion, unknown status) → ``None`` — the verdict
    is rejected instead of silently ignored."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    out: list[dict] = []
    for entry in raw:
        if not isinstance(entry, dict):
            return None
        criterion = str(entry.get("criterion") or "").strip()
        status = str(entry.get("status") or "").strip()
        if not criterion or status not in ACCEPTANCE_STATUSES:
            return None
        out.append({"criterion": criterion, "status": status, "evidence": str(entry.get("evidence") or "").strip()})
    return out


def _normalize_finding(f: object) -> dict | None:
    """One finding as ``{severity, text}``; ``None`` = unusable (no text under any key).

    Non-dict entries become ``{severity: "medium", text: str(f)}`` (the model returned
    prose instead of an object) — unless they carry no text at all (empty, whitespace-only
    or ``null``), which is unusable like a text-less dict. Dict entries: the first
    non-empty value of :data:`FINDING_TEXT_KEYS` wins — a model that writes ``description``
    instead of ``text`` still lands a readable finding; a dict with no text anywhere is
    unusable (``None``), because an empty ``[severity]`` line helps nobody."""
    if not isinstance(f, dict):
        text = "" if f is None else str(f).strip()
        if not text:
            return None
        return {"severity": "medium", "text": text}
    text = ""
    for key in FINDING_TEXT_KEYS:
        value = str(f.get(key) or "").strip()
        if value:
            text = value
            break
    if not text:
        return None
    out = {k: v for k, v in f.items() if k not in FINDING_TEXT_KEYS}  # keep path/line/suggestion etc.
    out["text"] = text  # canonical key; the alternative keys are dropped (``text`` is the contract)
    return out


def _parse_verdict(text: str) -> dict | None:
    """Extract the JSON verdict from the agent final text (tolerant:
    first '{' to last '}'). None = no valid verdict."""
    t = (text or "").strip()
    start, end = t.find("{"), t.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        d = json.loads(t[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(d, dict) or d.get("verdict") not in ("approved", "changes_requested"):
        return None
    findings = d.get("findings") or []
    if not isinstance(findings, list):
        findings = [str(findings)]
    normalized: list[dict] = []
    for f in findings:
        nf = _normalize_finding(f)
        if nf is None:
            return None  # a finding without usable text: reject the verdict, never post an empty line
        normalized.append(nf)
    d["findings"] = normalized
    acceptance = _validate_acceptance(d.get("acceptance"))
    if acceptance is None:
        return None  # invalid acceptance JSON is rejected, not silently ignored (ADR 0013)
    d["acceptance"] = acceptance
    return d


def _resolve_backend(step: dict) -> str:
    """Reviewer-Backend: Step → ``FABRIKANT_AGENT_BACKEND`` → ``opencode``."""
    return (step.get("backend") or os.environ.get("FABRIKANT_AGENT_BACKEND") or DEFAULT_REVIEW_BACKEND).strip()


def _same_model(model: str, builder_model: str) -> bool:
    """Whether the reviewer model equals the builder model (ADR 0003, the cold-critic comparison).

    Both models must be known (non-empty); unknown models are never "equal"."""
    reviewer = (model or "").strip()
    builder = (builder_model or "").strip()
    return bool(reviewer) and reviewer == builder


def _check_cold_critic(model: str, ctx: dict, label: str) -> dict | None:
    """Checks the reviewer model (ADR 0003): required and ≠ builder model.

    ``label`` introduces the error message (``review step``, ``pr_review``).
    Returns a ``failed`` result or None if the model fits."""
    if not model:
        return failed(_t("steps.review.model_missing_required", label=label), FailureKind.ENVIRONMENT)
    if _same_model(model, ctx.get("last_agent_model") or ""):
        return failed(
            _t("steps.review.model_must_be_builder_model", label=label, model=model),
            FailureKind.ENVIRONMENT,
        )
    return None


def _finding_label(f: dict) -> str:
    """A finding as ``[severity] text`` (missing fields → ``?`` or empty)."""
    return f"[{f.get('severity', '?')}] {f.get('text', '')}"


def _summarize_findings(findings: list[dict], n: int = SUMMARY_FINDINGS) -> str:
    """The first ``n`` findings on one line for the step summary; empty → ``without findings``."""
    return "; ".join(_finding_label(f) for f in findings[:n]) or _t("steps.review.without_findings")


def _review_field(verdict: dict, model: str, **extra) -> dict:
    """``review`` field of the run record (verdict contract, ADR 0003) plus step-specific fields.

    ``acceptance`` (ADR 0013): AC verification per criterion — even
    `unverifiable` lands in the run record but does not block."""
    return {
        "verdict": verdict["verdict"],
        "model": model,
        "findings": verdict["findings"],
        "acceptance": verdict.get("acceptance", []),
        "summary": str(verdict.get("summary", "")),
        **extra,
    }


def _review_prompt(ctx: dict, step: dict, emit) -> tuple[str, dict | None]:
    """The review prompt and, on an invalid review target/file, the failed step result."""
    raw_target = (step.get("target") or "").strip()
    target = _substitute(raw_target, prompt_values(ctx)) if raw_target else (ctx.get("last_agent_output") or "").strip()
    if not target:
        return "", failed(_t("steps.review.review_step_nothing_to_review"), FailureKind.ENVIRONMENT)
    if step.get("prompt_file"):
        pf = resolve_relative(step["prompt_file"], ctx.get("spec_path"))
        if not pf.is_file():
            return "", failed(_t("steps.review.review_step_prompt_file_missing", pf=pf), FailureKind.ENVIRONMENT)
        template = pf.read_text(encoding="utf-8").strip()
    else:
        template = _REVIEW_TEMPLATE
    prompt = _substitute(template, {**prompt_values(ctx), "target": target})
    note_template = template + raw_target if "{target}" in template else template
    prompt = with_human_decision(with_run_note(prompt + render_extra_context(ctx, step, emit), ctx, note_template), ctx)
    return prompt, None


def _step_review(ctx: dict, step: dict, emit) -> dict:
    """Cross-Model Cold Critic (ADR 0003)."""
    model = (step.get("model") or "").strip()
    if err := _check_cold_critic(model, ctx, "review-Step"):
        return err
    prompt, err = _review_prompt(ctx, step, emit)
    if err is not None:
        return err
    backend = _resolve_backend(step)
    res = discarding_changes(ctx, emit, lambda: _step_agent_backend(ctx, step, emit, backend, prompt))
    if not res.get("ok"):
        return res  # Backend error — no verdict
    verdict = _parse_verdict(res.get("output", ""))
    if verdict is None:
        return {
            "ok": False,
            "summary": _t("steps.review.review_step_no_json_verdict"),
            "output": res.get("output", ""),
            "usage": res.get("usage"),
        }
    findings = verdict["findings"]
    review_field = _review_field(verdict, model)
    if verdict["verdict"] == "approved":
        return {
            "ok": True,
            "summary": f"approved · {review_field['summary']}" if review_field["summary"] else "approved",
            "review": review_field,
            "usage": res.get("usage"),
        }
    return failed(
        f"changes_requested ({len(findings)} Findings): {_summarize_findings(findings)}",
        FailureKind.OUTCOME,
        output=res.get("output", ""),
        review=review_field,
        usage=res.get("usage"),
    )
