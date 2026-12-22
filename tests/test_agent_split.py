"""Agent split: extracted session/observability modules resolve through ``fabrikant.steps.agent``.

Covers re-export identity, shared module aliasing (``time``/``metrics`` etc. patches on the
facade reach the moved code) and facade resolution of patchable collaborators.
"""

import ast
from types import SimpleNamespace
from typing import Any, cast

from fabrikant import config
from fabrikant.failures import Failure, FailureKind
from fabrikant.steps import agent, agent_observability, agent_session

SESSION_NAMES = (
    "_POLL_INTERVAL_MIN_S",
    "_POLL_INTERVAL_MAX_S",
    "RESULT_BRANCHES_KEY",
    "_RUN_ID_PROMPT_NOTE",
    "_apply_github_identity",
    "_apply_run_id",
    "_apply_result_anchors",
    "_detected_billing",
    "_cancel_and_flush_agent",
    "_step_agent_backend",
)
OBSERVABILITY_NAMES = (
    "_FAILURE_TEXT_CHARS",
    "_FAILURE_TEXT_MIN_KEPT",
    "_ELLIPSIS",
    "_failure_tail",
    "_emit_agent_prompt",
    "_emit_agent_message",
    "_emit_new_agent_messages",
    "_tool_name",
    "_has_model_output",
    "_ToolCallCounter",
    "_record_agent_messages",
    "_session_failure",
    "_restart_reason",
    "_context_exhausted",
    "_liveness",
    "_emit_liveness",
    "_emit_failure_evidence",
    "_record_evidence",
    "_session_failed",
    "_Progress",
    "_agent_usage",
    "_record_cost",
)


def test_moved_names_reexported_identically():
    for name in SESSION_NAMES:
        assert getattr(agent, name) is getattr(agent_session, name), name
    for name in OBSERVABILITY_NAMES:
        assert getattr(agent, name) is getattr(agent_observability, name), name


def test_shared_module_aliases():
    assert agent.time is agent_session.time is agent_observability.time
    assert agent.metrics is agent_session.metrics is agent_observability.metrics
    assert agent.sandbox is agent_session.sandbox
    assert agent.cancellation is agent_session.cancellation
    assert agent.config is agent_session.config is agent_observability.config


def test_facades_resolve_to_agent():
    assert agent_session._a() is agent
    assert agent_observability._a() is agent


def test_session_resolves_oneshot_and_github_env_through_facade(monkeypatch):
    class FakeOneShot:
        def __init__(self):
            self.name = "cli"
            self.extra_env: dict = {}
            self.retry_rejected_result = True

    monkeypatch.setattr(agent, "OneShotCliBackend", FakeOneShot)
    monkeypatch.setattr(agent, "github_env", lambda role: {"GH_TOKEN": role})
    be = FakeOneShot()
    assert agent_session._apply_github_identity(be, {"github_identity": "dev"}) is None  # type: ignore[arg-type]
    assert be.extra_env == {"GH_TOKEN": "dev"}
    assert be.retry_rejected_result is False


def test_observability_resolves_failure_helpers_through_facade(monkeypatch):
    seen = []
    monkeypatch.setattr(
        agent,
        "_session_failure",
        lambda last: seen.append(last) or Failure(FailureKind.TRANSIENT),
    )
    result = agent_observability._session_failed({"retryable": True}, "s1", {"prompt_tokens": 0}, lambda _m: None)
    assert seen == [{"retryable": True}]
    assert result["failure_kind"] == "transient"


def test_cancel_flush_uses_facade_emitters(monkeypatch):
    emitted = []
    monkeypatch.setattr(agent, "_emit_new_agent_messages", lambda emit, msgs, n, flush=False: n)
    monkeypatch.setattr(agent, "_emit_failure_evidence", lambda emit, evidence: "tail")
    monkeypatch.setattr(agent, "OneShotCliBackend", type("FakeOneShot", (), {}))
    be = cast(
        Any,
        SimpleNamespace(
            cancel=lambda sid, workdir: None,
            transcript=lambda sid, workdir: [],
            partial_output=lambda sid: {"stdout_tail": "x"},
        ),
    )
    agent_session._cancel_and_flush_agent(
        be,
        "s1",
        "/tmp",
        emitted.append,
        None,
        "agent",
        0,
        0,
        object(),
        {},  # type: ignore[arg-type]
    )
    assert emitted == []


def test_agent_facade_no_longer_defines_moved_implementation():
    source = (config.PACKAGE_DIR / "steps" / "agent.py").read_text(encoding="utf-8")
    defined = {
        node.name
        for node in ast.parse(source).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    moved = set(SESSION_NAMES) | set(OBSERVABILITY_NAMES)
    assert not (defined & moved)
