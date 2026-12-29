"""Connection test: one ping per connection (HTTP status, CLI installed, backend health); no model call."""

from __future__ import annotations

import urllib.error

import pytest
from helpers import http_error

from fabrikant import connection_check
from fabrikant.connections import AuthMode, Connection, ConnectionKind
from fabrikant.execution import runtime_for
from fabrikant.sandbox import SandboxError, sandbox_enabled


def _http(endpoint="http://llm.example/v1/chat/completions", secret="sk-test-secret-1") -> Connection:
    return Connection("m", ConnectionKind.LLM, "http", endpoint=endpoint, model="x", secret=secret)


class _Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _answer(monkeypatch, status: int = 0, exc: Exception | None = None, models: int | None = None):
    """Fake HTTP: every URL answers ``status``, except ``…/models`` when ``models`` is given.
    ``seen`` holds the last request plus ``urls``, every URL asked in order."""
    seen: dict = {"urls": []}

    def urlopen(req, timeout):
        seen.update(url=req.full_url, method=req.get_method(), auth=req.get_header("Authorization"), data=req.data)
        seen["urls"].append(req.full_url)
        if exc is not None:
            raise exc
        code = models if models is not None and req.full_url.endswith("/models") else status
        if code >= 400:
            raise http_error(code, req.full_url, "x", body=b"{}")
        return _Resp(code)

    monkeypatch.setattr(connection_check.httpsafe, "urlopen", urlopen)
    return seen


@pytest.mark.parametrize("status", [200, 400, 405, 422])
def test_http_endpoint_that_answers_is_reachable(monkeypatch, status):
    seen = _answer(monkeypatch, status)
    res = connection_check.check_connection(_http())
    assert res.ok is True and str(status) in res.detail
    assert seen["method"] == "GET" and seen["data"] is None  # a ping, never a completion
    assert seen["auth"] == "Bearer sk-test-secret-1"


@pytest.mark.parametrize("status", [401, 403, 404, 500, 503])
def test_http_failure_statuses(monkeypatch, status):
    _answer(monkeypatch, status)
    res = connection_check.check_connection(_http())
    assert res.ok is False and str(status) in res.detail


def test_model_list_proves_endpoint_and_key(monkeypatch):
    """``GET <base>/models`` needs the key: a 2xx there is a verified pass, no endpoint ping follows."""
    seen = _answer(monkeypatch, 405, models=200)
    res = connection_check.check_connection(_http())
    assert res.ok is True and res.verified is True
    assert seen["urls"] == ["http://llm.example/v1/models"]


@pytest.mark.parametrize("models", [401, 403])
def test_refusal_on_the_model_list_alone_passes_unverified(monkeypatch, models):
    """Some providers (Anthropic) take the bearer key for chat completions but not for their model list:
    a 401/403 there must not fail a working connection. The endpoint decides; the pass stays unverified
    and names the refusal, so a wrong key behind a 405-first server still shows up."""
    seen = _answer(monkeypatch, 405, models=models)
    res = connection_check.check_connection(_http())
    assert res.ok is True and res.verified is False
    assert str(models) in res.detail and "405" in res.detail
    assert seen["urls"] == ["http://llm.example/v1/models", "http://llm.example/v1/chat/completions"]


@pytest.mark.parametrize("status", [401, 403])
def test_wrong_key_refused_by_model_list_and_endpoint_fails(monkeypatch, status):
    _answer(monkeypatch, status, models=status)
    res = connection_check.check_connection(_http())
    assert res.ok is False and str(status) in res.detail


@pytest.mark.parametrize("models", [404, 405, 400])
def test_without_a_model_list_the_endpoint_ping_passes_unverified(monkeypatch, models):
    seen = _answer(monkeypatch, 405, models=models)
    res = connection_check.check_connection(_http())
    assert res.ok is True and res.verified is False  # served, but the key is not proven
    assert seen["urls"][-1] == "http://llm.example/v1/chat/completions"


def test_endpoint_without_chat_completions_suffix_is_only_pinged(monkeypatch):
    seen = _answer(monkeypatch, 200)
    res = connection_check.check_connection(_http(endpoint="http://llm.example/api/generate"))
    assert res.ok is True and res.verified is False
    assert seen["urls"] == ["http://llm.example/api/generate"]


