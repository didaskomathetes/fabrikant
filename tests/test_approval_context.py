"""Tests: approval context (what/why/issue/permissions) + richer failure logs.

Covers the helpers in engine.py (_issue_link, _format_permissions, _step_intent,
_approval_context, _emit_approval), the engine wiring (record['approval'] + log)
and the chat rendering (_approval_detail).
"""

from __future__ import annotations

import json
import os
import urllib.request

import pytest
from helpers import approve_gate, gate_context, stored_run

from fabrikant import llm
from fabrikant.chat import _approval_detail
from fabrikant.engine import (
    _approval_context,
    _format_permissions,
    _issue_link,
    _pr_link,
    _step_intent,
    run_loop,
)
from fabrikant.i18n import t
from fabrikant.runmodel import MAX_CREATED_ISSUES

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


def _write_spec(projects_dir, tmp_path, name, *, tier=None, github=None, steps_yaml):
    """Spec with optional tier + GitHub repo and free-form steps YAML."""
    root = tmp_path / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    body = "\n".join("    " + ln for ln in steps_yaml.strip().splitlines())
    lines = [f"name: {name}", f"root: {root}"]
    if github:
        lines.append(f"github: {github}")  # project level (not in the loop)
    lines += ["loops:", "  s:"]
    if tier is not None:
        lines.append(f"    tier: {tier}")
    lines.append("    steps:")
    lines.append(body)
    (projects_dir / f"{name}.fabrikant.yaml").write_text("\n".join(lines) + "\n")
    return root


def _log_text(runs_dir, project, run_id):
    f = runs_dir / project / f"{run_id}.log"
    return f.read_text() if f.is_file() else ""


# ---------------------------------------------------------------- _issue_link
def test_issue_link_on_issue_with_repo():
    spec = {"github": "owner/repo"}
    assert _issue_link(spec, "on_issue:#42") == "https://github.com/owner/repo/issues/42"


def test_issue_link_without_repo_is_empty():
    assert _issue_link({}, "on_issue:#42") == ""


def test_issue_link_non_issue_trigger_is_empty():
    assert _issue_link({"github": "owner/repo"}, "cron") == ""
    assert _issue_link({"github": "owner/repo"}, "manual") == ""


def test_issue_link_empty_trigger_is_empty():
    assert _issue_link({"github": "owner/repo"}, "") == ""


# ---------------------------------------------------------------- _pr_link
def test_pr_link_prefers_pr_url_var():
    assert _pr_link({"github": "o/r"}, "on_pr:#5", {"pr_url": "https://x/pull/5"}) == "https://x/pull/5"


def test_pr_link_from_on_pr_trigger_with_and_without_sha():
    spec = {"github": "o/r"}
    assert _pr_link(spec, "on_pr:#295", None) == "https://github.com/o/r/pull/295"
    assert _pr_link(spec, "on_pr:#295@abc123", {}) == "https://github.com/o/r/pull/295"


def test_pr_link_empty_without_pr_context():
    assert _pr_link({"github": "o/r"}, "on_issue:#7", {}) == ""
    assert _pr_link({}, "on_pr:#7", {}) == ""


# ---------------------------------------------------------------- _format_permissions
def test_format_permissions_dicts():
    perms: list[dict | str] = [
        {"permission": "edit", "pattern": "*", "action": "allow"},
        {"permission": "bash", "pattern": "*", "action": "allow"},
    ]
    assert _format_permissions(perms) == ["edit * → allow", "bash * → allow"]


def test_format_permissions_empty():
    assert _format_permissions(None) == []
    assert _format_permissions([]) == []


def test_format_permissions_non_dict_items():
    assert _format_permissions(["edit *"]) == ["edit *"]


# ---------------------------------------------------------------- _step_intent
def test_step_intent_shell():
    assert _step_intent({"type": "shell", "cmd": "make\n  deploy"}) == "Shell-Befehl: make deploy"


