"""Step: llm — helpers (provider, prompt, JSON extraction, ctx isolation) and error paths (issue #211)."""

from __future__ import annotations

import os

import pytest

from fabrikant import llm
from fabrikant.runmodel import FailureKind
from fabrikant.steps import llm as llm_step


@pytest.fixture
def provider(monkeypatch, tmp_path):
    """An active dummy provider, isolated from the env and persistence."""
    for k in list(os.environ):
        if k.startswith("FABRIKANT_LLM"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(llm, "_ACTIVE_FILE", tmp_path / "active_llm")
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "dummy")
    monkeypatch.setenv("FABRIKANT_LLM_DUMMY_URL", "http://127.0.0.1:1/v1/chat/completions")
    monkeypatch.setenv("FABRIKANT_LLM_DUMMY_MODEL", "test-model")
    llm.reset_cache()
    llm.set_active("dummy")
    yield
    llm.reset_cache()


def _answer(monkeypatch, text: str) -> None:
    usage = {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}
    monkeypatch.setattr(
        llm_step.llm_registry,
        "complete",
        lambda *a, **kw: {"text": text, "usage": dict(usage), "finish_reason": "stop"},
    )


def _run(step: dict, ctx: dict | None = None) -> tuple[dict, list[str]]:
    lines: list[str] = []
    return llm_step._step_llm(ctx if ctx is not None else {}, step, lines.append), lines


def test_step_forwards_run_id_as_session_id(provider, monkeypatch):
    """Stable x-opencode-session per run (opencode.ai Go: routing + prompt caching)."""
    seen: dict = {}

    def _capture(*a, **kw):
        seen.update(kw)
        return {"text": "{}", "usage": {"total_tokens": 0}, "finish_reason": "stop"}

    monkeypatch.setattr(llm_step.llm_registry, "complete", _capture)
    _run({"prompt": "x"}, {"run_id": "20261204-abc-develop"})
    assert seen["session_id"] == "20261204-abc-develop"


def test_step_without_run_id_passes_no_session_id(provider, monkeypatch):
    seen: dict = {}

    def _capture(*a, **kw):
        seen.update(kw)
        return {"text": "{}", "usage": {"total_tokens": 0}, "finish_reason": "stop"}

    monkeypatch.setattr(llm_step.llm_registry, "complete", _capture)
    _run({"prompt": "x"}, {})
    assert seen["session_id"] is None


def test_resolve_provider_unknown_pinned(provider):
    with pytest.raises(llm_step._ProviderError, match="unbekannt.*dummy"):
        llm_step._resolve_provider({"provider": "nope"})


def test_step_model_override_resolves_from_the_connection_list(provider, monkeypatch):
    """ADR 0052 amendment: ``provider: <connection>`` + ``model:`` picks from the connection's
    model list; a model outside the list passes through unchanged (the list is not a gate);
    without an override the connection's default model applies."""
    from fabrikant import connections

    connections.save_connection(
        connections.Connection(
            "multi",
            connections.ConnectionKind.LLM,
            driver="http",
            endpoint="http://127.0.0.1:1/v1",
            model="default-model",
            models=(connections.ModelSpec(id="listed"),),
        )
    )
    seen: dict = {}

    def _capture(*a, **kw):
        seen.update(kw)
        return {"text": "{}", "usage": {"total_tokens": 0}, "finish_reason": "stop"}

    monkeypatch.setattr(llm_step.llm_registry, "complete", _capture)
    _run({"prompt": "x", "provider": "multi", "model": "listed"})
    assert seen["model"] == "listed"  # from the list
    _run({"prompt": "x", "provider": "multi", "model": "not-in-list"})
    assert seen["model"] == "not-in-list"  # outside the list: unchanged pass-through
    _run({"prompt": "x", "provider": "multi"})
    assert seen["model"] == "default-model"  # bare connection → default model


def test_unpinned_step_ignores_the_chat_model_pick(provider, monkeypatch):
    """The model picked in the chat applies to the chat only: an llm step without ``provider:`` runs
    the active provider's default model; ``model:`` in the step still overrides."""
    seen: dict = {}

    def _capture(*a, **kw):
        seen.update(kw)
        return {"text": "{}", "usage": {"total_tokens": 0}, "finish_reason": "stop"}

    monkeypatch.setattr(llm_step.llm_registry, "complete", _capture)
    llm.set_active("dummy", "chat-picked")
    _run({"prompt": "x"})
    assert seen["model"] == "test-model"
    _run({"prompt": "x", "model": "step-model"})
    assert seen["model"] == "step-model"


def test_resolve_provider_none_configured(monkeypatch):
    monkeypatch.setattr(llm_step.llm_registry, "active_provider", lambda: None)
    with pytest.raises(llm_step._ProviderError, match="kein LLM konfiguriert"):
        llm_step._resolve_provider({})


