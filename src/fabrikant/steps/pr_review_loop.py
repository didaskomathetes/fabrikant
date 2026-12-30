"""Review rounds, read-only reviewer setup and loop orchestration for ``pr_review`` (internal).

Owns reviewer setup and read-only enforcement, verdict retries, round execution,
loop state, round settlement and result shaping. Patchable collaborators resolve
through the :mod:`fabrikant.steps.pr_review` facade.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from types import ModuleType

from ..hosting import Provider, PullRequest
from ..steprecords import ExtraRecord, RecordKind, review_round_record_name


def _pr() -> ModuleType:
    """The :mod:`fabrikant.steps.pr_review` facade, resolved lazily (tests patch ``pr_review.*``)."""
    from . import pr_review

    return pr_review


_SCOPE_TEMPLATE = (
    "\nReport at most {max_findings} findings, most severe first. Skip nitpicks and style\n"
    "preferences: a finding names a concrete defect or an unmet acceptance criterion. Where\n"
    'the fix is small and clear, add it to the finding as "suggestion" (a short code change).\n'
)

_PREVIOUS_TEMPLATE = (
    "\nThe previous review round requested these changes; the developer has pushed fixes since:\n"
    "{findings}\n"
    "First verify each previous finding against the current diff and report it again only if\n"
    "it is still unresolved. Report a new finding only if it is high severity or a regression\n"
    "introduced by the fixes. If every previous finding is resolved and no such new finding\n"
    'exists, the verdict is "approved".\n'
)
DEFAULT_MAX_FINDINGS = 5
VERDICT_RETRIES = 1
COMMENT_ONLY_KEY = "comment_only"  # step key (bool): post every verdict as a COMMENT review
# The review round reads untrusted PR text: shell/web/edit tools are a data path out (an
# injected instruction can make the model fetch an attacker URL with repo content in it).
# Review rounds are read-only by default, on every backend (:data:`READ_ONLY_REVIEWER`); a backend
# without a read-only default refuses to review unless the spec restricts it itself (fail closed).
# opencode/opencode_cli: deny rules (with step rules present, the opencode_cli backend denies every
# built-in permission first, so unnamed built-ins are closed too); the list names the 1.x and 2.x
# action names of shell, subagents (a subagent runs with its own, wider permissions), skills,
# code mode and outside-workdir access, plus the web tools.
REVIEWER_DENIED_TOOLS = (
    "bash",
    "shell",
    "edit",
    "webfetch",
    "websearch",
    "codesearch",
    "task",
    "subagent",
    "skill",
    "execute",
    "external_directory",
)
REVIEWER_PERMISSIONS: tuple[dict[str, str], ...] = (
    {"permission": "read", "pattern": "*", "action": "allow"},  # read-only, not "no tools"
    *({"permission": tool, "pattern": "*", "action": "deny"} for tool in REVIEWER_DENIED_TOOLS),
)
REVIEWER_TOOLS_CLAUDE_CODE = "Read,Grep,Glob"  # read-only built-ins (claude_code `--tools`)
REVIEWER_TOOLS_COPILOT = "view,glob,grep"  # read-only tools (copilot `--available-tools`)
REVIEWER_SANDBOX_CODEX = "read-only"  # codex `--sandbox`: commands cannot write, no network


@dataclass(frozen=True)
class ReadOnlyDefault:
    """How a backend's review round is made read-only.

    ``key``/``value``: the step option that restricts the backend's tools and its read-only value.
    ``opt_in``: step options with which the spec restricts (or widens) the tools itself — any of
    them set means the spec decided, and the default stays out."""

    key: str
    value: object
    opt_in: tuple[str, ...]

    def applies(self, step: dict) -> bool:
        """True if the spec names none of the options, i.e. the read-only default is needed."""
        return not any(k in step for k in self.opt_in)

    def step_value(self) -> object:
        """The value for the step def — a fresh copy of rule lists, so a caller can't change the default."""
        return [dict(r) for r in self.value] if isinstance(self.value, tuple) else self.value