def test_step_intent_agent():
    out = _step_intent({"type": "agent", "backend": "opencode", "model": "anthropic/claude"})
    assert "Agent-Backend: opencode" in out
    assert "anthropic/claude" in out


def test_step_intent_git():
    assert (
        _step_intent({"type": "git", "fetch": True, "branch": "main", "push": True}) == "Git: fetch, Zweig main, push"
    )


def test_step_intent_pr():
    assert _step_intent({"type": "pr", "repo": "owner/repo", "base": "main"}) == "PR anlegen: owner/repo (Basis main)"


def test_step_intent_unknown_type():
    assert _step_intent({"type": "teleport"}) == "Schritttyp: teleport"


def test_step_intent_shell_substitutes_run_vars():
    step = {"type": "shell", "cmd": 'gh issue edit {issue_number} --repo o/r --add-label "{label}"'}
    out = _step_intent(step, {"issue_number": "42", "label": "needs approval"})
    assert out == 'Shell-Befehl: gh issue edit 42 --repo o/r --add-label "needs approval"'


def test_step_intent_unknown_vars_stay_unsubstituted():
    step = {"type": "shell", "cmd": "echo {issue_number} {unknown_var}"}
    out = _step_intent(step, {"issue_number": "7"})
    assert out == "Shell-Befehl: echo 7 {unknown_var}"


def test_step_intent_git_substitutes_branch():
    step = {"type": "git", "branch": "fabrikant/auto/{issue_number}"}
    assert _step_intent(step, {"issue_number": "9"}) == "Git: Zweig fabrikant/auto/9"


def test_step_intent_issue_label_shows_number_and_diff():
    step = {
        "type": "issue",
        "action": "label",
        "repo": "o/r",
        "number": "{issue_number}",
        "remove_labels": ["needs approval"],
        "labels": ["ready for development"],
    }
    assert _step_intent(step, {"issue_number": "281"}) == "Issue #281: +ready for development −needs approval"


def test_step_intent_issue_label_scalar_and_empty():
    assert _step_intent({"type": "issue", "action": "label", "number": "5", "labels": "bug"}) == "Issue #5: +bug"
    assert _step_intent({"type": "issue", "action": "label", "number": "5"}) == "Issue #5: Beschriftungen unverändert"


def test_step_intent_issue_other_action():
    assert _step_intent({"type": "issue", "action": "close", "number": "7"}) == "Issue #7: close"
    assert _step_intent({"type": "issue", "action": "create", "repo": "o/r"}) == "Issue o/r: create"


# ---------------------------------------------------------------- _approval_context
def test_approval_context_step_with_permissions():
    step = {
        "name": "deploy",
        "type": "agent",
        "backend": "opencode",
        "permissions": [{"permission": "edit", "pattern": "*", "action": "allow"}],
    }
    ctx = _approval_context({"github": "o/r"}, "on_issue:#7", reason="step", step=step)
    assert ctx.reason == "step"
    assert ctx.step == "deploy"
    assert ctx.what.startswith("Agent-Backend")
    assert ctx.permissions == ["edit * → allow"]
    assert ctx.issue == "https://github.com/o/r/issues/7"


def test_approval_context_on_pr_shows_pr_link_and_title():
    """on_pr run: approver sees WHICH PR (title + link) is being approved."""
    step = {"name": "approve", "type": "shell", "cmd": "echo ok", "approval": True}
    run_ctx = {"pr_title": "ADR-Amendment: Retry", "pr_url": "https://github.com/o/r/pull/295"}
    ctx = _approval_context({"github": "o/r"}, "on_pr:#295", reason="step", step=step, run_ctx=run_ctx)
    assert (ctx.pr, ctx.pr_title) == ("https://github.com/o/r/pull/295", "ADR-Amendment: Retry")
    assert "pr: ADR-Amendment: Retry — https://github.com/o/r/pull/295" in ctx.lines()


