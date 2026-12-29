"""Step: human_gate (ADR 0010) — criticality check, pause when critical, fail-closed."""

from __future__ import annotations

import pytest

from fabrikant import gitops
from fabrikant.approval import ApprovalRequest
from fabrikant.decisions import step_run
from fabrikant.decisions.model import DecisionRequest
from fabrikant.steps import human_gate

FILES_ADR = [{"filename": "docs/adr/0001-x.md", "additions": 1, "deletions": 1, "patch": "+x"}]
FILES_SMALL = [{"filename": "src/a.py", "additions": 5, "deletions": 2, "patch": "+x"}]
FILES_KEYWORD = [{"filename": "src/db.py", "additions": 10, "deletions": 0, "patch": "+ DROP TABLE users"}]


def _ctx():
    return {"project": "p", "loop": "l", "run_id": "r1", "workdir": "/tmp", "pr_number": "7"}


def _patch(monkeypatch, files, llm=None, llm_ok=True):
    """Fake the GitHub API + LLM. llm=None → no LLM call should happen."""
    calls = {"api": [], "llm": 0}
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")

    def _api(method, url, token, payload=None, accept=None):
        calls["api"].append(url)
        return files

    monkeypatch.setattr(gitops, "_gh_api", _api)

    def _llm(ctx, step, emit):
        calls["llm"] += 1
        calls["llm_step"] = step
        if llm is None and llm_ok:
            raise AssertionError("LLM call without a configured result (expected llm: false)")
        if not llm_ok:
            return {"ok": False, "summary": "provider down", "output": "garbage"}
        if llm.get("gate_critical"):
            ctx["gate_critical"] = True
            ctx["gate_reason"] = llm.get("gate_reason", "critical")
        return {"ok": True, "summary": "ok", "usage": {"total_tokens": 1}}

    monkeypatch.setattr(human_gate, "_step_llm", _llm)
    return calls


def test_adr_path_triggers_pause(monkeypatch):
    calls = _patch(monkeypatch, FILES_ADR, llm={"gate_critical": False})
    ctx = _ctx()
    res = human_gate._step_human_gate(ctx, {"repo": "o/r"}, lambda m: None)
    assert res["needs_approval"] is True
    assert "ADR" in res["approval"]["what"]
    assert ctx["human_gate_passed"] == "true"  # flag persistable for resume
    assert calls["llm"] == 0  # heuristic suffices — no LLM call


def test_diff_size_triggers_pause(monkeypatch):
    files = [{"filename": f"f{i}.py", "additions": 1, "deletions": 0, "patch": "+x"} for i in range(50)]
    _patch(monkeypatch, files, llm={"gate_critical": False})
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r"}, lambda m: None)
    assert res["needs_approval"] is True
    assert "Dateien" in res["approval"]["what"]


def test_diff_lines_triggers_pause(monkeypatch):
    files = [{"filename": "big.py", "additions": 2000, "deletions": 0, "patch": "+x"}]
    _patch(monkeypatch, files, llm={"gate_critical": False})
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r"}, lambda m: None)
    assert res["needs_approval"] is True
    assert "Zeilen" in res["approval"]["what"]


def test_keyword_triggers_pause(monkeypatch):
    _patch(monkeypatch, FILES_KEYWORD, llm={"gate_critical": False})
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r"}, lambda m: None)
    assert res["needs_approval"] is True
    assert "Keyword" in res["approval"]["what"]


def test_llm_critical_triggers_pause(monkeypatch):
    calls = _patch(monkeypatch, FILES_SMALL, llm={"gate_critical": True, "gate_reason": "Architecture change"})
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r"}, lambda m: None)
    assert res["needs_approval"] is True
    assert "Architecture change" in res["approval"]["what"]
    assert calls["llm"] == 1


@pytest.mark.parametrize(("lang", "reason"), [("en", "LLM: critical"), ("de", "LLM: kritisch")])
def test_llm_critical_default_reason_is_localized(monkeypatch, lang, reason):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    _patch(monkeypatch, FILES_SMALL, llm={"gate_critical": True, "gate_reason": ""})
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r"}, lambda m: None)
    assert res["needs_approval"] is True
    assert reason in res["approval"]["what"]


