"""Server start with the sandbox on: report runtime problems, remove orphans, never fail the start."""

from __future__ import annotations

import pytest

from fabrikant import sandbox, server
from fabrikant.execution import registry


class _Runtime:
    name = "fake"
    isolated = True

    def __init__(self, problem: str | None = None, orphans: int = 0) -> None:
        self.problem, self.orphans = problem, orphans

    def diagnose(self) -> str | None:
        return self.problem

    def sweep(self) -> int:
        return self.orphans


def test_problem_and_orphans_are_reported(monkeypatch, capsys):
    monkeypatch.setattr(server, "create_runtime", lambda: _Runtime("no cli", orphans=2))
    server._check_sandbox_runtime()
    out = capsys.readouterr().out
    assert "fake" in out and "no cli" in out and "removed 2 orphaned sandbox executions" in out


def test_healthy_runtime_prints_nothing(monkeypatch, capsys):
    monkeypatch.setattr(server, "create_runtime", lambda: _Runtime())
    server._check_sandbox_runtime()
    assert capsys.readouterr().out == ""


def test_unloadable_runtime_does_not_fail_the_start(monkeypatch, capsys):
    monkeypatch.setenv(registry.RUNTIME_VAR, "nope")
    server._check_sandbox_runtime()
    assert "nope" in capsys.readouterr().out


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