def test_pr_link_from_manual_pr_number_and_project_repo():
    assert _pr_link({"github": "o/r"}, "manual", {"pr_number": "7"}) == "https://github.com/o/r/pull/7"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/o/r/pull/42", "42"),
        ("https://github.com/o/r/pull/42/files#diff", "42"),
        ("https://gitlab.example/o/r/-/merge_requests/7", "7"),
        ("https://github.com/o/r/issues/42", ""),
        ("", ""),
    ],
)
def test_pr_number_from_url(url, expected):
    from fabrikant.engine_intent import _pr_number_from_url

    assert _pr_number_from_url(url) == expected


def test_approval_context_manual_pr_number_records_the_head():
    run_ctx = {"pr_number": "7", "pr_head_sha": "a" * 40}
    ctx = _approval_context({"github": "o/r"}, "manual", reason="step", run_ctx=run_ctx)
    assert ctx.pr == "https://github.com/o/r/pull/7"
    assert ctx.head_sha == "a" * 40


def test_approval_context_without_pr_ignores_stray_pr_title():
    ctx = _approval_context({}, "manual", reason="tier", tier=1, run_ctx={"pr_title": "t"})
    assert "pr" not in ctx.to_dict()
    assert "pr_title" not in ctx.to_dict()


def test_approval_context_tier():
    ctx = _approval_context({}, "manual", reason="tier", tier=3)
    assert ctx.reason == "tier"
    assert ctx.tier == 3
    assert "Tier 3" in ctx.what
    assert "issue" not in ctx.to_dict()


def test_approval_context_tier_lists_created_issues():
    """The sign-off shows what the run produced: the issues it created (gate `what`)."""
    ctx = _approval_context({}, "manual", reason="tier", tier=2, run_ctx={"created_issues": "#506\n#507\n"})
    assert t("approval.created_issues", issues="#506, #507") in ctx.what


def test_approval_context_tier_marks_created_issues_overflow():
    """The gate lists at most MAX_CREATED_ISSUES and says so — a cut list must not look complete."""
    refs = [f"#{i}" for i in range(1, MAX_CREATED_ISSUES + 4)]  # three past the cap
    ctx = _approval_context({}, "manual", reason="tier", tier=2, run_ctx={"created_issues": "\n".join(refs)})
    shown = t("approval.created_issues", issues=", ".join(refs[:MAX_CREATED_ISSUES]))
    assert f"{shown} {t('approval.created_issues_more', n=3)}" in ctx.what
    assert f"#{MAX_CREATED_ISSUES + 1}" not in ctx.what


def test_approval_context_step_gate_does_not_list_created_issues():
    """A step gate describes what the step will do — the produced-issues list belongs to the tier sign-off."""
    step = {"name": "apply-label", "type": "shell", "cmd": "gh issue edit 1", "approval": True}
    ctx = _approval_context({}, "manual", reason="step", step=step, run_ctx={"created_issues": "#506"})
    # Not the English word "created": the suite runs de, where the label reads "erstellte Issues" — assert
    # on the rendered label of the active language and on the reference itself, so a listing step gate fails.
    assert t("approval.created_issues", issues="#506") not in ctx.what
    assert "#506" not in ctx.what


def test_approval_context_no_issue_when_not_triggered_by_issue():
    ctx = _approval_context({"github": "o/r"}, "manual", reason="step", step={"name": "s", "type": "shell", "cmd": "x"})
    assert "issue" not in ctx.to_dict()


def test_approval_context_substitutes_run_vars_in_what():
    step = {"name": "apply-label", "type": "shell", "cmd": 'gh issue edit {issue_number} --add-label "{label}"'}
    ctx = _approval_context(
        {"github": "o/r"},
        "on_issue:#42",
        reason="step",
        step=step,
        run_ctx={"issue_number": "42", "label": "needs approval"},
    )
    assert ctx.what == 'Shell-Befehl: gh issue edit 42 --add-label "needs approval"'