@pytest.mark.parametrize(
    ("lang", "prefix", "summary"),
    [
        ("en", "  ⚠ critical: ", "human_gate: PR #7 critical — pause"),
        ("de", "  ⚠ kritisch: ", "human_gate: PR #7 kritisch — Pause"),
    ],
)
def test_critical_pause_messages_are_localized(monkeypatch, lang, prefix, summary):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    _patch(monkeypatch, FILES_ADR, llm={"gate_critical": False})
    emits: list[str] = []
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r"}, emits.append)
    assert res["summary"] == summary
    assert len(emits) == 1 and emits[0].startswith(prefix)


def test_not_critical_passes(monkeypatch):
    calls = _patch(monkeypatch, FILES_SMALL, llm={"gate_critical": False, "gate_reason": "ok"})
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r"}, lambda m: None)
    assert res["ok"] is True
    assert res.get("needs_approval") is None
    assert "nicht kritisch" in res["summary"]
    assert calls["llm"] == 1


@pytest.mark.parametrize(
    ("lang", "what", "prefix", "summary"),
    [
        ("en", "This loop always asks for human approval", "  ⚠ approval: ", "human_gate: PR #7 always asks — pause"),
        (
            "de",
            "Dieser Loop fragt immer nach menschlicher Freigabe",
            "  ⚠ Freigabe: ",
            "human_gate: PR #7 fragt immer — Pause",
        ),
    ],
)
def test_always_pauses_when_not_critical(monkeypatch, lang, what, prefix, summary):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    calls = _patch(monkeypatch, FILES_SMALL, llm={"gate_critical": False, "gate_reason": "ok"})
    ctx = _ctx()
    emits: list[str] = []
    res = human_gate._step_human_gate(ctx, {"repo": "o/r", "always": True}, emits.append)
    assert res["ok"] is True and res["needs_approval"] is True
    assert res["approval"] == {"reason": "criticality", "what": what}
    assert res["summary"] == summary
    assert len(emits) == 1 and emits[0].startswith(prefix) and what in emits[0]
    assert ctx["human_gate_passed"] == "true"
    assert calls["llm"] == 1  # the check still runs as today


