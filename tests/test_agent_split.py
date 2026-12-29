"""Agent split: the extracted session/observability modules and the ``fabrikant.steps.agent`` facade.

Covers re-export identity, shared module aliasing (``time``/``metrics`` patches on the facade
reach the moved code), and facade resolution of the collaborators tests patch on the facade.
"""

import ast
from types import SimpleNamespace
from typing import Any, cast

import pytest

from fabrikant import config
from fabrikant.steps import agent, agent_observability, agent_session

_ACCESSORS = {"_a", "_oneshot"}  # facade accessors of agent_session, not moved code


def _defined(module) -> set[str]:
    source = (config.PACKAGE_DIR / "steps" / f"{module.__name__.rsplit('.', 1)[1]}.py").read_text(encoding="utf-8")
    names: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_moved_names_reexported_identically():
    for module in (agent_session, agent_observability):
        for name in _defined(module) - _ACCESSORS:
            assert getattr(agent, name) is getattr(module, name), name
            assert name in agent.__all__, name


def test_facade_no_longer_defines_moved_implementation():
    moved = (_defined(agent_session) | _defined(agent_observability)) - _ACCESSORS
    assert not ((_defined(agent) - {"__all__"}) & moved)
    assert {"_step_agent", "_memory_offered", "_run_agent"} <= _defined(agent)


def test_shared_module_aliases():
    assert agent.time is agent_session.time is agent_observability.time
    assert agent.metrics is agent_session.metrics is agent_observability.metrics
    assert agent.sandbox is agent_session.sandbox
    assert agent.cancellation is agent_session.cancellation


def test_session_resolves_patch_targets_through_facade():
    assert agent_session._a() is agent


def test_backend_creation_uses_patched_create_backend(monkeypatch):
    created: list[str] = []

    def fake_create(name, *_args):
        created.append(name)
        raise RuntimeError("stop after creation")

    monkeypatch.setattr(agent, "known_backends", lambda: ["fake"])
    monkeypatch.setattr(agent_session, "known_backends", lambda: ["fake"])
    monkeypatch.setattr(agent, "create_backend", fake_create)
    step = {"name": "agent", "type": "agent", "backend": "fake", "model": "m", "prompt": "hi"}
    ctx = {"project": "p", "run_id": "r", "spec_path": "/tmp"}
    with pytest.raises(RuntimeError, match="stop after creation"):
        agent_session._step_agent_backend(ctx, step, lambda _m: None, "fake", "hi")
    assert created == ["fake"]


def test_github_identity_uses_patched_oneshot_and_github_env(monkeypatch):
    class FakeOneShot:
        def __init__(self):
            self.name = "cli"
            self.extra_env: dict = {}
            self.retry_rejected_result = True

    monkeypatch.setattr(agent, "OneShotCliBackend", FakeOneShot)
    monkeypatch.setattr(agent, "identity_env", lambda role: {"GH_TOKEN": role})
    be = FakeOneShot()
    assert agent_session._apply_github_identity(cast(Any, be), {"github_identity": "dev"}) is None
    assert be.extra_env == {"GH_TOKEN": "dev"}
    assert be.retry_rejected_result is False


def test_abort_uses_patched_cancel_and_flush(monkeypatch):
    flushed: list[str] = []
    monkeypatch.setattr(agent, "_cancel_and_flush_agent", lambda _be, sid, *_args: flushed.append(sid))
    run = SimpleNamespace(be=object(), workdir="/tmp", emit=lambda _m: None, lg=None, sname="agent")
    state = SimpleNamespace(emitted_n=0, recorded_n=0, last={})
    attempt = SimpleNamespace(sid="s1", state=state, tool_counter=object())
    agent_session._flush_canceled_attempt(cast(Any, run), cast(Any, attempt))
    assert flushed == ["s1"]