# Backend → read-only default of the review round. A backend missing here has none: `pr_review`
# refuses to run on it unless the step sets `tools` or `permissions` (:func:`_reviewer_step`).
READ_ONLY_REVIEWER: dict[str, ReadOnlyDefault] = {
    "opencode": ReadOnlyDefault("permissions", REVIEWER_PERMISSIONS, ("permissions",)),
    "claude_code": ReadOnlyDefault("tools", REVIEWER_TOOLS_CLAUDE_CODE, ("tools",)),
    "copilot": ReadOnlyDefault("available_tools", REVIEWER_TOOLS_COPILOT, ("available_tools", "tools")),
    "codex": ReadOnlyDefault("sandbox", REVIEWER_SANDBOX_CODEX, ("sandbox",)),
}
# Step options that count as an explicit restriction on a backend without a read-only default.
_EXPLICIT_TOOL_KEYS = ("tools", "permissions")

_HEAD_SYNC_TIMEOUT_S = 90
_HEAD_SYNC_INTERVAL_S = 3


def _apply_acceptance_gate(verdict: dict) -> None:
    """ADR 0013 stage 2: ≥ 1 `unmet` AC → `changes_requested` — deterministically,
    independent of the reviewer verdict. Every unmet criterion is added as a
    high-severity finding so the bounded fix rounds (ADR 0010)
    address it. `unverifiable` does not block (run record/review text only)."""
    unmet = [a for a in verdict.get("acceptance", []) if a["status"] == "unmet"]
    if not unmet:
        return
    verdict["verdict"] = "changes_requested"
    for a in unmet:
        verdict["findings"].append({"severity": "high", "text": f"unmet acceptance criterion: {a['criterion']}"})


def _resolve_pr_number(ctx: dict, step: dict, repo: str, provider: Provider) -> int:
    """PR number: step def ({pr_number} substituted) → ctx → lookup by head branch."""
    raw = _pr()._substitute(str(step.get("pr") or ""), ctx).strip()
    if not raw:
        raw = str(ctx.get("pr_number") or "").strip()
    if raw.isdigit():
        return int(raw)
    branch = str(ctx.get("branch") or "")
    if branch and branch != "-":
        owner = repo.split("/", 1)[0]
        prs = provider.list_prs(repo, state="open", head=f"{owner}:{branch}")
        if prs:
            return prs[0].number
    raise ValueError(_pr().t("steps.pr_review.pr_review_pr_number_cannot", raw=raw, branch=branch))


def _wait_for_head(provider: Provider, repo: str, pr_number: int, sha: str, ctx: dict | None = None) -> bool:
    """Polls the PR until the host reports ``sha`` as head. False = timeout; cancel-aware (ADR 0098)."""
    deadline = time.monotonic() + _pr()._HEAD_SYNC_TIMEOUT_S
    project = str(ctx.get("project") or "") if ctx else ""
    run_id = str(ctx.get("run_id") or "") if ctx else ""
    while True:
        pr = provider.get_pr(repo, pr_number)
        if pr.head_sha == sha:
            return True
        if time.monotonic() >= deadline:
            return False
        _pr().cancellation.wait(
            _pr()._HEAD_SYNC_INTERVAL_S, project=project or None, run_id=run_id or None, deadline=deadline
        )


def _review_base_template(step: dict, ctx: dict, emit) -> str:
    """Base review template: ``prompt_file`` (relative to the spec) replaces the built-in one
    (ADR 0071 s.2). A missing file falls back to the built-in template (with a warning)."""
    if step.get("prompt_file"):
        pf = _pr().resolve_relative(step["prompt_file"], ctx.get("spec_path"))
        if pf.is_file():
            text = pf.read_text(encoding="utf-8").strip()
            if "{target}" not in text:
                raise _pr().ConfigError(_pr().t("steps.pr_review.prompt_file_without_target", pf=pf))
            return text
        emit(_pr().t("steps.pr_review.prompt_file_missing_fallback", pf=pf))
    return _pr()._REVIEW_TEMPLATE


