"""Unit tests for :mod:`fabrikant.execution.runner` — the single path that runs one execution to its end.

Focus: a runtime failure without a result must surface the client process's stderr (the runtime's own
error), not only a bare exit code — otherwise an evicted pod is undiagnosable (see the #238 incident).
"""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from fabrikant.execution import runner
from fabrikant.execution.port import EX_UNAVAILABLE, ExecutionRequest
from fabrikant.sandbox import SandboxError, SandboxUnavailable


class _FakeExecution:
    """A prepared execution whose ``finish`` says no result came back."""

    def __init__(self, finish_result: bool = False) -> None:
        self.argv = ["client", "argv"]
        self.env = {}
        self.cwd = "/work"
        self._finish_result = finish_result

    def finish(self) -> bool:
        return self._finish_result

    def discard(self) -> None:  # pragma: no cover - not exercised here
        return None


class _FakeRuntime:
    """Structurally satisfies the ``SandboxRuntime`` protocol (only ``start`` is exercised here)."""

    name = "fake"
    isolated = True

    def __init__(self, finish_result: bool = False) -> None:
        self._finish_result = finish_result

    def start(self, request: ExecutionRequest) -> Any:
        return _FakeExecution(self._finish_result)

    def stop(self, session_id: str) -> None:  # pragma: no cover - not exercised here
        return None

    def sweep(self) -> int:  # pragma: no cover - not exercised here
        return 0

    def diagnose(self) -> str | None:  # pragma: no cover - not exercised here
        return None

    def has_program(self, program: str) -> bool | None:  # pragma: no cover - not exercised here
        return None

    def egress_allowlist_env(self) -> None:  # pragma: no cover - not exercised here
        return None


def _completed(returncode: int, stderr: str = "", stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["client"], returncode, stdout, stderr)


def test_missing_result_surfaces_the_client_stderr(monkeypatch):
    """A runtime failure (exit 125, no result) carries the client's stderr in the error message."""
    monkeypatch.setattr(
        "fabrikant.procs.run_group",
        lambda *a, **k: _completed(125, stderr="fabrikant k8s: exec failed: task not found"),
    )
    with pytest.raises(SandboxError) as exc:
        runner.run(_FakeRuntime(finish_result=False), ExecutionRequest("s", ("true",), "/work"), 60)
    msg = str(exc.value)
    assert "125" in msg
    assert "fabrikant k8s: exec failed: task not found" in msg


def test_missing_result_without_stderr_keeps_the_bare_message(monkeypatch):
    """No client stderr → the message is unchanged (no trailing blank line)."""
    monkeypatch.setattr("fabrikant.procs.run_group", lambda *a, **k: _completed(125))
    with pytest.raises(SandboxError) as exc:
        runner.run(_FakeRuntime(finish_result=False), ExecutionRequest("s", ("true",), "/work"), 60)
    msg = str(exc.value)
    assert "125" in msg and not msg.endswith("\n")


def test_unavailable_result_surfaces_the_client_stderr(monkeypatch):
    """EX_UNAVAILABLE without a result is a SandboxUnavailable, also carrying the client's stderr."""
    monkeypatch.setattr(
        "fabrikant.procs.run_group", lambda *a, **k: _completed(EX_UNAVAILABLE, stderr="connection refused")
    )
    with pytest.raises(SandboxUnavailable) as exc:
        runner.run(_FakeRuntime(finish_result=False), ExecutionRequest("s", ("true",), "/work"), 60)
    assert "connection refused" in str(exc.value)


def test_client_detail_is_truncated(monkeypatch):
    """A very large client stderr is truncated (tail kept) so the message stays bounded."""
    big = "Z" * 20_000  # "Z" does not occur in the localized message
    monkeypatch.setattr("fabrikant.procs.run_group", lambda *a, **k: _completed(125, stderr=big))
    with pytest.raises(SandboxError) as exc:
        runner.run(_FakeRuntime(finish_result=False), ExecutionRequest("s", ("true",), "/work"), 60)
    msg = str(exc.value)
    assert len(msg) < 20_000
    assert msg.count("Z") == 8192  # exactly the 8192-character tail


def test_a_result_is_returned_when_the_exchange_succeeds(monkeypatch):
    """A successful exchange returns the CompletedProcess (the command's outcome)."""
    proc = _completed(0, stdout="ok")
    monkeypatch.setattr("fabrikant.procs.run_group", lambda *a, **k: proc)
    out = runner.run(_FakeRuntime(finish_result=True), ExecutionRequest("s", ("true",), "/work"), 60)
    assert out is proc
