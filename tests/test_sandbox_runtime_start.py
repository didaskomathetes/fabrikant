"""Server start with the sandbox on: report runtime problems, remove orphans, never fail the start."""

from __future__ import annotations

import pytest

from fabrikant import sandbox
from fabrikant.execution import registry
from fabrikant.server import handler as server


class _Runtime:
    name = "fake"
    isolated = True

    def __init__(self, problem: str | None = None, orphans: int = 0) -> None:
        self.problem, self.orphans = problem, orphans

    def diagnose(self) -> str | None:
        return self.problem

    def sweep(self) -> int:
        return self.orphans


def test_problem_and_orphans_are_reported(monkeypatch, logs):
    monkeypatch.setattr(server, "create_runtime", lambda: _Runtime("no cli", orphans=2))
    server._check_sandbox_runtime()
    out = logs()
    assert "fake" in out and "no cli" in out and "removed 2 orphaned sandbox executions" in out


def test_healthy_runtime_logs_nothing(monkeypatch, logs):
    monkeypatch.setattr(server, "create_runtime", lambda: _Runtime())
    server._check_sandbox_runtime()
    assert logs() == ""


def test_unloadable_runtime_does_not_fail_the_start(monkeypatch, logs):
    monkeypatch.setenv(registry.RUNTIME_VAR, "nope")
    server._check_sandbox_runtime()
    assert "nope" in logs()


def test_unreachable_runtime_fails_the_start_after_logging(monkeypatch, logs):
    class _Unreachable(_Runtime):
        def diagnose(self) -> str | None:
            raise sandbox.SandboxError("Kubernetes API at https://10.96.0.1:443 is unreachable")

    monkeypatch.setattr(server, "create_runtime", lambda: _Unreachable())
    with pytest.raises(sandbox.SandboxError, match="10.96.0.1:443"):
        server._check_sandbox_runtime()
    assert "10.96.0.1:443" in logs()


@pytest.mark.parametrize("on_path", [True, False])
def test_docker_diagnose_names_a_missing_cli(monkeypatch, on_path):
    from fabrikant.execution import docker

    monkeypatch.setattr(docker.shutil, "which", lambda cli: "/usr/bin/docker" if on_path else None)
    problem = registry.create_runtime("docker").diagnose()
    assert (problem is None) is on_path
    assert on_path or docker.DOCKER_CLI in (problem or "")


def test_sandbox_error_is_the_registry_error():
    with pytest.raises(sandbox.SandboxError):
        registry.create_runtime("nope")


def test_a_chosen_runtime_with_the_sandbox_off_fails_the_start(monkeypatch):
    """Checked before the port is bound: the server does not start and run everything on the host."""
    monkeypatch.delenv(sandbox.ENABLE_VAR, raising=False)
    monkeypatch.setenv(registry.RUNTIME_VAR, "kubernetes")
    monkeypatch.setattr(server, "ThreadingHTTPServer", lambda *a, **k: pytest.fail("the server was bound"))
    with pytest.raises(sandbox.SandboxError, match=sandbox.ENABLE_VAR):
        server.serve(port=0, host="127.0.0.1")


def test_the_start_warns_about_the_unset_name_of_a_secure_cookie(monkeypatch, logs):
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    monkeypatch.setenv("FABRIKANT_COOKIE_SECURE", "1")
    monkeypatch.delenv("FABRIKANT_COOKIE_NAME", raising=False)
    monkeypatch.delenv(sandbox.ENABLE_VAR, raising=False)
    monkeypatch.setenv(registry.RUNTIME_VAR, "kubernetes")  # ends the start before the port is bound
    with pytest.raises(sandbox.SandboxError):
        server.serve(port=0, host="127.0.0.1")
    assert "FABRIKANT_COOKIE_NAME" in logs()