def _reviewer_step(step: dict, backend: str) -> dict:
    """Step def of the review round: read-only by default (see :data:`READ_ONLY_REVIEWER`).

    An explicit restriction in the spec wins — `permissions` (opencode), `tools` (claude_code,
    copilot), `available_tools` (copilot), `sandbox` (codex): a reviewer that has to run commands
    opts in, paying for it (docs/steps.md). Fails closed: a backend without a read-only default
    raises :class:`ConfigError` unless the step sets `tools` or `permissions` itself.
    Fix rounds keep the builder defaults — they build, test and push (:func:`_fix_step`)."""
    s = dict(step)
    if "permissions" not in s:  # opencode rules; other backends ignore the key
        s["permissions"] = [dict(r) for r in _pr().REVIEWER_PERMISSIONS]
    default = _pr().READ_ONLY_REVIEWER.get(backend)
    if default is None:
        if not any(k in step for k in _pr()._EXPLICIT_TOOL_KEYS):
            raise _pr().ConfigError(_pr().t("steps.pr_review.reviewer_not_read_only", backend=backend))
        return s
    if default.applies(step):
        s[default.key] = default.step_value()
    return s


def _review_diff(
    diff: str,
    ctx: dict,
    step: dict,
    emit,
    previous: list[dict] | None = None,
    record_name: str | None = None,
) -> tuple[dict | None, dict]:
    """Cross-model review of the diff. Returns (verdict|None, backend result).

    ``previous``: findings of the previous round — the reviewer verifies them first.
    ``record_name``: trace/record name of a later review round (default: the step name)."""
    model = (step.get("model") or "").strip()
    if err := _pr()._check_cold_critic(model, ctx, "pr_review"):
        return None, err
    max_findings = max(1, int(step.get("max_findings", _pr().DEFAULT_MAX_FINDINGS)))
    template = _pr()._review_base_template(step, ctx, emit)
    prompt = (
        _pr()._substitute(template, {**_pr().prompt_values(ctx), "target": _pr()._cap(diff)})
        + _pr()._SCOPE_TEMPLATE.format(max_findings=max_findings)
        + (_pr()._PREVIOUS_TEMPLATE.format(findings=_pr()._format_findings(previous)) if previous else "")
        + _pr()._requirements(ctx)
        + _pr().render_extra_context(ctx, step, emit)
    )
    prompt = _pr().with_human_decision(_pr().with_run_note(prompt, ctx, template), ctx)
    backend = _pr()._resolve_backend(step)
    review_step = _pr()._reviewer_step(step, backend)  # read-only by default
    if record_name:
        review_step = {**review_step, "name": record_name}
    res: dict = {}
    total_usage: dict | None = None

    def merged(res: dict) -> dict:
        return {**res, "usage": total_usage} if total_usage is not None else res

    # An unparseable verdict (no/broken JSON) is retried a bounded number of times —
    # local models occasionally deliver this (#80). Same for a session that exited non-zero
    # but delivered prose without an error event (`prose_failure`): the model produced no
    # usable verdict — retrying can heal it. A real backend error (every other `ok: False`)
    # is NOT retried (the agent step has its own retry logic, ADR 0012).
    for attempt in range(1 + _pr().VERDICT_RETRIES):
        res = _pr().discarding_changes(
            ctx, emit, lambda: _pr()._step_agent_backend(ctx, review_step, emit, backend, prompt)
        )
        total_usage = _merge_usage(total_usage, res.get("usage"))
        if not res.get("ok"):
            if not res.get("prose_failure"):
                return None, merged(res)
            # Class `outcome` (not `unknown`) — see `_session_failure` (agent step).
            emit(_pr().t("steps.pr_review.no_valid_json_verdict_attempt", v1=attempt + 1, v2=1 + _pr().VERDICT_RETRIES))
        verdict = _pr()._parse_verdict(res.get("output", ""))
        if verdict:
            _pr()._apply_acceptance_gate(verdict)  # unmet → changes_requested (ADR 0013), before the finding cap
            verdict["findings"] = _pr()._rank_findings(verdict["findings"], max_findings)
            return verdict, merged(res)
        emit(_pr().t("steps.pr_review.no_valid_json_verdict_attempt", v1=attempt + 1, v2=1 + _pr().VERDICT_RETRIES))
    return None, merged(res)


@dataclass
class _LoopState:
    """Review loop progress: next round index, head pushed by the last fix, previous findings."""

    round_i: int = 0
    pushed_sha: str = ""
    previous: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class _Reviewed:
    """A reviewed (and parsed) round before its verdict is posted."""

    round_i: int
    head_sha: str
    diff: str
    verdict: dict
    res: dict
    review_field: dict
    pr: PullRequest