def test_always_non_critical_request_summary_is_not_labelled_critical(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    _patch(monkeypatch, FILES_SMALL, llm={"gate_critical": False, "gate_reason": "ok"})
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r", "always": True}, lambda m: None)
    approval = ApprovalRequest(reason=res["approval"]["reason"], step="gate", what=res["approval"]["what"])
    subject = step_run.subject_for(approval, run_id="r1", loop="hotfix", step_index=1)
    req = DecisionRequest(
        id="dr_" + "0" * 24,
        kind="step_run",
        source="run:r1",
        subject=subject,
        requested_by="run:r1",
        requested_at="2026-01-01T00:00:00Z",
        project="p",
        run_id="r1",
    )
    summary = step_run.StepRun().summary(req)
    assert summary == "hotfix · gate (human_gate) This loop always asks for human approval"
    assert "critical" not in summary.lower()


def test_always_critical_names_reasons_not_the_always_text(monkeypatch):
    _patch(monkeypatch, FILES_ADR, llm={"gate_critical": False})
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r", "always": True}, lambda m: None)
    assert res["needs_approval"] is True
    assert "ADR" in res["approval"]["what"]
    assert "always" not in res["approval"]["what"].lower()
    assert res["summary"].endswith(("critical — pause", "kritisch — Pause"))


def test_always_check_failure_still_fails(monkeypatch):
    _patch(monkeypatch, FILES_SMALL, llm=None, llm_ok=False)
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r", "always": True}, lambda m: None)
    assert res["ok"] is False
    assert "LLM check failed" in res["summary"] or "LLM-Prüfung fehlgeschlagen" in res["summary"]


@pytest.mark.parametrize(
    ("lang", "summary"),
    [
        ("en", "human_gate: LLM check failed (fail-closed): provider down"),
        ("de", "human_gate: LLM-Prüfung fehlgeschlagen (fail-closed): provider down"),
    ],
)
def test_llm_failure_fails_closed(monkeypatch, lang, summary):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    _patch(monkeypatch, FILES_SMALL, llm=None, llm_ok=False)
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r"}, lambda m: None)
    assert res["ok"] is False
    assert res["summary"] == summary
    assert res["output"] == "garbage"  # raw response for debugging in the run record


def test_llm_provider_and_budget_passthrough(monkeypatch):
    """provider/model/max_tokens/timeout from the step def land in the llm step;
    without them its default applies (no hard mini-budget)."""
    calls = _patch(monkeypatch, FILES_SMALL, llm={"gate_critical": False})
    step = {"repo": "o/r", "provider": "copilot", "model": "m", "max_tokens": 4000, "timeout": 60}
    human_gate._step_human_gate(_ctx(), step, lambda m: None)
    sent = calls["llm_step"]
    assert (sent["provider"], sent["model"], sent["max_tokens"], sent["timeout"]) == ("copilot", "m", 4000, 60)
    human_gate._step_human_gate(_ctx(), {"repo": "o/r"}, lambda m: None)
    assert not {"provider", "model", "max_tokens", "timeout"} & calls["llm_step"].keys()


def test_llm_disabled_skips_llm(monkeypatch):
    calls = _patch(monkeypatch, FILES_SMALL, llm=None)
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r", "llm": False}, lambda m: None)
    assert res["ok"] is True
    assert calls["llm"] == 0


def test_resume_after_approval_skips_check(monkeypatch):
    calls = _patch(monkeypatch, FILES_ADR, llm={"gate_critical": False})
    ctx = _ctx()
    ctx["human_gate_passed"] = "true"  # from record["vars"] after resume
    res = human_gate._step_human_gate(ctx, {"repo": "o/r"}, lambda m: None)
    assert res["ok"] is True
    assert "Resume" in res["summary"]
    assert calls["api"] == []  # no API call on resume


@pytest.mark.parametrize(
    ("lang", "summary"),
    [("en", "human_gate: granted (resume)"), ("de", "human_gate: freigegeben (Resume)")],
)
def test_resume_summary_is_localized(monkeypatch, lang, summary):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    ctx = _ctx()
    ctx["human_gate_passed"] = "true"
    res = human_gate._step_human_gate(ctx, {}, lambda m: None)
    assert res == {"ok": True, "summary": summary}


def test_custom_thresholds(monkeypatch):
    _patch(monkeypatch, FILES_SMALL, llm={"gate_critical": False})
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r", "max_lines": 3}, lambda m: None)
    assert res["needs_approval"] is True


def test_missing_repo_raises():
    with pytest.raises(ValueError, match="repo"):
        human_gate._step_human_gate(_ctx(), {}, lambda m: None)


def test_llm_check_preserves_copilot_structured_failure_class(monkeypatch, tmp_path):
    """The `human_gate` LLM check keeps the `environment` class of a Copilot quota failure."""
    import json

    from fabrikant import gitops, llm_cli
    from fabrikant.steps import llm as llm_step

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", lambda *a, **k: FILES_SMALL)
    stream = (
        "\n".join(
            [
                json.dumps({"type": "session.start", "data": {"sessionId": "s1"}}),
                json.dumps(
                    {
                        "type": "session.error",
                        "data": {"errorType": "quota", "message": "You have exceeded your monthly quota"},
                    }
                ),
                json.dumps({"type": "result", "exitCode": 1, "usage": {}}),
            ]
        )
        + "\n"
    )

    def fake_run(backend, prompt, workdir, timeout, cancel_event):
        return backend._parse(stream, "copilot exited with code 1", 1)

    monkeypatch.setattr(llm_cli, "_run", fake_run)
    monkeypatch.setattr(llm_cli, "_WORKDIR", tmp_path / "llm-cli")
    monkeypatch.setattr(
        llm_step,
        "_resolve_provider",
        lambda step: {"name": "copilot", "url": "", "cli": "copilot", "model": "m", "key": ""},
    )
    res = human_gate._step_human_gate(_ctx(), {"repo": "o/r"}, lambda m: None)
    assert res["ok"] is False
    assert res["failure_kind"] == "environment"
    assert "You have exceeded your monthly quota" in res["summary"]