def test_approval_context_reason_from_run_vars():
    """approval_reason (template) → 'why' with resolved LLM reasoning."""
    step = {"name": "promote", "type": "issue", "action": "label", "number": "5", "approval_reason": "{reasoning}"}
    ctx = _approval_context({}, "manual", reason="step", step=step, run_ctx={"reasoning": "Needs a new ADR"})
    assert ctx.why == "Needs a new ADR"
    assert ctx.lines()[0] == "warum: Needs a new ADR"


def test_approval_context_reason_missing_var_is_omitted():
    """If the referenced variable is missing, no raw '{reasoning}' appears."""
    step = {"name": "promote", "type": "shell", "cmd": "x", "approval_reason": "Reason: {reasoning}"}
    ctx = _approval_context({}, "manual", reason="step", step=step, run_ctx={})
    assert ctx.why == ""
    assert "why" not in ctx.to_dict()


def test_approval_context_reason_static_text_and_non_string():
    step: dict[str, object] = {"name": "s", "type": "shell", "cmd": "x", "approval_reason": "  irreversible  "}
    assert _approval_context({}, "manual", reason="step", step=step).why == "irreversible"
    step["approval_reason"] = ["not", "a string"]
    assert _approval_context({}, "manual", reason="step", step=step).why == ""


# ---------------------------------------------------------------- Engine wiring
def test_run_loop_step_approval_records_context(runs_dir, projects_dir, tmp_path):
    _write_spec(
        projects_dir,
        tmp_path,
        "appr_step",
        github="o/r",
        steps_yaml=(
            "- name: ok\n  type: shell\n  cmd: echo hi\n- name: gated\n  type: shell\n  cmd: echo x\n  approval: true\n"
        ),
    )
    rec = run_loop("appr_step", "s", trigger="on_issue:#99")
    assert rec["status"] == "needs_approval"
    appr = gate_context(rec)  # the run's approval record, or its step_run request's subject (ADR 0078)
    assert appr["reason"] == "step"
    assert appr["step"] == "gated"
    assert appr["what"] == "Shell-Befehl: echo x"
    assert appr["issue"] == "https://github.com/o/r/issues/99"
    # context also in the log (not only in the record)
    log = _log_text(runs_dir, "appr_step", rec["id"])
    assert "was: Shell-Befehl: echo x" in log
    assert "issue: https://github.com/o/r/issues/99" in log


def test_run_loop_step_approval_substitutes_run_vars(runs_dir, projects_dir, tmp_path):
    """The approver sees the resolved command, not the {placeholder} template."""
    _write_spec(
        projects_dir,
        tmp_path,
        "appr_vars",
        github="o/r",
        steps_yaml=(
            "- name: ok\n  type: shell\n  cmd: echo hi\n"
            "- name: gated\n  type: shell\n  cmd: 'gh issue edit {issue_number} --add-label \"{label}\"'\n  approval: true\n"
        ),
    )
    rec = run_loop(
        "appr_vars", "s", trigger="on_issue:#42", initial_vars={"issue_number": "42", "label": "needs approval"}
    )
    assert rec["status"] == "needs_approval"
    assert gate_context(rec)["what"] == 'Shell-Befehl: gh issue edit 42 --add-label "needs approval"'
    log = _log_text(runs_dir, "appr_vars", rec["id"])
    assert 'was: Shell-Befehl: gh issue edit 42 --add-label "needs approval"' in log