@dataclass(frozen=True)
class _Posted:
    """The posted verdict and the review field reported by the step."""

    review_field: dict
    effective_verdict: str


def _merge_usage(total: dict | None, usage: object) -> dict | None:
    """Aggregate the step-usage dicts of a review round's attempts (numeric fields summed once)."""
    if not isinstance(usage, dict) or not usage:
        return total
    if total is None:
        return dict(usage)
    out = dict(total)
    for key, value in usage.items():
        if isinstance(value, dict):
            continue
        current = out.get(key)
        if isinstance(value, bool):
            if current is None:
                out[key] = value
        elif isinstance(value, (int, float)):
            if isinstance(current, (int, float)) and not isinstance(current, bool):
                out[key] = current + value
            elif current is None:
                out[key] = value
        elif isinstance(value, str):
            if not out.get(key):
                out[key] = value
        elif current is None and value is not None:
            out[key] = value
    return out


def _review_record_summary(round_i: int, verdict: dict | None, res: dict) -> str:
    """Visible summary of a review round: verdict, reviewer summary and findings (or the failure)."""
    number = round_i + 1
    if verdict is None:
        detail = str(res.get("summary") or _pr().t("steps.pr_review.unreadable_output"))
        return _pr().t("steps.pr_review.review_round_summary_no_verdict", n=number, detail=detail)
    label = str(verdict.get("verdict") or "")
    lines = [_pr().t("steps.pr_review.review_round_summary", n=number, verdict=label)]
    summary = str(verdict.get("summary") or "").strip()
    if summary:
        lines.append(summary)
    formatted = _pr()._format_findings(verdict.get("findings") or [])
    if formatted:
        lines.append(formatted)
    return "\n".join(lines)


def _record_review(
    ctx: dict,
    step: dict,
    round_i: int,
    verdict: dict | None,
    res: dict,
    duration: float,
    summary: str,
) -> None:
    """Record the first review round in the step's own record fields, later rounds as extra records."""
    if round_i == 0:
        ctx[_pr()._BASE_CTX] = {
            "summary": summary,
            "output": str(res.get("output") or ""),
            "duration_s": round(duration, 2),
            "usage": res.get("usage"),
        }
        return
    step_name = str(step.get("name") or step.get("type") or "pr_review")
    name = review_round_record_name(step_name, round_i + 1)
    record = ExtraRecord.from_result(
        name,
        "agent",
        {**res, "summary": summary},
        duration,
        kind=RecordKind.REVIEW_ROUND,
    )
    extras = _pr()._extras(ctx)
    idx = next(
        (i for i, extra in enumerate(extras) if extra.name == name and extra.kind == RecordKind.REVIEW_ROUND),
        None,
    )
    if idx is None:
        extras.append(record)
    else:
        extras[idx] = record
    _pr()._publish_extras(ctx)