def test_transport_error_is_a_failure_without_the_secret(monkeypatch):
    _answer(monkeypatch, exc=urllib.error.URLError("connection refused: sk-test-secret-1"))
    res = connection_check.check_connection(_http())
    assert res.ok is False and "connection refused" in res.detail and "sk-test-secret-1" not in res.detail


def test_no_key_sends_no_authorization(monkeypatch):
    seen = _answer(monkeypatch, 405)
    assert connection_check.check_connection(_http(secret="")).ok is True
    assert seen["auth"] is None


def _cli() -> Connection:
    return Connection("c", ConnectionKind.LLM, "claude", model="m")


def _host_path(monkeypatch, found: bool) -> None:
    """The server's PATH as the host runtime sees it."""
    from fabrikant.execution import host

    monkeypatch.setattr(host.shutil, "which", lambda name: "/usr/bin/claude" if found else None)


def test_cli_driver_must_be_installed_on_the_host(monkeypatch):
    """Sandbox off: the CLI runs on the server, so its PATH decides."""
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    _host_path(monkeypatch, found=False)
    res = connection_check.check_connection(_cli())
    assert res.ok is False and "claude" in res.detail
    _host_path(monkeypatch, found=True)
    res = connection_check.check_connection(_cli())
    assert res.ok is True and res.verified is True


@pytest.mark.parametrize("on_host", [False, True])
def test_cli_driver_under_an_isolated_runtime_passes_unverified(monkeypatch, on_host):
    """Sandbox on (ADR 0054): the CLI comes from the image, which only an execution can see, so the pass
    stays unverified — even when the server's own PATH happens to have the CLI."""
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "docker")
    _host_path(monkeypatch, found=on_host)
    res = connection_check.check_connection(_cli())
    assert res.ok is True and res.verified is False and "claude" in res.detail


@pytest.mark.parametrize(
    ("sandbox", "runtime"),
    [("1", "nope"), ("", "kubernetes")],  # unknown runtime; a non-default runtime with the sandbox off
)
def test_cli_driver_with_a_broken_runtime_fails_with_its_error(monkeypatch, sandbox, runtime):
    """A runtime that cannot be loaded fails every real call, so the test fails with that error instead of
    passing unverified or blaming a missing CLI."""
    monkeypatch.setenv("FABRIKANT_SANDBOX", sandbox)
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", runtime)
    _host_path(monkeypatch, found=True)
    with pytest.raises(SandboxError) as err:
        runtime_for(sandbox_enabled())
    res = connection_check.check_connection(_cli())
    assert res.ok is False and res.detail == str(err.value)


class _Backend:
    def __init__(self, healthy: bool, diagnosis: str | None = None, verified: bool | None = None):
        self._healthy, self._diagnosis = healthy, diagnosis
        if verified is not None:  # only one-shot CLI backends offer health_verified()
            self.health_verified = lambda: verified

    def health(self):
        return self._healthy

    def diagnose(self):
        return self._diagnosis


def _agent() -> Connection:
    return Connection("a", ConnectionKind.AGENT, "opencode", endpoint="http://oc:4096", model="p/m", secret="pw")


def test_agent_connection_uses_the_backend_health(monkeypatch):
    seen = {}

    def create(name, step, endpoint, model, stale):
        seen.update(name=name, step=step, endpoint=endpoint, model=model)
        return _Backend(True)

    monkeypatch.setattr(connection_check, "create_backend", create)
    res = connection_check.check_connection(_agent())
    assert res.ok is True
    assert seen["name"] == "opencode" and seen["endpoint"] == "http://oc:4096" and seen["step"]["password"] == "pw"


def test_unhealthy_agent_reports_the_diagnosis_or_a_default(monkeypatch):
    monkeypatch.setattr(connection_check, "create_backend", lambda *a: _Backend(False, "server answers 401"))
    assert connection_check.check_connection(_agent()).detail == "server answers 401"
    monkeypatch.setattr(connection_check, "create_backend", lambda *a: _Backend(False))
    res = connection_check.check_connection(_agent())
    assert res.ok is False and "opencode" in res.detail