def test_run_loop_resume_restores_vars(runs_dir, projects_dir, tmp_path):
    """After approval, {variables} are restored from the record.

    Regression: the triage apply-label step ran `gh issue edit {issue_number}`
    with the LITERAL placeholder because the in-memory ctx (issue_number, label)
    was lost during the approval pause and resume built a fresh ctx."""
    _write_spec(
        projects_dir,
        tmp_path,
        "appr_resume",
        steps_yaml=(
            "- name: ok\n  type: shell\n  cmd: echo hi\n"
            "- name: gated\n  type: shell\n  cmd: 'echo {issue_number} {label}'\n  approval: true\n"
        ),
    )
    rec = run_loop(
        "appr_resume",
        "s",
        trigger="on_issue:#42",
        initial_vars={"issue_number": "42", "label": "needs approval"},
    )
    assert rec["status"] == "needs_approval"
    # variables survive the JSON roundtrip (resume re-reads the record)
    from fabrikant import get_run

    reloaded = get_run(rec["id"], "appr_resume")
    assert reloaded["vars"]["issue_number"] == "42"
    assert reloaded["vars"]["label"] == "needs approval"
    # Resume: the paused step runs with the resolved variables
    approve_gate("appr_resume", rec["id"])
    rec2 = run_loop("appr_resume", "s", resume_id=rec["id"])
    assert rec2["status"] == "pass"
    gated = next(s for s in rec2["steps"] if s["name"] == "gated")
    assert gated["status"] == "pass"
    assert gated["summary"] == "42 needs approval"