def _review_round(
    round_i: int,
    max_rounds: int,
    state: _LoopState,
    ctx: dict,
    step: dict,
    emit,
    dev_provider: Provider,
    repo: str,
    pr_number: int,
) -> _Reviewed | dict:
    """One review round: wait for a pushed head, review the diff and parse the verdict."""
    if state.pushed_sha and not _pr()._wait_for_head(dev_provider, repo, pr_number, state.pushed_sha, ctx):
        return _pr().failed(
            _pr().t(
                "steps.pr_review.pr_review_github_does_not",
                pr_number=pr_number,
                v2=_pr()._HEAD_SYNC_TIMEOUT_S,
                v3=state.pushed_sha[:7],
            ),
            _pr().FailureKind.TRANSIENT,
        )
    # Head binding (ADR 0071 s.2): the commit we review — a push during the review invalidates it.
    pr = dev_provider.get_pr(repo, pr_number)
    if (target := _pr().pushtarget.current()) is not None:
        target.bind_pr_head(pr.head_ref)  # an unbound PR loop: the host names the branch its fixes go to
    diff = dev_provider.pr_diff(repo, pr_number)
    emit(
        _pr().t(
            "steps.pr_review.review_round_progress",
            round=round_i + 1,
            total=max_rounds + 1,
            pr_number=pr_number,
            chars=len(diff),
        )
    )
    step_name = str(step.get("name") or step.get("type") or "pr_review")
    record_name = review_round_record_name(step_name, round_i + 1) if round_i > 0 else None
    placeholder_idx = (
        _pr()._add_running_extra(ctx, record_name, "agent", RecordKind.REVIEW_ROUND) if record_name is not None else -1
    )
    t0 = time.monotonic()
    try:
        verdict, res = _pr()._review_diff(diff, ctx, step, emit, state.previous, record_name=record_name)
    except BaseException:
        if placeholder_idx >= 0:
            _pr()._drop_extra(ctx, placeholder_idx)
        raise
    duration = time.monotonic() - t0
    summary = _review_record_summary(round_i, verdict, res)
    _pr()._record_review(ctx, step, round_i, verdict, res, duration, summary)
    if verdict is None:
        return _pr().failed(
            _pr().t(
                "steps.pr_review.pr_review_no_verdict_round",
                v1=round_i + 1,
                v2=res.get("summary", _pr().t("steps.pr_review.unreadable_output")),
            ),
            _pr().from_result(res),  # Class of the agent step; readable but unparseable output → unknown
            output=res.get("output", ""),
            usage=res.get("usage"),
        )
    review_field = _pr()._review_field(verdict, (step.get("model") or "").strip(), pr=pr_number, round=round_i + 1)
    return _Reviewed(
        round_i=round_i,
        head_sha=pr.head_sha,
        diff=diff,
        verdict=verdict,
        res=res,
        review_field=review_field,
        pr=pr,
    )


def _post_round(
    reviewed: _Reviewed,
    ctx: dict,
    step: dict,
    emit,
    reviewer_provider: Provider,
    dev_provider: Provider,
    repo: str,
    pr_number: int,
) -> _Posted | dict:
    """Post the review verdict (ADR 0071 s.2) and resolve an idempotent already-posted verdict."""
    verdict = reviewed.verdict
    review_field = reviewed.review_field
    usage = reviewed.res.get("usage")
    try:
        posted = _pr()._post_verdict(
            reviewer_provider,
            dev_provider,
            repo,
            pr_number,
            verdict,
            reviewed.head_sha,
            reviewed.diff,
            reviewed.pr,
            allowed_mentions=_pr()._allowed_mentions(step),
            comment_only=step.get(_pr().COMMENT_ONLY_KEY) is True,
            run_id=str(ctx.get("run_id") or ""),
        )
    except Exception as e:  # noqa: BLE001 - a post error (network, 403, …) is a transient failure
        return _pr().failed(
            _pr().t("steps.pr_review.pr_review_post_failed", reason=str(e)),
            _pr().FailureKind.TRANSIENT,
            review=review_field,
            usage=usage,
        )
    if not posted.get("posted"):
        if posted.get("stale"):
            # A head that moved during the review is a transient condition (re-review the new head).
            return _pr().failed(
                _pr().t("steps.pr_review.pr_review_head_moved", sha=reviewed.head_sha[:7]),
                _pr().FailureKind.TRANSIENT,
                review=review_field,
                usage=usage,
            )
        reason = posted.get("reason", _pr().t("steps.pr_review.not_posted"))
        emit(_pr().t("steps.pr_review.not_posted_line", reason=reason))  # already reviewed (idempotency)
    # Idempotency: report the verdict that is already posted for this head, not this run's.
    effective_verdict = posted.get("verdict", verdict["verdict"])
    if effective_verdict != verdict["verdict"]:
        review_field["verdict"] = effective_verdict
        review_field["findings"] = []
        review_field["summary"] = ""
    return _Posted(review_field=review_field, effective_verdict=effective_verdict)


def _record_own_head(ctx: dict, pr_number: int, head_sha: str, pushed_sha: str) -> None:
    """After an approval: if the approved head is this run's own fix push on the trigger's PR, record it as checked
    (:data:`~fabrikant.steps.pr_merge.VERIFIED_HEAD_CTX`), so a later ``pr_merge`` may queue it instead of failing
    with "head moved". A head someone else pushed is never recorded."""
    if pushed_sha and head_sha == pushed_sha and str(ctx.get("pr_number") or "").strip() == str(pr_number):
        ctx[_pr().VERIFIED_HEAD_CTX] = head_sha