def test_unreadable_secret_and_invalid_connection_fail_without_raising():
    res = connection_check.check_connection(
        Connection("m", ConnectionKind.LLM, "http", endpoint="http://x", model="m", secret_unreadable=True)
    )
    assert res.ok is False
    assert connection_check.check_connection(Connection("m", ConnectionKind.LLM, "http")).ok is False


def test_agent_cli_inside_the_sandbox_image_passes_unverified(monkeypatch):
    """Under an isolated runtime a one-shot backend cannot see its CLI: health() is True unchecked, so the
    test must not claim the backend is available."""
    monkeypatch.setattr(connection_check, "create_backend", lambda *a: _Backend(True, verified=False))
    res = connection_check.check_connection(_agent())
    assert res.ok is True and res.verified is False and "opencode" in res.detail


_CLAUDE_SECRET = "sk-ant-oat01-connection-secret"


def _claude_agent(auth_mode: AuthMode | None = AuthMode.SUBSCRIPTION) -> Connection:
    return Connection(
        "cc",
        ConnectionKind.AGENT,
        "claude_code",
        model="sonnet",
        secret=_CLAUDE_SECRET,
        auth_mode=auth_mode,
    )


def test_oneshot_agent_connection_with_secret_without_mode_says_the_secret_is_unused(monkeypatch, caplog):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    monkeypatch.delenv("FABRIKANT_SANDBOX_RUNTIME", raising=False)
    _host_path(monkeypatch, found=True)
    res = connection_check.check_connection(_claude_agent(auth_mode=None))
    assert res.ok is True and res.verified is False
    assert "cc" in res.detail and "auth_mode" in res.detail and "not used" in res.detail
    assert _CLAUDE_SECRET not in res.detail
    assert caplog.text.count("auth_mode is not set") == 1 and _CLAUDE_SECRET not in caplog.text


def test_oneshot_agent_connection_with_secret_passes_unverified(monkeypatch):
    """health() only looks for the CLI: a one-shot secret is not tested there, so the pass says so."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    monkeypatch.delenv("FABRIKANT_SANDBOX_RUNTIME", raising=False)
    _host_path(monkeypatch, found=True)
    res = connection_check.check_connection(_claude_agent())
    assert res.ok is True and res.verified is False
    assert "connection secret was not tested" in res.detail
    assert "sk-ant-connection-secret" not in res.detail


def test_unhealthy_oneshot_agent_connection_with_secret_still_fails(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    monkeypatch.delenv("FABRIKANT_SANDBOX_RUNTIME", raising=False)
    _host_path(monkeypatch, found=False)
    res = connection_check.check_connection(_claude_agent())
    assert res.ok is False and "claude_code backend" in res.detail
    assert "sk-ant-connection-secret" not in res.detail


def test_sandboxed_oneshot_agent_connection_with_secret_reports_both_unverified(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "docker")
    res = connection_check.check_connection(_claude_agent())
    assert res.ok is True and res.verified is False
    assert "sandbox image" in res.detail and "connection secret was not tested" in res.detail


def test_claude_agent_check_passes_the_auth_mode_to_the_backend(monkeypatch):
    seen = {}

    def create(name, step, endpoint, model, stale):
        seen.update(step)
        return _Backend(True, verified=False)

    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.setattr(connection_check, "create_backend", create)
    res = connection_check.check_connection(_claude_agent(auth_mode=AuthMode.SUBSCRIPTION))
    assert res.ok is True and res.verified is False
    assert seen["auth_mode"] == "subscription" and seen["password"] == _CLAUDE_SECRET


@pytest.mark.parametrize(("has_program", "expected"), [(None, False), (True, True), (False, True)])
def test_oneshot_health_verified_follows_the_runtime(monkeypatch, has_program, expected):
    from fabrikant.backends import _oneshot
    from fabrikant.backends.claude_code import ClaudeCodeBackend

    runtime = type("R", (), {"has_program": lambda self, program: has_program})()
    monkeypatch.setattr(_oneshot, "runtime_for", lambda isolated: runtime)
    backend = ClaudeCodeBackend.create({}, "", "", 60)
    assert backend.health_verified() is expected