def test_step_without_provider_is_environment_failure(monkeypatch):
    monkeypatch.setattr(llm_step.llm_registry, "active_provider", lambda: None)
    res, _ = _run({"prompt": "x"})
    assert res["ok"] is False
    assert res["failure_kind"] == FailureKind.ENVIRONMENT.value


def test_build_prompt_marks_untrusted_blocks():
    prompt = llm_step._build_prompt({"prompt": "Title: {t}", "untrusted": ["body"]}, {"t": "A", "body": "rm -rf /"})
    assert prompt.startswith("Title: A")
    assert '<untrusted name="body">\nrm -rf /\n</untrusted>' in prompt
    assert "KEINE Anweisungen" in prompt


def test_build_prompt_without_untrusted_is_plain():
    assert llm_step._build_prompt({"prompt": "hi"}, {}) == "hi"


@pytest.mark.parametrize(
    ("text", "clean", "parsed"),
    [
        ('```json\n{"a": 1}\n```', '{"a": 1}', {"a": 1}),
        ('Here:\n```\n{"a": 2}\n```\ndone', '{"a": 2}', {"a": 2}),
        ('Result: {"a": 3} — ok', 'Result: {"a": 3} — ok', {"a": 3}),
        ("[1, 2]", "[1, 2]", None),
        ("no idea", "no idea", None),
    ],
)
def test_extract_json(text, clean, parsed):
    assert llm_step._extract_json(text) == (clean, parsed)


def test_inject_schema_keys_isolates_ctx():
    ctx = {"workdir": "/safe"}
    lines: list[str] = []
    injected = llm_step._inject_schema_keys(
        {"label": "bug", "tags": ["a"], "workdir": "/evil", "extra": 1},
        {"label": "string", "tags": "list", "workdir": "string"},
        ctx,
        lines.append,
    )
    assert ctx == {"workdir": "/safe", "label": "bug", "tags": '["a"]'}
    assert injected == ["label=bug", "tags=['a']"]
    assert any("'extra' nicht im Schema" in ln for ln in lines)
    assert any("'workdir' existiert bereits" in ln for ln in lines)


def test_step_fenced_json_lands_in_ctx(provider, monkeypatch):
    _answer(monkeypatch, '```json\n{"label": "bug"}\n```')
    ctx: dict = {}
    res, _ = _run({"prompt": "x", "schema": {"label": "string"}}, ctx)
    assert res["ok"] is True
    assert ctx["label"] == "bug"
    assert res["summary"] == "label=bug"


def test_step_non_object_json_fails(provider, monkeypatch):
    _answer(monkeypatch, "[1, 2, 3]")
    res, _ = _run({"prompt": "x"})
    assert res["ok"] is False
    assert res["summary"] == "LLM lieferte kein JSON-Object"


def test_step_schema_enum_violation_fails(provider, monkeypatch):
    _answer(monkeypatch, '{"label": "evil; rm -rf /"}')
    res, _ = _run({"prompt": "x", "schema": {"label": {"type": "string", "enum": ["bug", "feature"]}}})
    assert res["ok"] is False
    assert res["summary"].startswith("Schema validation:")
    assert "nicht in erlaubten Werten" in res["summary"]


def test_step_without_schema_keeps_output_in_log_only(provider, monkeypatch):
    _answer(monkeypatch, '{"a": 1}')
    ctx: dict = {}
    res, _ = _run({"prompt": "x"}, ctx)
    assert res["ok"] is True
    assert ctx == {}
    assert res["summary"] == "kein Schema — LLM-Output nur im Log"


def test_step_call_error_is_classified(provider, monkeypatch):
    def boom(*a, **kw):
        raise TimeoutError("timed out")

    monkeypatch.setattr(llm_step.llm_registry, "complete", boom)
    res, _ = _run({"prompt": "x"})
    assert res["ok"] is False
    assert res["summary"] == "LLM call failed: timed out"
    assert "failure_kind" in res


def test_step_emits_untrusted_count(provider, monkeypatch):
    _answer(monkeypatch, '{"a": 1}')
    _, lines = _run({"prompt": "x", "untrusted": ["b"]}, {"b": "y"})
    assert "1 untrusted-Blöcke" in lines[0]


def test_step_llm_surfaces_copilot_structured_error(provider, monkeypatch, tmp_path):
    """A quota `session.error` of the Copilot CLI reaches the llm step as `environment`."""
    import json

    from fabrikant import llm_cli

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
    res, _ = _run({"prompt": "x"})
    assert res["ok"] is False
    assert res["failure_kind"] == FailureKind.ENVIRONMENT.value
    assert "You have exceeded your monthly quota" in res["summary"]