def test_run_loop_resume_restores_llm_injected_vars(runs_dir, projects_dir, tmp_path, monkeypatch):
    """Triage regression: LLM-injected variables (label) survive the approval pause.

    Exact bug: classify (llm) injects `label`, apply-label (approval) pauses,
    resume ran `gh issue edit {issue_number}` with literal placeholders."""
    for k in list(os.environ):
        if k.startswith("FABRIKANT_LLM"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(llm, "_ACTIVE_FILE", tmp_path / "active_llm")
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "dummy")
    monkeypatch.setenv("FABRIKANT_LLM_DUMMY_URL", "http://127.0.0.1:1/v1/chat/completions")
    monkeypatch.setenv("FABRIKANT_LLM_DUMMY_MODEL", "test-model")
    llm.reset_cache()
    llm.set_active("dummy")

    payload = {
        "choices": [{"message": {"content": '{"label": "ready to develop", "reasoning": "ok"}'}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }

    class _R:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(payload).encode()

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: _R())

    _write_spec(
        projects_dir,
        tmp_path,
        "triage_resume",
        steps_yaml=(
            "- name: classify\n  type: llm\n  prompt: 'x'\n"
            "  schema:\n    label: string\n    reasoning: string\n"
            "- name: apply-label\n  type: shell\n  cmd: 'echo {issue_number} {label}'\n  approval: true\n"
        ),
    )
    rec = run_loop("triage_resume", "s", trigger="on_issue:#62", initial_vars={"issue_number": "62"})
    assert rec["status"] == "needs_approval"
    # Both sources (trigger vars + LLM output) are persisted in the record
    assert rec["vars"]["issue_number"] == "62"
    assert rec["vars"]["label"] == "ready to develop"
    approve_gate("triage_resume", rec["id"])
    rec2 = run_loop("triage_resume", "s", resume_id=rec["id"])
    assert rec2["status"] == "pass"
    gated = next(s for s in rec2["steps"] if s["name"] == "apply-label")
    assert gated["status"] == "pass"
    assert gated["summary"] == "62 ready to develop"
    llm.reset_cache()


def test_run_loop_tier_gate_records_context(runs_dir, projects_dir, tmp_path):
    _write_spec(
        projects_dir,
        tmp_path,
        "appr_tier",
        tier=2,
        github="o/r",
        steps_yaml="- name: ok\n  type: shell\n  cmd: echo hi\n",
    )
    rec = run_loop("appr_tier", "s", trigger="on_issue:#5")
    assert rec["status"] == "needs_approval"
    appr = gate_context(rec)
    assert appr["reason"] == "tier"
    assert appr["tier"] == 2
    assert appr["issue"] == "https://github.com/o/r/issues/5"
    log = _log_text(runs_dir, "appr_tier", rec["id"])
    assert "tier: 2" in log


def test_run_loop_tier1_no_approval_context(runs_dir, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, "appr_t1", tier=1, steps_yaml="- name: ok\n  type: shell\n  cmd: echo hi\n")
    rec = run_loop("appr_t1", "s")
    assert rec["status"] == "pass"
    assert "approval" not in rec


# ---------------------------------------------------------------- Failure-Logs
def test_failure_log_includes_summary_and_output_tail(runs_dir, projects_dir, tmp_path):
    _write_spec(
        projects_dir,
        tmp_path,
        "fail_detail",
        steps_yaml="- name: boom\n  type: shell\n  cmd: 'echo out1; echo out2; echo out3 >&2; exit 1'\n",
    )
    rec = run_loop("fail_detail", "s")
    assert rec["status"] == "fail"
    log = _log_text(runs_dir, "fail_detail", rec["id"])
    # exit code + summary line
    assert "boom failed (exit 1)" in log
    # output tail (last lines) lands in the log
    assert "out3" in log


def test_failure_log_keeps_crash_before_noisy_tail(runs_dir, projects_dir, tmp_path):
    """The cause 300 lines before the end survives in the log; the cut is stated."""
    cmd = "seq 1 300; echo 'Fatal Python error: Segmentation fault'; seq 1 300; exit 1"
    _write_spec(projects_dir, tmp_path, "fail_excerpt", steps_yaml=f'- name: boom\n  type: shell\n  cmd: "{cmd}"\n')
    rec = run_loop("fail_excerpt", "s")
    log = _log_text(runs_dir, "fail_excerpt", rec["id"])
    assert "Fatal Python error: Segmentation fault" in log
    assert "[Auszug: " in log and "voller Output im Run-Record]" in log


def test_timeout_log_includes_timeout_value(runs_dir, projects_dir, tmp_path):
    _write_spec(
        projects_dir,
        tmp_path,
        "to_detail",
        steps_yaml="- name: slow\n  type: shell\n  cmd: 'sleep 5'\n  timeout: 1\n",
    )
    rec = run_loop("to_detail", "s")
    assert rec["status"] == "fail"
    log = _log_text(runs_dir, "to_detail", rec["id"])
    assert t("engine.step_timeout", sname="slow", timeout=1) in log


def test_exception_log_includes_traceback(runs_dir, projects_dir, tmp_path):
    # pr step without repo → ValueError → exception path with traceback
    _write_spec(
        projects_dir,
        tmp_path,
        "exc_detail",
        steps_yaml="- name: badpr\n  type: pr\n  base: main\n",
    )
    rec = run_loop("exc_detail", "s")
    assert rec["status"] == "error"
    log = _log_text(runs_dir, "exc_detail", rec["id"])
    assert "badpr Fehler:" in log
    assert "Traceback" in log


# ---------------------------------------------------------------- Chat rendering
def test_approval_detail_renders_lines():
    ctx = {
        "what": "Shell-Befehl: make deploy",
        "permissions": ["edit * → allow"],
        "issue": "https://github.com/o/r/issues/1",
        "tier": 2,
    }
    out = _approval_detail(ctx)
    assert "was: Shell-Befehl: make deploy" in out
    assert "rechte: edit * → allow" in out
    assert "issue: https://github.com/o/r/issues/1" in out
    assert "tier: 2" in out


def test_run_loop_approval_reason_in_record_and_log(runs_dir, projects_dir, tmp_path):
    """approval_reason lands as 'why' in the record and under the German 'why' label in the log."""
    _write_spec(
        projects_dir,
        tmp_path,
        "appr_why",
        steps_yaml=(
            "- name: gated\n  type: shell\n  cmd: echo x\n"
            "  approval_when: {label: needs approval}\n  approval_reason: '{reasoning}'\n"
        ),
    )
    rec = run_loop("appr_why", "s", initial_vars={"label": "needs approval", "reasoning": "changes ADR 0017"})
    assert rec["status"] == "needs_approval"
    assert gate_context(rec)["why"] == "changes ADR 0017"
    assert gate_context(rec)["condition"] == "label = needs approval"
    assert "warum: changes ADR 0017" in _log_text(runs_dir, "appr_why", rec["id"])


def test_approval_detail_shows_condition_first():
    out = _approval_detail({"condition": "label = needs approval", "what": "Issue #1: +x"})
    assert out.index("bedingung: label = needs approval") < out.index("was: Issue #1: +x")


def test_approval_detail_shows_why_before_what():
    out = _approval_detail({"condition": "label = needs approval", "why": "new ADR", "what": "Issue #1: +x"})
    assert out.index("bedingung:") < out.index("warum: new ADR") < out.index("was:")


def test_approval_detail_empty():
    assert _approval_detail({}) == ""
    assert _approval_detail(None) == ""


def test_approval_detail_persisted_in_record_json(runs_dir, projects_dir, tmp_path):
    """The context survives the JSON roundtrip (record is re-read)."""
    _write_spec(
        projects_dir,
        tmp_path,
        "appr_json",
        github="o/r",
        steps_yaml="- name: g\n  type: shell\n  cmd: echo x\n  approval: true\n",
    )
    rec = run_loop("appr_json", "s", trigger="on_issue:#3")
    from fabrikant import get_run

    reloaded = get_run(rec["id"], "appr_json")
    assert gate_context(reloaded)["issue"] == "https://github.com/o/r/issues/3"
    assert stored_run(rec["id"], "appr_json")["approval"]["step"] == "g"


# ---------------------------------------------------------------- Migration PR #302
def test_resume_old_two_step_pause_against_new_gated_merge_step(runs_dir, projects_dir, tmp_path):
    """Issue #354 scenario under the per-run spec snapshot (ADR 0075 stage 2): a run paused at the old
    ``approve``-step resumes with the snapshot stored at its start — the meanwhile-changed spec (whose
    single step is the newly gated merge step) never applies, so after the approval the merge runs
    exactly once and there is no second gate. A run started before snapshots existed has none stored
    and falls back to the current spec (the original #354 migration path)."""
    old = "- {name: approve, type: shell, cmd: 'echo ok', approval: true}\n- {name: merge, type: shell, cmd: 'echo m >> merged'}"
    root = _write_spec(projects_dir, tmp_path, "mig", steps_yaml=old)
    rec = run_loop("mig", "s")
    assert rec["status"] == "needs_approval"
    assert rec["waiting_step"] == "approve"
    assert [s["name"] for s in rec["steps"]] == ["approve"]

    new = "- {name: merge-adr-pr, type: shell, cmd: 'echo m >> merged', approval: true}"
    _write_spec(projects_dir, tmp_path, "mig", steps_yaml=new)
    approve_gate("mig", rec["id"])
    rec2 = run_loop("mig", "s", resume_id=rec["id"])
    assert rec2["status"] == "pass"
    assert (root / "merged").read_text() == "m\n"  # merge exactly once, no second pause
    assert [(s["name"], s["status"]) for s in rec2["steps"]] == [("approve", "pass"), ("merge", "pass")]


def test_step_failure_reaches_the_alert_tail_and_live_view(runs_dir, projects_dir, tmp_path, monkeypatch):
    """A failed step is a warning event of the run's stream (ADR 0091): the alert tail and live view see it."""
    from fabrikant import observability_live as live

    tail, view = live.AlertTailSink(), live.LiveRunView()
    monkeypatch.setattr(live, "ALERT_TAIL", tail)
    monkeypatch.setattr(live, "LIVE_RUN_VIEW", view)
    _write_spec(projects_dir, tmp_path, "fail_alert", steps_yaml="- name: boom\n  type: shell\n  cmd: 'exit 1'\n")
    rec = run_loop("fail_alert", "s")
    alerts = [a for a in tail.tail() if a["run_id"] == rec["id"]]
    assert any("boom" in a["message"] and a["level"] == "warning" for a in alerts)
    assert any("boom" in e["message"] for e in view.events(rec["id"]))