def _approved_result(reviewed: _Reviewed, posted: _Posted, ctx: dict, pr_number: int, state: _LoopState) -> dict:
    """The step result for an approved round."""
    _pr()._record_own_head(ctx, pr_number, reviewed.head_sha, state.pushed_sha)
    summary = _pr().t("steps.pr_review.approved_summary", n=reviewed.round_i + 1)
    detail = str(posted.review_field.get("summary") or "").strip()
    if detail:
        summary = f"{summary} · {detail}"
    return {
        "ok": True,
        "summary": summary,
        "review": posted.review_field,
        "usage": reviewed.res.get("usage"),
    }


def _review_only_result(reviewed: _Reviewed, posted: _Posted) -> dict:
    """Review-only (max_rounds 0): a posted changes_requested is a successful run (ADR 0071 s.2)."""
    return {
        "ok": True,
        "summary": _pr().t("steps.pr_review.pr_review_review_only_changes", n=len(reviewed.verdict["findings"])),
        "review": posted.review_field,
        "usage": reviewed.res.get("usage"),
    }


def _exhausted_result(reviewed: _Reviewed, posted: _Posted, max_rounds: int) -> dict:
    """The fix rounds are spent and the reviewer still requests changes."""
    return _pr().failed(
        _pr().t(
            "steps.pr_review.pr_review_still_changes_requested",
            v1=max_rounds + 1,
            v2=_pr()._summarize_findings(reviewed.verdict["findings"]),
        ),
        _pr().FailureKind.OUTCOME,
        review=posted.review_field,
        usage=reviewed.res.get("usage"),
    )


def _settle_round(
    reviewed: _Reviewed,
    posted: _Posted,
    ctx: dict,
    step: dict,
    emit,
    state: _LoopState,
    pr_number: int,
    max_rounds: int,
    review_only: bool,
    dev_provider: Provider | None = None,
) -> dict | None:
    """Settle a review round: approval, review-only, exhaustion or a fix round (gate/failure/continue)."""
    if posted.effective_verdict == "approved":
        return _pr()._approved_result(reviewed, posted, ctx, pr_number, state)
    # changes_requested
    emit(_pr().t("steps.pr_review.changes_requested_findings", n=len(reviewed.verdict["findings"])))
    if review_only:
        return _pr()._review_only_result(reviewed, posted)
    if reviewed.round_i >= max_rounds:
        return _pr()._exhausted_result(reviewed, posted, max_rounds)
    step_name = str(step.get("name") or step.get("type") or "pr_review")
    fix = _pr()._fix_round(
        reviewed.verdict["findings"],
        reviewed.diff,
        ctx,
        step,
        emit,
        extra_name=_pr()._next_extra_name(ctx, step_name, RecordKind.FIX),
        provider=dev_provider,
        repo=str(step.get("repo") or ""),
        pr_number=pr_number,
    )
    pending = _pr()._PendingFix(
        findings=reviewed.verdict["findings"],
        head=reviewed.head_sha,
        round_i=reviewed.round_i,
        review=posted.review_field,
        usage=reviewed.res.get("usage"),
    )
    return _pr()._after_fix_round(fix, ctx, state, pending)


def _review_loop(
    ctx: dict,
    step: dict,
    emit,
    dev_provider: Provider,
    reviewer_provider: Provider,
    repo: str,
    pr_number: int,
    max_rounds: int,
    review_only: bool,
    state: _LoopState,
) -> dict:
    """The bounded review/fix rounds, continuing from ``state``."""
    while state.round_i <= max_rounds:
        reviewed = _pr()._review_round(state.round_i, max_rounds, state, ctx, step, emit, dev_provider, repo, pr_number)
        if not isinstance(reviewed, _Reviewed):
            return reviewed
        posted = _pr()._post_round(reviewed, ctx, step, emit, reviewer_provider, dev_provider, repo, pr_number)
        if not isinstance(posted, _Posted):
            return posted
        result = _pr()._settle_round(
            reviewed, posted, ctx, step, emit, state, pr_number, max_rounds, review_only, dev_provider
        )
        if result is not None:
            return result
    # unreachable (max_rounds >= 0 guarantees a return above)
    return {"ok": False, "summary": _pr().t("steps.pr_review.unexpected_flow")}
