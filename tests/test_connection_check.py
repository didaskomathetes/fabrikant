"""Connection test: one ping per connection (HTTP status, CLI installed, backend health); no model call."""

from __future__ import annotations

import urllib.error

import pytest
from helpers import http_error

from fabrikant import connection_check
from fabrikant.connections import Connection, ConnectionKind


def _http(endpoint="http://llm.example/v1/chat/completions", secret="sk-test-secret-1") -> Connection:
    return Connection("m", ConnectionKind.LLM, "http", endpoint=endpoint, model="x", secret=secret)


class _Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _answer(monkeypatch, status: int = 0, exc: Exception | None = None):
    seen = {}

    def urlopen(req, timeout):
        seen.update(url=req.full_url, method=req.get_method(), auth=req.get_header("Authorization"), data=req.data)
        if exc is not None:
            raise exc
        if status >= 400:
            raise http_error(status, req.full_url, "x", body=b"{}")
        return _Resp(status)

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


def test_transport_error_is_a_failure_without_the_secret(monkeypatch):
    _answer(monkeypatch, exc=urllib.error.URLError("connection refused: sk-test-secret-1"))
    res = connection_check.check_connection(_http())
    assert res.ok is False and "connection refused" in res.detail and "sk-test-secret-1" not in res.detail


def test_no_key_sends_no_authorization(monkeypatch):
    seen = _answer(monkeypatch, 405)
    assert connection_check.check_connection(_http(secret="")).ok is True
    assert seen["auth"] is None


def test_cli_driver_must_be_installed(monkeypatch):
    conn = Connection("c", ConnectionKind.LLM, "claude", model="m")
    monkeypatch.setattr(connection_check.shutil, "which", lambda name: None)
    res = connection_check.check_connection(conn)
    assert res.ok is False and "claude" in res.detail
    monkeypatch.setattr(connection_check.shutil, "which", lambda name: "/usr/bin/claude")
    assert connection_check.check_connection(conn).ok is True


class _Backend:
    def __init__(self, healthy: bool, diagnosis: str | None = None):
        self._healthy, self._diagnosis = healthy, diagnosis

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
