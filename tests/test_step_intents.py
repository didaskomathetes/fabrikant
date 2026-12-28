"""Approval intents live in the step registry (issue #603).

Every built-in step type owns a builder there; texts come from the message
catalog (en + de). The pr_merge/pr_review builders name the resolved PR.
"""

import pytest

from fabrikant import config, i18n
from fabrikant.engine_intent import _step_intent
from fabrikant.steps import registry


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    """Assert the en catalog here; the suite-wide default language is de (conftest)."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")


def test_builtin_intents_cover_every_step_type():
    assert set(registry.BUILTIN_INTENTS) == set(config.STEP_TYPES)


@pytest.mark.parametrize("step_type", config.STEP_TYPES)
@pytest.mark.parametrize("lang", ["en", "de"])
def test_every_step_type_yields_nonempty_intent_in_both_languages(step_type, lang, monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    monkeypatch.delenv("FABRIKANT_AGENT_MODEL", raising=False)
    out = registry.intent_for({"type": step_type})
    assert out
    assert not out.startswith("intent."), f"{step_type} ({lang}): catalog key leaked: {out}"


def test_intent_catalog_keys_exist_in_both_languages_with_same_placeholders():
    import string

    def fields(text):
        return {f for _, f, _, _ in string.Formatter().parse(text) if f}

    from fabrikant.messages import de as de_messages
    from fabrikant.messages import en as en_messages

    en = {k: v for k, v in en_messages.MESSAGES.items() if k.startswith("intent.")}
    de = {k: v for k, v in de_messages.MESSAGES.items() if k.startswith("intent.")}
    assert en and set(en) == set(de)
    for key, text in en.items():
        assert fields(text) == fields(de[key]), key


# ---------------------------------------------------------------- pr_merge/pr_review


def test_pr_merge_intent_names_pr_number_base_and_method():
    step = {"type": "pr_merge", "repo": "didaskomathetes/fabrikant", "method": "squash", "base": "main"}
    assert _step_intent(step, {"pr_number": "582"}) == "Merge PR #582 into main (squash) — didaskomathetes/fabrikant"


def test_pr_merge_intent_resolves_pr_field_and_defaults():
    step = {"type": "pr_merge", "repo": "o/r", "pr": "{pr_number}"}
    assert _step_intent(step, {"pr_number": "582"}) == "Merge PR #582 into main (squash) — o/r"
    assert _step_intent({"type": "pr_merge", "repo": "o/r", "pr": "42"}) == "Merge PR #42 into main (squash) — o/r"


def test_pr_merge_intent_without_number_omits_it():
    step = {"type": "pr_merge", "repo": "o/r", "method": "merge", "base": "develop"}
    assert _step_intent(step) == "Merge pull request into develop (merge) — o/r"


def test_pr_merge_intent_german(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "de")
    step = {"type": "pr_merge", "repo": "o/r", "method": "squash"}
    assert _step_intent(step, {"pr_number": "582"}) == "PR #582 in main mergen (squash) — o/r"


def test_pr_review_intent_names_pr_number():
    assert _step_intent({"type": "pr_review", "repo": "o/r"}, {"pr_number": "7"}) == "PR review: PR #7 — o/r"
    assert _step_intent({"type": "pr_review", "repo": "o/r", "pr": "9"}) == "PR review: PR #9 — o/r"
    assert _step_intent({"type": "pr_review", "repo": "o/r"}) == "PR review: o/r"


def test_pr_intent_names_repo_and_base():
    assert _step_intent({"type": "pr", "repo": "o/r"}) == "Create PR: o/r (base main)"
    assert _step_intent({"type": "pr", "repo": "o/r", "base": "develop"}) == "Create PR: o/r (base develop)"


def test_pr_intent_ignores_run_ctx_base():
    """_step_pr reads only step['base'] (default main); run_ctx['base'] never applies."""
    assert _step_intent({"type": "pr", "repo": "o/r"}, {"base": "develop"}) == "Create PR: o/r (base main)"
    # ... unless the step itself names the variable as its base.
    assert (
        _step_intent({"type": "pr", "repo": "o/r", "base": "{base}"}, {"base": "develop"})
        == "Create PR: o/r (base develop)"
    )


def test_pr_merge_intent_keeps_run_ctx_base_fallback():
    """pr_merge has no base field of its own, so the run_ctx fallback stays."""
    assert (
        _step_intent({"type": "pr_merge", "repo": "o/r"}, {"base": "develop"})
        == "Merge pull request into develop (squash) — o/r"
    )


def test_pr_number_resolution_mirrors_step_pr_merge():
    """A non-empty non-digit `pr` (incl. '#582') must not fall back to pr_number:
    _step_pr_merge/_step_pr_review fail on it, so the intent omits the number."""
    assert (
        _step_intent({"type": "pr_merge", "repo": "o/r", "pr": "abc"}, {"pr_number": "582"})
        == "Merge pull request into main (squash) — o/r"
    )
    assert (
        _step_intent({"type": "pr_merge", "repo": "o/r", "pr": "#582"}, {"pr_number": "582"})
        == "Merge pull request into main (squash) — o/r"
    )
    assert _step_intent({"type": "pr_review", "repo": "o/r", "pr": "abc"}, {"pr_number": "7"}) == "PR review: o/r"
    assert _step_intent({"type": "pr_review", "repo": "o/r", "pr": "#7"}) == "PR review: o/r"


# ---------------------------------------------------------------- other builders


def test_simple_builders():
    assert _step_intent({"type": "llm"}) == "LLM call"
    assert _step_intent({"type": "review"}) == "Cross-model review"
    assert _step_intent({"type": "verify"}) == "Verification checks"
    assert _step_intent({"type": "notify"}) == "Notification"
    assert _step_intent({"type": "http", "method": "POST", "url": "https://x.test"}) == "HTTP POST https://x.test"
    assert _step_intent({"type": "state", "action": "set", "key": "k"}) == "State set k"
    assert _step_intent({"type": "escalation"}) == "Escalation to a human (ADR 0059): wait, then resume"
    assert _step_intent({"type": "human_gate"}) == i18n.t("engine.criticality_check_human_approval_if")


def test_report_intent_default_and_target():
    assert _step_intent({"type": "report"}) == "Report: (log only)"
    assert _step_intent({"type": "report", "write": "file.md"}) == "Report: file.md"


def test_alert_route_intent():
    assert _step_intent({"type": "alert_route", "routes": {"bug": "hotfix"}}) == "Route alert by category"
    step = {"type": "alert_route", "fallback": "triage"}
    assert _step_intent(step) == "Route alert (fallback loop: triage)"


def test_git_intent_noop(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    assert _step_intent({"type": "git"}) == "Git: no-op"
    assert _step_intent({"type": "git", "commit": True, "push": True}) == "Git: commit, push"


def test_engine_intent_compat_wrappers():
    """engine_intent keeps its re-exported helpers (_as_list, _issue_intent)."""
    from fabrikant.engine_intent import _as_list, _issue_intent

    assert _as_list(None) == [] and _as_list("") == [] and _as_list("x") == ["x"] and _as_list(["a"]) == ["a"]
    assert _issue_intent({"type": "issue", "action": "label", "number": "5", "labels": ["bug"]}) == "Issue #5: +bug"


def test_agent_intent_unset_backend(monkeypatch):
    monkeypatch.delenv("FABRIKANT_AGENT_MODEL", raising=False)
    assert _step_intent({"type": "agent"}) == "Agent backend: (unset)"


def test_unknown_type_default_intent():
    assert _step_intent({"type": "teleport"}) == "Step type: teleport"
    assert _step_intent({}) == "Step type: None"


# ---------------------------------------------------------------- plugin intents


def test_plugin_intent_and_default():
    handler = lambda ctx, step, emit: {"ok": True, "summary": "x"}  # noqa: E731
    registry.register_step("intentprobe", handler, intent=lambda step, ctx=None: f"probing {step.get('name')}")
    registry.register_step("intentplain", handler)
    try:
        assert registry.intent_for({"type": "intentprobe", "name": "n"}) == "probing n"
        assert registry.intent_for({"type": "intentplain"}) == "Step type: intentplain"
    finally:
        registry.unregister_step("intentprobe")
        registry.unregister_step("intentplain")
