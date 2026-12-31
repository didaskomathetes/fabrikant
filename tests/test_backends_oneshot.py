"""OneShotCliBackend: pipe mechanics against a REAL subprocess (no fake)."""

import io
import logging
import shutil
import subprocess
import sys
import threading
import time
import types
from types import SimpleNamespace
from typing import Any, cast

import pytest
from helpers import wait_until
from kubernetes.stream.ws_client import STDERR_CHANNEL

from fabrikant import egress, sandbox
from fabrikant.backends import ClaudeCodeBackend, CodexBackend, CopilotBackend, OneShotCliBackend
from fabrikant.backends._oneshot import _PipeDrain, _pod_diagnostics_from_stderr
from fabrikant.execution import registry as runtime_registry
from fabrikant.execution.exchange import ExchangeExecution
from fabrikant.execution.port import DIAGNOSTICS_MARKER, EX_UNAVAILABLE, NOT_STARTED_FILE
from fabrikant.i18n import t as _t
from fabrikant.runmodel import FailureKind

# Much larger than the Linux pipe buffer (64 KiB).
_BIG_OUTPUT_BYTES = 1_000_000
_MARKER = "END-OF-STREAM"
_POLL_DEADLINE_S = 20.0


class _EchoBackend(OneShotCliBackend):
    """Child writes lots of stdout + stderr and then exits."""

    name = "echo"

    def _cli(self) -> str:
        return sys.executable

    def _build_cmd(self) -> list[str]:
        script = (
            "import sys; sys.stdin.read();"
            f"sys.stderr.write('e' * {_BIG_OUTPUT_BYTES});"
            f"sys.stdout.write('o' * {_BIG_OUTPUT_BYTES} + '{_MARKER}')"
        )
        return [sys.executable, "-c", script]

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        return {"status": "done" if returncode == 0 else "failed", "text": out, "err": err}


def test_large_output_does_not_block_child_and_is_complete(tmp_path):
    """Regression (issue #153): stdout was only read after the process ended →
    pipe full, CLI blocks on writing (copilot then discards the rest incl. the
    `result` event on shutdown). The drain thread must prevent that: the child
    terminates, output is complete."""
    be = _EchoBackend()
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    deadline = time.monotonic() + _POLL_DEADLINE_S
    r = be.poll(sid, str(tmp_path))
    while r["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        r = be.poll(sid, str(tmp_path))
    assert r["status"] == "done"
    assert r["text"].endswith(_MARKER)
    assert len(r["text"]) == _BIG_OUTPUT_BYTES + len(_MARKER)
    assert len(r["err"]) == _BIG_OUTPUT_BYTES


class _EnvBackend(_EchoBackend):
    """Child outputs two env vars (checks extra_env + base env)."""

    def _build_cmd(self) -> list[str]:
        script = (
            "import os, sys; sys.stdin.read(); print(os.environ.get('GH_TOKEN'), os.environ.get('PATH') is not None)"
        )
        return [sys.executable, "-c", script]


def _final(be, tmp_path):
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    deadline = time.monotonic() + _POLL_DEADLINE_S
    r = be.poll(sid, str(tmp_path))
    while r["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        r = be.poll(sid, str(tmp_path))
    return r


def test_extra_env_overlays_process_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "personal")
    be = _EnvBackend()
    be.extra_env = {"GH_TOKEN": "app-token"}
    assert _final(be, tmp_path)["text"].split() == ["app-token", "True"]


def test_extra_env_overlays_adapter_env(tmp_path, monkeypatch):
    """ADR 0050: `_env()` returns ADDITIONS (no `os.environ` clone) — the subprocess
    sees the allowlist + adapter additions, but NO host secrets."""
    monkeypatch.setenv("GITHUB_TOKEN", "host-secret")

    class _LeakProbe(_EchoBackend):
        def _build_cmd(self) -> list[str]:
            script = (
                "import os, sys; sys.stdin.read(); print(os.environ.get('GH_TOKEN'), os.environ.get('GITHUB_TOKEN'))"
            )
            return [sys.executable, "-c", script]

    class _AdapterEnv(_LeakProbe):
        def _env(self) -> dict:
            return {"GH_TOKEN": "adapter"}

    be = _AdapterEnv()
    assert _final(be, tmp_path)["text"].split() == ["adapter", "None"]
    be = _AdapterEnv()
    be.extra_env = {"GH_TOKEN": "app-token"}
    assert _final(be, tmp_path)["text"].split() == ["app-token", "None"]


def test_base_env_is_scrubbed_for_subprocess(tmp_path, monkeypatch):
    """ADR 0050: The subprocess sees only the allowlist — secrets from `os.environ`
    (e.g. GITHUB_TOKEN) do NOT land in the agent environment."""
    monkeypatch.setenv("GITHUB_TOKEN", "leak-check")
    monkeypatch.delenv("FABRIKANT_AGENT_ENV_EXTRA", raising=False)
    be = _EnvBackend()
    assert _final(be, tmp_path)["text"].split() == ["None", "True"]


def _git_repo(path) -> None:
    import subprocess

    for cmd in (
        ["init", "-q"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"],
    ):
        subprocess.run(["git", *cmd], cwd=path, check=True, capture_output=True)


def test_sandbox_enabled_wraps_cmd_in_docker_run(tmp_path, monkeypatch):
    """ADR 0054: With `FABRIKANT_SANDBOX=1` the agent command is wrapped in `docker run`
    (hardening flags, git exchange instead of a worktree mount, scrubbed env as -e flags);
    poll() takes over the result and cleans up the exchange."""
    import io

    from fabrikant import sandbox

    _git_repo(tmp_path)
    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: True)
    monkeypatch.setattr(
        sandbox.SandboxConfig,
        "from_env",
        classmethod(lambda cls, env=None: sandbox.SandboxConfig(image="test/img:1", user="1000:1000")),
    )
    captured: dict = {}

    class _FakeProc:
        def __init__(self, cmd, **kwargs):
            captured["cmd"] = cmd
            self.stdin = io.BytesIO()

        def poll(self):
            return 0

        def communicate(self):
            return (b"ok", b"")

    import subprocess
    import types

    from fabrikant.backends import _oneshot

    # Only the backend gets the fake — the sandbox's git calls run for real.
    fake_subprocess = types.SimpleNamespace(**{k: getattr(subprocess, k) for k in dir(subprocess) if k.isupper()})
    fake_subprocess.Popen = _FakeProc
    monkeypatch.setattr(_oneshot, "subprocess", fake_subprocess)
    be = _EnvBackend()
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    exchange = be._sessions[sid]["execution"].exchange
    cmd = captured["cmd"]
    assert cmd[0] == "docker" and cmd[1] == "run"
    assert sandbox.container_name(sid) in cmd
    assert not any(str(tmp_path) + ":" in arg for arg in cmd)  # no worktree mount
    assert f"{exchange.in_bundle}:/in/base.bundle:ro" in cmd and exchange.in_bundle.is_file()
    assert "test/img:1" in cmd
    assert cmd[-1].startswith("import os, sys")  # agent command survives the wrapping
    # scrubbed env: no GITHUB_TOKEN; container defaults win (HOME=/home/agent,
    # host HOME is stripped) — see ADR 0054
    assert "GITHUB_TOKEN" not in " ".join(cmd)
    assert "HOME=/home/agent" in cmd
    # process ended: no result bundle → nothing taken over, exchange cleaned up.
    assert be.poll(sid, str(tmp_path))["status"] == "done"
    assert not exchange.tmpdir.exists() and "execution" not in be._sessions[sid]


class _RecordingExecution:
    """Stand-in for an execution of the sandbox runtime port (``Execution``): records finish and discard."""

    def __init__(self, error: str | Exception = "") -> None:
        self.error = error
        self.calls: list[str] = []

    def finish(self) -> bool:
        from fabrikant import sandbox

        self.calls.append("finish")
        if isinstance(self.error, Exception):
            raise self.error
        if self.error:
            raise sandbox.SandboxError(self.error)
        return True

    def discard(self) -> None:
        self.calls.append("discard")


class _NotStartedExecution(_RecordingExecution):
    """Execution whose optional `not_started()` capability reports (or raises) the runtime's proof."""

    def __init__(self, not_started: bool | Exception = True, error: str | Exception = "") -> None:
        super().__init__(error)
        self._not_started = not_started

    def not_started(self) -> bool:
        if isinstance(self._not_started, Exception):
            raise self._not_started
        return self._not_started


def test_sandbox_result_rejection_fails_the_step(tmp_path):
    be = _EnvBackend()
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    be._sessions[sid]["execution"] = _RecordingExecution(
        sandbox.SandboxResultRejected("result rejected: path '.git/x' touches .git")
    )
    deadline = time.monotonic() + 10.0
    r = be.poll(sid, str(tmp_path))
    while r["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        r = be.poll(sid, str(tmp_path))
    assert r["status"] == "failed" and "touches .git" in r["text"]
    assert not r.get("retryable")  # deliberate .git tampering is not a transient state
    assert r["result_rejected"] is True  # the exit code must not reclassify it (#1012)


@pytest.mark.parametrize(
    "error",
    [
        sandbox.SandboxError("exchange broken"),
        sandbox.SandboxUnavailable("pod vanished"),
    ],
)
def test_temporary_sandbox_failure_is_not_a_result_rejection(tmp_path, error):
    """#1013: only a permanent result validation rejection is `result_rejected`; a generic/temporary
    sandbox failure stays a plain failed session (its exit code is not a verdict about the result)."""
    be = _EnvBackend()
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    be._sessions[sid]["execution"] = _RecordingExecution(error)
    deadline = time.monotonic() + _POLL_DEADLINE_S
    r = be.poll(sid, str(tmp_path))
    while r["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        r = be.poll(sid, str(tmp_path))
    assert r["status"] == "failed" and str(error) in r["text"]
    assert "result_rejected" not in r and "retryable" not in r


def _exit_backend(code: int, err: str = "boom\n") -> _EchoBackend:
    class _ExitBackend(_EchoBackend):
        def _build_cmd(self) -> list[str]:
            script = f"import sys; sys.stdin.read(); sys.stderr.write({err!r}); sys.exit({code})"
            return [sys.executable, "-c", script]

        def _parse(self, out: str, stderr: str, returncode: int) -> dict:
            return {
                "status": "done" if returncode == 0 else "failed",
                "text": stderr.strip() or out.strip() or "done",
            }

    return _ExitBackend()


def _poll_with_execution(be: OneShotCliBackend, tmp_path, execution: object) -> dict:
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    be._sessions[sid]["execution"] = execution
    deadline = time.monotonic() + _POLL_DEADLINE_S
    r = be.poll(sid, str(tmp_path))
    while r["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        r = be.poll(sid, str(tmp_path))
    return r


def test_command_output_never_marks_sandbox_not_started(tmp_path):
    """The proof is out of band: stderr is untrusted command output and cannot forge it (#1016)."""
    be = _exit_backend(EX_UNAVAILABLE, f"{NOT_STARTED_FILE} fabrikant k8s: unavailable\n")
    r = _poll_with_execution(be, tmp_path, _RecordingExecution())
    assert r["status"] == "failed" and r["exit_code"] == EX_UNAVAILABLE
    assert "sandbox_not_started" not in r
    assert NOT_STARTED_FILE in r["stderr_tail"]


@pytest.mark.parametrize(
    ("capability", "value", "code", "marked"),
    [
        ("not_started", True, EX_UNAVAILABLE, True),
        ("not_started", False, EX_UNAVAILABLE, False),
        ("missing", None, EX_UNAVAILABLE, False),
        ("raises", RuntimeError("status unavailable"), EX_UNAVAILABLE, False),
        ("not_started", True, 1, False),
        ("not_started", True, 127, False),
        ("not_started", True, 0, False),
    ],
)
def test_sandbox_not_started_requires_the_proof_and_exit_75(tmp_path, capability, value, code, marked):
    if capability == "missing":
        execution: _RecordingExecution = _RecordingExecution()
    else:
        execution = _NotStartedExecution(value)
    r = _poll_with_execution(_exit_backend(code), tmp_path, execution)
    assert r["status"] == ("done" if code == 0 else "failed")
    if marked:
        assert r["sandbox_not_started"] is True
    else:
        assert "sandbox_not_started" not in r


def test_poll_reads_not_started_before_finish_removes_the_exchange(tmp_path):
    order: list[str] = []

    class _Ordered(_NotStartedExecution):
        def not_started(self) -> bool:
            order.append("not_started")
            return super().not_started()

        def finish(self) -> bool:
            order.append("finish")
            return super().finish()

    r = _poll_with_execution(_exit_backend(EX_UNAVAILABLE), tmp_path, _Ordered(True))
    assert r["sandbox_not_started"] is True
    assert order == ["not_started", "finish"]


def test_exchange_execution_reads_not_started_marker_only_from_the_private_exchange_root(tmp_path):
    exchange = sandbox.Exchange(tmpdir=tmp_path / "exchange", base="", ref="refs/x")
    exchange.tmpdir.mkdir()
    execution = ExchangeExecution(
        exchange=exchange,
        top=str(tmp_path),
        transport=cast(Any, SimpleNamespace()),
        argv=[],
        env={},
        cwd=str(tmp_path),
    )
    assert execution.not_started() is False
    exchange.out_dir.mkdir()
    (exchange.out_dir / NOT_STARTED_FILE).write_text("forged in the mountable output directory")
    assert execution.not_started() is False
    (exchange.tmpdir / NOT_STARTED_FILE).write_text("proof from the runtime client")
    assert execution.not_started() is True


@pytest.mark.parametrize(
    ("res", "rc", "proved", "marked"),
    [
        ({"status": "failed", "text": "boom"}, EX_UNAVAILABLE, True, True),
        ({"status": "failed", "text": "boom"}, EX_UNAVAILABLE, False, False),
        ({"status": "failed", "text": "boom"}, 1, True, False),
        ({"status": "done", "text": "ok"}, EX_UNAVAILABLE, True, False),
        ({"status": "done", "text": "ok"}, 0, True, False),
    ],
)
def test_with_exit_marks_only_a_failed_unavailable_result_with_the_proof(res, rc, proved, marked):
    out = OneShotCliBackend._with_exit(dict(res), rc, "stderr", sandbox_not_started=proved)
    if marked:
        assert out["sandbox_not_started"] is True
    else:
        assert "sandbox_not_started" not in out


def test_with_exit_marks_a_lost_exec_session():
    lost = "fabrikant k8s: exec session or execution pod unavailable: ClusterExecLost: ttrpc: closed\n"
    out = OneShotCliBackend._with_exit({"status": "failed", "text": "model error"}, EX_UNAVAILABLE, lost)
    assert out["sandbox_lost"] is True and out["exit_code"] == EX_UNAVAILABLE
    unavailable = OneShotCliBackend._with_exit(
        {"status": "failed", "text": "x"}, EX_UNAVAILABLE, "fabrikant k8s: ClusterUnavailable: unreachable"
    )
    assert "sandbox_lost" not in unavailable
    lost_other_code = OneShotCliBackend._with_exit({"status": "failed", "text": "x"}, 1, lost)
    assert "sandbox_lost" not in lost_other_code
    lost_done = OneShotCliBackend._with_exit({"status": "done", "text": "x"}, EX_UNAVAILABLE, lost)
    assert "sandbox_lost" not in lost_done


def test_failed_isolated_session_reports_the_client_exit_code(tmp_path):
    """The agent step classifies a lost sandbox by this exit code (#1012)."""

    class _LostSandbox(_EnvBackend):
        def _build_cmd(self) -> list[str]:
            return [sys.executable, "-c", "import sys; sys.stdin.read(); sys.stderr.write('pod gone'); sys.exit(75)"]

        def _parse(self, out: str, err: str, returncode: int) -> dict:
            return {"status": "failed", "text": err}

    be = _LostSandbox()
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    be._sessions[sid].update(execution=_RecordingExecution(), isolated=True)
    deadline = time.monotonic() + 10.0
    r = be.poll(sid, str(tmp_path))
    while r["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        r = be.poll(sid, str(tmp_path))
    assert r["status"] == "failed" and r["exit_code"] == 75
    assert "result_rejected" not in r


@pytest.mark.parametrize("restart", [True, False])
def test_retryable_result_rejection_is_marked_retryable(tmp_path, restart):
    """ADR 0054 + #296: a rejected result the validation deems retryable (the agent rewrote history, e.g.
    amended the base commit) is reported with `retryable: True`, so the agent step restarts the session.
    #595: a backend that must not restart (its agent acted on GitHub) fails it as an `outcome` instead."""
    from fabrikant import sandbox

    be = _EnvBackend()
    be.retry_rejected_result = restart
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    rejection = sandbox.SandboxResultRejected("Result rejected: does not descend from the base commit", retryable=True)
    be._sessions[sid]["execution"] = _RecordingExecution(rejection)
    deadline = time.monotonic() + 10.0
    r = be.poll(sid, str(tmp_path))
    while r["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        r = be.poll(sid, str(tmp_path))
    assert r["status"] == "failed" and "does not descend" in r["text"]
    if restart:
        assert r.get("retryable") is True
    else:
        assert not r.get("retryable") and r["failure_kind"] == FailureKind.OUTCOME.value
        assert _t("backends._oneshot.result_rejected_not_restarted") in r["text"]


def test_rejected_result_keeps_tokens_consumed_so_far(tmp_path):
    """Regression (token accounting): the SandboxError failure path must not book a session
    that burned tokens as zero — the failed result keeps the cumulative live view (tokens/
    cost/tools), like the idle path does. Without it the run record (and the agent-step
    carry over restarted attempts) shows 0 tokens for sessions that consumed plenty."""
    from fabrikant import sandbox

    class _TokenStreamingBackend(_EchoBackend):
        """Child exits like a finished opencode session; `_parse_partial` streams the
        tokens the way `opencode_cli` does from `step_finish` events."""

        def _build_cmd(self) -> list[str]:
            return [sys.executable, "-c", "import sys; sys.stdin.read()"]

        def _parse_partial(self, out: str, err: str) -> dict:
            return {
                "text": "working…",
                "tokens": {"input": 1200, "output": 340, "cache_read": 1100, "cache_write": 0},
                "cost": 0.42,
                "tools": ["shell"],
            }

    be = _TokenStreamingBackend()
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    rejection = sandbox.SandboxResultRejected("Result rejected: does not descend from the base commit", retryable=True)
    be._sessions[sid]["execution"] = _RecordingExecution(rejection)
    deadline = time.monotonic() + _POLL_DEADLINE_S
    r = be.poll(sid, str(tmp_path))
    while r["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        r = be.poll(sid, str(tmp_path))
    assert r["status"] == "failed" and "does not descend" in r["text"]
    assert r["tokens"] == {"input": 1200, "output": 340, "cache_read": 1100, "cache_write": 0}
    assert r["cost"] == 0.42
    assert r["tools"] == ["shell"]


def test_cancel_discards_sandbox_exchange(tmp_path):
    """Cancelled run: the result is not taken over, the execution is discarded (not finished)."""
    be = _EnvBackend()
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    execution = _RecordingExecution()
    be._sessions[sid]["execution"] = execution
    be.cancel(sid, str(tmp_path))
    assert execution.calls == ["discard"] and "execution" not in be._sessions[sid]


def test_cancel_stops_sandbox_container(monkeypatch, tmp_path):
    """cancel() must stop the agent container with `docker rm -f` — a killpg on
    the docker CLI process group does NOT stop the running image (the agent
    would only be detached from the process handle, but keeps running).
    What matters is whether THIS run has an exchange — not the current env flag."""
    from fabrikant import sandbox

    class _SlowBackend(OneShotCliBackend):
        name = "slow"

        def _cli(self) -> str:
            return sys.executable

        def _build_cmd(self) -> list[str]:
            return [sys.executable, "-c", "import time; time.sleep(30)"]

        def _parse(self, out: str, err: str, returncode: int) -> dict:
            return {"status": "done", "text": out}

    be = _SlowBackend()
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    time.sleep(0.3)  # process is alive
    from fabrikant.execution.docker import DockerRuntime
    from fabrikant.execution.exchange import ExchangeExecution

    stopped: list[str] = []
    discarded: list = []
    monkeypatch.setattr(sandbox, "stop_container", lambda session_id: stopped.append(session_id))
    monkeypatch.setattr(sandbox, "discard_exchange", lambda ex, wd: discarded.append(ex))
    marker = cast(sandbox.Exchange, types.SimpleNamespace(session_id=sid))
    # Run ran in the sandbox (env flag is off here): a Docker execution with an exchange.
    be._sessions[sid]["execution"] = ExchangeExecution(
        exchange=marker, top=str(tmp_path), transport=DockerRuntime(), argv=[], env={}, cwd=str(tmp_path)
    )
    be.cancel(sid, str(tmp_path))
    assert stopped == [sid] and discarded == [marker]
    assert "execution" not in be._sessions[sid]  # removed first: poll() takes over nothing more
    # SIGKILL effect: one tick until reaping
    deadline = time.monotonic() + 5.0
    r = be.poll(sid, str(tmp_path))
    while r["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.1)
        r = be.poll(sid, str(tmp_path))
    assert r["status"] != "running"


def test_cancel_without_sandbox_does_not_touch_docker(monkeypatch, tmp_path):
    from fabrikant import sandbox

    monkeypatch.setattr(sandbox, "stop_container", lambda sid: (_ for _ in ()).throw(AssertionError("docker")))
    be = _EnvBackend()
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    be.cancel(sid, str(tmp_path))


class _CrashBackend(_EchoBackend):
    """Child writes a long crash banner to stderr and dies from SIGSEGV."""

    def _build_cmd(self) -> list[str]:
        script = (
            "import os, signal, sys; sys.stdin.read();"
            "sys.stderr.write('=' * 60 + '\\n' + 'noise line\\n' * 2000 + 'panic: Segmentation fault at address 0x0\\n');"
            "sys.stderr.flush(); os.kill(os.getpid(), signal.SIGSEGV)"
        )
        return [sys.executable, "-c", script]

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        # like the real adapters: only the START of stderr in the text
        return {"status": "done" if returncode == 0 else "failed", "text": err[:300]}


def test_failed_result_keeps_exit_code_and_stderr_tail(tmp_path):
    """A CLI crash: `_parse` keeps only the banner start, the cause is at the end of
    stderr — `poll` delivers the exit code and that end along (truncated by lines, bounded)."""
    from fabrikant.backends._oneshot import STDERR_TAIL_CHARS

    r = _final(_CrashBackend(), tmp_path)
    assert r["status"] == "failed"
    assert r["exit_code"] == -11
    assert "Segmentation fault at address" not in r["text"]
    assert r["stderr_tail"].endswith("panic: Segmentation fault at address 0x0")
    assert len(r["stderr_tail"]) <= STDERR_TAIL_CHARS
    assert r["stderr_tail"].startswith("noise line")


def test_done_result_has_no_exit_fields(tmp_path):
    r = _final(_EnvBackend(), tmp_path)
    assert r["status"] == "done"
    assert "exit_code" not in r
    assert "stderr_tail" not in r


def test_tail_short_text_and_no_newline():
    from fabrikant.backends._oneshot import _tail

    assert _tail("short\n") == "short"
    assert _tail("x" * 50, limit=10) == "x" * 10
    assert _tail("a\nbb\nccc", limit=6) == "ccc"


def test_auth_output_tail_keeps_only_bounded_auth_evidence():
    from fabrikant.backends._oneshot import AUTH_OUTPUT_TAIL_CHARS, auth_output_tail

    assert auth_output_tail(None) == ""
    assert auth_output_tail("everything worked") == ""
    evidence = auth_output_tail("x" * 1000 + "\nfatal: remote: 401 Unauthorized")
    assert "401 Unauthorized" in evidence
    assert len(evidence) <= AUTH_OUTPUT_TAIL_CHARS


@pytest.mark.parametrize("line", ["fatal: remote: 401 Unauthorized", "the token expired"])
def test_auth_output_tail_survives_long_output_after_the_failure(line):
    """The excerpt still classifies as an auth failure when more than the limit follows it (#534)."""
    from fabrikant.backends._oneshot import AUTH_OUTPUT_TAIL_CHARS, auth_output_tail

    evidence = auth_output_tail("x" * 1000 + f"\n{line}\n" + "y" * 1000)
    assert evidence.startswith(line)
    assert len(evidence) <= AUTH_OUTPUT_TAIL_CHARS


def test_auth_output_tail_redacts_before_the_cut(monkeypatch):
    """A secret that straddles the limit is masked, not cut into an unmaskable prefix."""
    from fabrikant.backends._oneshot import AUTH_OUTPUT_TAIL_CHARS, auth_output_tail

    secret = "ghp_" + "a" * 36
    monkeypatch.setattr("fabrikant.secrets._runtime_secrets", [secret])
    line = "remote: token expired "
    evidence = auth_output_tail(line + "y" * (AUTH_OUTPUT_TAIL_CHARS - len(line) - 11) + " " + secret)
    assert "ghp_a" not in evidence


def test_done_result_ignores_a_bare_auth_phrase_on_stderr():
    """CLIs echo the prompt on stderr; only a git/gh error line is kept, wherever it stands (#534)."""
    from fabrikant.backends._oneshot import STDERR_TAIL_CHARS

    done = {"status": "done", "text": "done"}
    assert OneShotCliBackend._with_exit(done, 0, "user: fix the token expired bug\n") == done
    kept = OneShotCliBackend._with_exit(done, 0, "remote: token expired\n" + "x" * (2 * STDERR_TAIL_CHARS))
    assert kept["stderr_tail"].startswith("remote: token expired")


def test_done_result_keeps_auth_stderr_tail_for_launched_session_failure():
    """A failed-looking stderr on a `done` session is preserved only when it reports GitHub auth failure (#534)."""
    res = OneShotCliBackend._with_exit({"status": "done", "text": "done"}, 0, "noise\nremote: token expired\n")
    assert res["status"] == "done"
    assert res["stderr_tail"].endswith("remote: token expired")
    plain = OneShotCliBackend._with_exit({"status": "done", "text": "done"}, 0, "ordinary stderr\n")
    assert plain == {"status": "done", "text": "done"}


# ── where the CLI must exist: asked through the sandbox runtime port (ADR 0075) ──

_ONE_SHOT_BACKENDS = [ClaudeCodeBackend, CodexBackend, CopilotBackend]


@pytest.mark.parametrize("backend_cls", _ONE_SHOT_BACKENDS)
@pytest.mark.parametrize("runtime", ["docker"])
def test_isolated_cli_need_not_be_on_the_server_path(monkeypatch, backend_cls, runtime):
    """Isolated, the CLI runs from the image: a server without it on its PATH is still healthy."""
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv(runtime_registry.RUNTIME_VAR, runtime)
    monkeypatch.setattr(shutil, "which", lambda *a, **kw: None)
    be = backend_cls()
    assert be.health() is True and be.diagnose() is None


@pytest.mark.parametrize("backend_cls", _ONE_SHOT_BACKENDS)
def test_host_cli_must_be_on_the_server_path(monkeypatch, backend_cls):
    monkeypatch.delenv(sandbox.ENABLE_VAR, raising=False)
    monkeypatch.setattr(shutil, "which", lambda *a, **kw: None)
    be = backend_cls()
    problem = be.diagnose()
    assert be.health() is False and problem and be._cli() in problem
    assert be.unhealthy_kind() is FailureKind.ENVIRONMENT


def test_misconfigured_runtime_is_unhealthy_and_named(monkeypatch):
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv(runtime_registry.RUNTIME_VAR, "no-such-runtime")
    be = ClaudeCodeBackend()
    problem = be.diagnose()
    assert be.health() is False and problem and "no-such-runtime" in problem
    assert be.unhealthy_kind() is FailureKind.ENVIRONMENT


class _Exit127Backend(_EchoBackend):
    """A CLI that itself exits 127 on the host."""

    def _build_cmd(self) -> list[str]:
        return [sys.executable, "-c", "import sys; sys.stdin.read(); sys.exit(127)"]


def test_exit_127_on_the_host_is_the_clis_own_result(tmp_path):
    """Only an isolated execution reads 127 as "CLI not started": on the host a missing CLI never starts."""
    r = _final(_Exit127Backend(), tmp_path)
    assert r["status"] == "failed" and r["exit_code"] == 127 and "failure_kind" not in r


# ── the egress refusal hint: appended once in poll (ADR 0051 amendment 2026-12-10) ──


class _RefusedBackend(_EchoBackend):
    """A child whose CLI reports a proxy refusal (`403 Filtered`) on stderr and fails."""

    def _build_cmd(self) -> list[str]:
        script = (
            "import sys; sys.stdin.read();sys.stderr.write('TypeError: ERR_PROXY_TUNNEL: 403 Filtered\\n');sys.exit(1)"
        )
        return [sys.executable, "-c", script]

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        return {"status": "done" if returncode == 0 else "failed", "text": err.strip()}


def test_poll_names_host_and_setting_on_a_proxy_refusal(tmp_path):
    """Issue: a `403 Filtered` of a sandboxed session names the refused host and the setting that controls
    the allowlist — appended once in poll, with the session's egress profile (the agent's here)."""

    class _KnownHost(_RefusedBackend):
        def _egress_host(self) -> str:
            return "llm.example"

    r = _final(_KnownHost(), tmp_path)
    assert r["status"] == "failed"
    assert r["text"] == egress.annotate_proxy_refusal("TypeError: ERR_PROXY_TUNNEL: 403 Filtered", "llm.example")
    assert "llm.example" in r["text"] and egress.ALLOWLIST_VAR in r["text"]


def test_poll_chat_refusal_names_the_chat_setting(tmp_path):
    """A chat session (`egress = EGRESS_CHAT`, set by `_with_mcp`): the hint names the chat allowlist, not
    the agent's — the two variable names share no substring, so the assertion proves the profile reached it."""
    be = _RefusedBackend()
    be.egress = sandbox.EGRESS_CHAT
    r = _final(be, tmp_path)
    assert r["status"] == "failed"
    assert egress.CHAT_ALLOWLIST_VAR in r["text"]
    assert egress.ALLOWLIST_VAR not in r["text"]


def test_refusal_on_kubernetes_names_the_chart_value(monkeypatch):
    """Issue #239 AC2: on Kubernetes the hint names the steps chart value and `helm upgrade`, not the env var."""
    monkeypatch.setenv(runtime_registry.RUNTIME_VAR, runtime_registry.KUBERNETES_RUNTIME)
    r = OneShotCliBackend()._annotate_refusal({"status": "failed", "text": "ERR_PROXY_TUNNEL: 403 Filtered"})
    assert "egressProxy.allowlist" in r["text"] and "helm upgrade" in r["text"]
    assert egress.ALLOWLIST_VAR not in r["text"]


@pytest.mark.parametrize("backend_cls", [ClaudeCodeBackend, CodexBackend, CopilotBackend])
def test_agent_cli_backends_name_no_guessed_host(backend_cls):
    """claude/codex call hosts on the built-in allowlist (never refused); copilot's host depends on the plan. So
    a `403 Filtered` hint of these CLIs names the setting and points at the proxy log, not a guessed host."""
    res = backend_cls()._annotate_refusal({"status": "failed", "text": "TypeError: ERR_PROXY_TUNNEL: 403 Filtered"})
    assert res["text"] == "TypeError: ERR_PROXY_TUNNEL: 403 Filtered\n" + egress.proxy_refusal_hint()


# ---------------------------------------------------------------- cap_tool_arg
def test_cap_tool_arg_cuts_only_strings_over_the_cap():
    from fabrikant.backends._oneshot import TOOL_ARG_MAX, cap_tool_arg

    at_cap = "x" * TOOL_ARG_MAX
    assert cap_tool_arg(at_cap) == at_cap
    assert cap_tool_arg(at_cap + "y") == at_cap + "…"
    assert cap_tool_arg("") == ""


@pytest.mark.parametrize("value", [42, 1.5, True, None, ["x" * 1000], {"k": "x" * 1000}])
def test_cap_tool_arg_leaves_non_strings_untouched(value):
    from fabrikant.backends._oneshot import cap_tool_arg

    assert cap_tool_arg(value) is value


# ── partial-buffer flush + byte-level liveness (#427) ──


class _HangBackend(OneShotCliBackend):
    """Prints a marker (stdout + stderr), then hangs silently."""

    name = "hang"

    def _cli(self) -> str:
        return sys.executable

    def _build_cmd(self) -> list[str]:
        script = (
            "import sys, time; sys.stdin.read();"
            "sys.stdout.write('partial-stdout-marker\\n'); sys.stdout.flush();"
            "sys.stderr.write('partial-stderr-marker\\n'); sys.stderr.flush();"
            "time.sleep(30)"
        )
        return [sys.executable, "-c", script]

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        return {"status": "done" if returncode == 0 else "failed", "text": out}


class _ChattyBackend(OneShotCliBackend):
    """Prints a line every 0.2 s for ~4 s: total age passes `stale_after`, idle never does."""

    name = "chatty"

    def _cli(self) -> str:
        return sys.executable

    def _build_cmd(self) -> list[str]:
        script = (
            "import sys, time; sys.stdin.read();"
            "[(sys.stdout.write(f'tick {i}\\n'), sys.stdout.flush(), time.sleep(0.2)) for i in range(20)]"
        )
        return [sys.executable, "-c", script]

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        return {"status": "done" if returncode == 0 else "failed", "text": out}


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_pipe_drain_snapshot_bounds_tail_and_closes_pipes():
    """ADR 0081 nits: snapshot slices the bounded tail (not the whole buffer) and the
    reader threads close the pipes after EOF (like communicate() did) — streams
    without close() are tolerated. Covers the fallback-free incremental path."""

    from fabrikant.backends._oneshot import STDOUT_TAIL_CHARS, _PipeDrain

    class _Stream:
        def __init__(self, chunks):
            self._chunks = list(chunks)
            self.closed = False

        def read1(self, _size):
            return self._chunks.pop(0) if self._chunks else b""

        read = read1

        def close(self):
            self.closed = True

    class _NoCloseStream:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        def read(self, _size=-1):
            return self._chunks.pop(0) if self._chunks else b""

    out_stream = _Stream([b"x" * 20000, b"\nEND-MARKER\n"])
    err_stream = _NoCloseStream([b"err-line\n"])
    proc = types.SimpleNamespace(stdout=out_stream, stderr=err_stream, wait=lambda: 0)
    drain = _PipeDrain(cast("subprocess.Popen", proc))  # duck-typed process double
    assert drain.join(timeout=5)
    snap = drain.snapshot()
    assert snap.get("output_bytes", 0) == 20000 + len(b"\nEND-MARKER\n") + 9
    assert snap.get("stdout_tail", "").endswith("END-MARKER")
    assert len(snap.get("stdout_tail", "")) <= STDOUT_TAIL_CHARS
    assert snap.get("stderr_tail", "") == "err-line"
    assert out_stream.closed  # pipe closed after EOF
    out_b, err_b = drain.result()  # still functional after EOF close
    assert out_b.endswith(b"END-MARKER\n") and err_b == b"err-line\n"


def test_silent_session_fails_stale_retryable_with_partial_output(tmp_path):
    """#427: a CLI that printed then went silent fails after `stale_after` idle seconds —
    retryable, and the partial stdout/stderr tails ride along instead of being discarded."""
    be = _HangBackend(stale_after=1)
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    try:
        assert _wait_for(lambda: "partial-stdout-marker" in be.partial_output(sid).get("stdout_tail", ""))
        result = {}
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = be.poll(sid, str(tmp_path))
            if result["status"] == "failed":
                break
            time.sleep(0.1)
        assert result["status"] == "failed" and result.get("retryable") is True
        assert "inaktiv" in result["text"] or "inactive" in result["text"]
        assert "partial-stdout-marker" in result["stdout_tail"]
        assert "partial-stderr-marker" in result["stderr_tail"]
        assert result["output_bytes"] > 0 and result["idle_s"] >= 1
    finally:
        be.cancel(sid, str(tmp_path))


def test_stale_isolated_session_is_left_running_for_the_step_to_decide(tmp_path):
    """A stale isolated session is not cancelled in poll(): the agent step cancels it when it
    restarts a session, or salvages its sandbox work when the step ends (issue #1077)."""
    be = _HangBackend(stale_after=1)
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    execution = _RecordingExecution()
    be._sessions[sid].update(execution=execution, isolated=True)
    try:
        assert _wait_for(lambda: "partial-stdout-marker" in be.partial_output(sid).get("stdout_tail", ""))
        be._sessions[sid]["drain"]._last_activity = time.monotonic() - 10
        result = be.poll(sid, str(tmp_path))
        assert result["status"] == "failed" and result["retryable"] is True and result["stale"] is True
        assert execution.calls == [] and "execution" in be._sessions[sid]
        assert "partial-stdout-marker" in result.get("stdout_tail", "")
    finally:
        be.cancel(sid, str(tmp_path))


def test_printing_session_is_not_stale_despite_total_age(tmp_path):
    """Byte-level liveness: steady output keeps the session alive past `stale_after` total age."""
    be = _ChattyBackend(stale_after=1)
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    try:
        started = time.monotonic()
        result = {"status": "running"}
        while time.monotonic() - started < 2.5 and result["status"] == "running":
            result = be.poll(sid, str(tmp_path))
            time.sleep(0.1)
        assert time.monotonic() - started >= 2.5  # well past stale_after=1 of total age
        assert result["status"] == "running"
        assert be.partial_output(sid).get("output_bytes", 0) > 0
    finally:
        be.cancel(sid, str(tmp_path))


def test_cancel_flushes_partial_output(tmp_path):
    """cancel() (the step-timeout path) snapshots the drain before the kill and keeps it
    retrievable via `partial_output()` for the run log and the step record (ADR 0081)."""
    be = _HangBackend(stale_after=900)
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    execution = _RecordingExecution()
    be._sessions[sid]["execution"] = execution
    assert _wait_for(lambda: "partial-stderr-marker" in be.partial_output(sid).get("stderr_tail", ""))
    be.cancel(sid, str(tmp_path))
    partial = be.partial_output(sid)
    assert "partial-stdout-marker" in partial.get("stdout_tail", "")
    assert "partial-stderr-marker" in partial.get("stderr_tail", "")
    assert "pod_diagnostics" not in partial
    assert execution.calls == ["discard"]


def test_cancel_captures_execution_diagnostics_before_discard(tmp_path):
    """cancel() reads the execution's pod diagnostics before discard deletes the pod
    (ADR 0081, #466) and keeps them in `partial_output()` alongside the drain snapshot."""
    be = _HangBackend(stale_after=900)
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))

    class _DiagExecution(_RecordingExecution):
        def diagnostics(self) -> str:
            self.calls.append("diagnostics")
            return "fab-exec-x:\nphase=Failed\nsandbox: restartCount=1; state.terminated reason=OOMKilled exitCode=137"

    execution = _DiagExecution()
    be._sessions[sid]["execution"] = execution
    assert _wait_for(lambda: "partial-stdout-marker" in be.partial_output(sid).get("stdout_tail", ""))
    be.cancel(sid, str(tmp_path))
    partial = be.partial_output(sid)
    assert execution.calls == ["diagnostics", "discard"]  # captured before the pod is deleted
    assert "OOMKilled" in partial.get("execution_diagnostics", "") and "restartCount=1" in partial.get(
        "execution_diagnostics", ""
    )
    assert "partial-stdout-marker" in partial.get("stdout_tail", "")


def test_failed_terminal_result_carries_stdout_tail(tmp_path):
    """Exit ≠ 0: the failed result carries the stdout tail (not only stderr)."""

    class _BoomBackend(_EchoBackend):
        def _build_cmd(self) -> list[str]:
            return [sys.executable, "-c", "import sys; sys.stdin.read(); print('boom-stdout'); sys.exit(3)"]

        def _parse(self, out: str, err: str, returncode: int) -> dict:
            return {"status": "done" if returncode == 0 else "failed", "text": "boom"}

    be = _BoomBackend()
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    execution = _RecordingExecution()
    be._sessions[sid]["execution"] = execution
    deadline = time.monotonic() + 10
    r = be.poll(sid, str(tmp_path))
    while r["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        r = be.poll(sid, str(tmp_path))
    assert r["status"] == "failed" and r["exit_code"] == 3
    assert "boom-stdout" in r["stdout_tail"]
    assert "pod_diagnostics" not in r
    assert execution.calls == ["finish"]


def test_long_silent_tool_is_not_stale_below_the_floor(tmp_path):
    """A subprocess that printed, then runs silently (a long tool execution): past
    `stale_after` idle seconds it must not be killed while the backend's silent-tool
    floor (`_stale_after_min`, claude_code/opencode_cli) has not passed — a restart
    would only repeat the same silent step from scratch."""
    floor_s = 600

    class _SilentToolBackend(_HangBackend):
        _stale_after_min = floor_s

    be = _SilentToolBackend(stale_after=1)
    assert be._stale_after() == floor_s
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    try:
        assert _wait_for(lambda: "partial-stdout-marker" in be.partial_output(sid).get("stdout_tail", ""))
        # Age the drain's clock instead of sleeping: idle > stale_after=1, far below the floor.
        be._sessions[sid]["drain"]._last_activity = time.monotonic() - floor_s / 2
        assert be.partial_output(sid).get("idle_s", 0) > 1
        assert be.poll(sid, str(tmp_path))["status"] == "running"
    finally:
        be.cancel(sid, str(tmp_path))


def test_poll_extracts_pod_diagnostics_from_untruncated_stderr(tmp_path):
    """The client wrote `fabrikant pod diagnostics:` + long output to stderr and
    deleted the pod: the marker/summary fall out of the 4000-char `stderr_tail`, so
    poll must read the untruncated stderr into `execution_diagnostics` instead of
    re-querying the deleted pod (`… unavailable` lines)."""

    class _PodDiagBackend(_EchoBackend):
        def _build_cmd(self) -> list[str]:
            script = (
                "import sys; sys.stdin.read();"
                "sys.stderr.write('x' * 6000);"
                "sys.stderr.write('\\nfabrikant pod diagnostics:\\nfab-exec:\\nphase=Failed\\n"
                "sandbox: restartCount=1; state.terminated reason=OOMKilled exitCode=137\\n"
                "lastState.terminated message:\\n');"
                "sys.stderr.write('y' * 5000); sys.exit(3)"
            )
            return [sys.executable, "-c", script]

        def _parse(self, out: str, err: str, returncode: int) -> dict:
            return {"status": "done" if returncode == 0 else "failed", "text": "boom"}

    class _GoneExecution(_RecordingExecution):
        def diagnostics(self) -> str:
            self.calls.append("diagnostics")
            return "pod status unavailable: deleted"

    be = _PodDiagBackend()
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    execution = _GoneExecution()
    be._sessions[sid]["execution"] = execution
    deadline = time.monotonic() + 10
    r = be.poll(sid, str(tmp_path))
    while r["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        r = be.poll(sid, str(tmp_path))
    assert r["status"] == "failed" and r["exit_code"] == 3
    assert "fabrikant pod diagnostics:" not in r["stderr_tail"]  # truncated away …
    assert "OOMKilled" in r["execution_diagnostics"] and "restartCount=1" in r["execution_diagnostics"]  # … kept here
    assert "unavailable" not in r["execution_diagnostics"]
    assert execution.calls == ["finish"]  # never re-queried after the client deleted the pod


def test_poll_pod_diagnostics_do_not_mask_prose_failure(tmp_path):
    """Regression: the k8s client appends `fabrikant pod diagnostics:` to stderr on a
    non-zero exit. `poll` must strip that block before `_parse` — `opencode_cli._parse`
    only marks a prose-only exit (`prose_failure`/`model_output`) on empty stderr, so
    the diagnostics would otherwise silently disable the prose retry/verdict salvage
    in exactly the sandboxed runs. The full stderr still lands in `stderr_tail`."""
    import json

    from fabrikant.backends.opencode_cli import OpenCodeCliBackend

    prose = '{"verdict": "approved", "findings": [], "summary": "looks good"}'
    event = json.dumps({"type": "text", "part": {"type": "text", "text": prose}})

    class _ProsePodBackend(OpenCodeCliBackend):
        """Real opencode_cli `_parse`, but the subprocess plays CLI + k8s client."""

        def _cli(self) -> str:
            return sys.executable

        def _env(self) -> dict:
            return {}

        def create_task(self, workdir, title, permissions=None):
            return OneShotCliBackend.create_task(self, workdir, title, permissions)

        def _build_cmd(self) -> list[str]:
            script = (
                "import sys; sys.stdin.read();"
                f"sys.stdout.write({event!r} + chr(10)); sys.stdout.flush();"
                "sys.stderr.write('fabrikant pod diagnostics:\\nfab-exec:\\nphase=Failed\\n"
                "sandbox: restartCount=1; state.terminated reason=OOMKilled exitCode=137\\n');"
                "sys.exit(1)"
            )
            return [sys.executable, "-c", script]

    be = _ProsePodBackend(model="lan/qwen")
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    execution = _RecordingExecution()
    be._sessions[sid]["execution"] = execution
    deadline = time.monotonic() + 10
    r = be.poll(sid, str(tmp_path))
    while r["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        r = be.poll(sid, str(tmp_path))
    assert r["status"] == "failed" and r["exit_code"] == 1
    assert r["prose_failure"] is True
    assert prose in r["model_output"]
    assert prose in r["text"] and "OOMKilled" not in r["text"]  # reason is the prose, not the diagnostics
    assert "OOMKilled" in r["execution_diagnostics"] and "restartCount=1" in r["execution_diagnostics"]
    assert "fabrikant pod diagnostics:" in r["stderr_tail"]  # full stderr kept for the tail
    assert execution.calls == ["finish"]


def test_unknown_session_partial_output_is_empty(tmp_path):
    """An unknown session has no partial output (best-effort snapshot contract)."""
    be = _EnvBackend()
    be.create_task(str(tmp_path), "t")
    assert be.partial_output("no-such-session") == {}


def test_client_diagnostics_are_recognised_by_the_backend(monkeypatch):
    """Contract between the Kubernetes client and the one-shot backend: what the client writes on
    stderr is what the backend splits off, also when the CLI itself quoted the marker before."""
    from fabrikant.k8s import client, cluster

    monkeypatch.setattr(cluster.Cluster, "pod_diagnostics", lambda self, name: f"{name}:\nphase=Failed")
    err = io.BytesIO()
    err.write(f"the CLI quoted {DIAGNOSTICS_MARKER} itself\n".encode())
    client._emit_diagnostics(cluster.Cluster(cast(Any, None), "ns"), "fab-exec", {STDERR_CHANNEL: err})
    assert _pod_diagnostics_from_stderr(err.getvalue().decode()) == "fab-exec:\nphase=Failed"


def test_reader_failure_is_raised_instead_of_returning_truncated_output():
    class _Broken:
        def read1(self, size):
            raise OSError("read failed")

        read = read1

    proc = SimpleNamespace(stdout=_Broken(), stderr=io.BytesIO(b"x"), wait=lambda: 0)
    with pytest.raises(OSError, match="read failed"):
        _PipeDrain(cast(subprocess.Popen, proc)).result()


def test_poll_running_exposes_live_partial_view(tmp_path):
    """ADR 0088: while running, `poll` exposes the cumulative-so-far text/tools/tokens
    from `_parse_partial` — live metrics must not wait for the terminal result."""

    class _LiveBackend(OneShotCliBackend):
        name = "live"

        def _cli(self) -> str:
            return sys.executable

        def _build_cmd(self) -> list[str]:
            script = (
                "import sys, time; sys.stdin.read();"
                "sys.stdout.write('hello-live\\n'); sys.stdout.flush(); time.sleep(30)"
            )
            return [sys.executable, "-c", script]

        def _parse_partial(self, out: str, err: str) -> dict:
            if "hello-live" not in out:
                return {}
            return {
                "text": "hello-live",
                "tokens": {"input": 3, "output": 1, "cache_read": 0, "cache_write": 0},
                "tools": ["shell"],
                "tool_calls": [{"tool": "shell"}],
                "bogus": "not exposed",
            }

        def _parse(self, out: str, err: str, returncode: int) -> dict:
            return {"status": "done", "text": out}

    be = _LiveBackend()
    sid = be.create_task(str(tmp_path), "t")
    be.send_prompt(sid, "prompt", str(tmp_path))
    try:
        result = {}
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = be.poll(sid, str(tmp_path))
            if result["status"] == "running" and result.get("text") == "hello-live":
                break
            time.sleep(0.05)
        assert result["status"] == "running" and result["text"] == "hello-live"
        assert result["tools"] == ["shell"] and result["tool_calls"] == [{"tool": "shell"}]
        assert result["tokens"] == {"input": 3, "output": 1, "cache_read": 0, "cache_write": 0}
        assert "bogus" not in result  # only the live-view keys are exposed
    finally:
        be.cancel(sid, str(tmp_path))


def test_exchange_execution_delegates_diagnostics_to_the_transport():
    def boom(session_id):
        raise RuntimeError("down")

    for fn, expected in ((lambda sid: f"status of {sid}", "status of s1"), (boom, ""), (None, "")):
        transport = SimpleNamespace(**({"diagnostics": fn} if fn else {}))
        execution = ExchangeExecution.__new__(ExchangeExecution)
        vars(execution).update(transport=transport, exchange=SimpleNamespace(session_id="s1"))
        assert execution.diagnostics() == expected


def test_live_partial_reparse_is_bounded_for_large_output():
    """Large outputs are re-parsed only after geometric growth (linear total work), small ones whenever they grow."""
    parses: list[int] = []

    class _Drain:
        output_bytes = 0

        def stdout_text(self):
            return "x" * self.output_bytes

        def stderr_text(self):
            return ""

    class _B(OneShotCliBackend):
        name = "bounded"

        def _parse_partial(self, out, err):
            parses.append(len(out))
            return {"tools": [str(len(out))]}

    be, drain, s = _B(), _Drain(), {}
    s["drain"] = drain
    free = be._LIVE_REPARSE_FREE_BYTES
    drain.output_bytes = 100
    be._live_partial(s)
    drain.output_bytes = 200  # small: re-parsed on every growth
    be._live_partial(s)
    assert parses == [100, 200]
    drain.output_bytes = free + 10
    be._live_partial(s)
    n = len(parses)
    drain.output_bytes += 100  # tiny growth beyond the free zone: cached view
    assert be._live_partial(s)["tools"] == [str(free + 10)]
    assert len(parses) == n
    drain.output_bytes = int((free + 10) * be._LIVE_REPARSE_GROWTH) + 1
    be._live_partial(s)
    assert len(parses) == n + 1


# --- timeout salvage of sandbox work (issue #1077) -------------------------------------------------


class _SalvageExecution:
    """Fake isolated execution recording stop_agent/finish_sandbox/finish_host/discard for salvage tests."""

    def __init__(
        self,
        *,
        stop=None,
        finish_result: bool = True,
        finish_error: Exception | None = None,
        sandbox_error: Exception | None = None,
    ):
        self.calls: list[str] = []
        self._stop = stop
        self._finish_result = finish_result
        self._finish_error = finish_error
        self._sandbox_error = sandbox_error
        self._diagnostics = ""

    def stop_agent(self, timeout: float) -> None:
        self.calls.append("stop_agent")
        if self._stop:
            self._stop()

    def finish_sandbox(self) -> bool:
        self.calls.append("finish_sandbox")
        if self._sandbox_error:
            raise self._sandbox_error
        return self._finish_result

    def finish_host(self) -> None:
        self.calls.append("finish_host")
        if self._finish_error:
            raise self._finish_error

    def discard(self) -> None:
        self.calls.append("discard")

    def diagnostics(self) -> str:
        return self._diagnostics


@pytest.fixture(autouse=True)
def _short_salvage_settle(monkeypatch):
    """Failed stops with a client that keeps running wait only briefly in these tests."""
    from fabrikant.backends import _oneshot

    monkeypatch.setattr(_oneshot, "_SALVAGE_STOP_SETTLE_S", 0.2)


class _JumpClock:
    """Stand-in for the ``time`` module of ``_oneshot``: real time plus jumps.

    A fake sandbox call that hangs jumps past the limit under test, so the limits keep their production
    values and a slow thread start on a loaded machine cannot use them up."""

    # Reads of the waiting thread after which its deadline is set: starting the wait takes at most three.
    _READS_UNTIL_POLLING = 4

    def __init__(self) -> None:
        self._offset = 0.0
        self._waiting_thread = threading.current_thread()
        self._reads = 0

    def monotonic(self) -> float:
        now = time.monotonic() + self._offset
        if threading.current_thread() is self._waiting_thread:
            self._reads += 1
        return now

    def expire(self, seconds: float) -> None:
        """Jump ahead, called by the hanging call: only once the test thread polls the deadline of its wait.

        An earlier jump could come before that deadline is computed and would then move it along."""
        polling = self._reads + self._READS_UNTIL_POLLING
        assert wait_until(lambda: self._reads >= polling, timeout=30)
        self._offset += seconds

    def __getattr__(self, name: str):
        return getattr(time, name)


@pytest.fixture
def salvage_clock(monkeypatch) -> _JumpClock:
    from fabrikant.backends import _oneshot

    clock = _JumpClock()
    monkeypatch.setattr(_oneshot, "time", clock)
    return clock


class _HangingCall:
    """A sandbox call that hangs until :meth:`finish`; ``on_start`` runs in its thread first."""

    def __init__(self, on_start=lambda: None):
        self.started = threading.Event()
        self._on_start = on_start
        self._release = threading.Event()
        self._thread: threading.Thread | None = None

    def __call__(self) -> bool:
        self._thread = threading.current_thread()
        self.started.set()
        self._on_start()
        self._release.wait(30)
        return True

    @property
    def hangs(self) -> bool:
        return self.started.is_set() and not self._release.is_set()

    def finish(self) -> None:
        """Let the abandoned call return and wait for the end of its thread."""
        self._release.set()
        if self._thread is not None:
            self._thread.join(30)
            assert not self._thread.is_alive()


def _cancel_checks_only_between_waits(monkeypatch) -> None:
    """The takeover waits never read the cancel request, so only the check before the host apply does."""
    from fabrikant.backends import _oneshot

    monkeypatch.setattr(_oneshot, "_WAIT_POLL_S", 3600.0)


def _salvage_session(tmp_path, execution, *, stop=None):
    from fabrikant import procs
    from fabrikant.backends._oneshot import _PipeDrain

    be = _EnvBackend()
    sid = be.create_task(str(tmp_path), "t")
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    procs.track(proc)
    be._sessions[sid].update(proc=proc, drain=_PipeDrain(proc), execution=execution, isolated=True)
    return be, sid, proc


def test_salvage_timeout_stops_agent_and_takes_over_result(tmp_path):
    be, sid, proc = _salvage_session(tmp_path, None)
    execution = _SalvageExecution(stop=proc.kill)
    execution._diagnostics = "pod diag"
    be._sessions[sid]["execution"] = execution
    try:
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert execution.calls == ["stop_agent", "finish_sandbox", "finish_host"]
        assert "execution" not in be._sessions[sid]
        assert be.partial_output(sid).get("execution_diagnostics") == "pod diag"
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


@pytest.mark.parametrize(
    ("stop", "finish_result", "finish_error", "needle", "host_called"),
    [
        (lambda: (_ for _ in ()).throw(sandbox.SandboxError("exec failed")), True, None, "exec failed", False),
        (None, False, None, "Bundle", False),
        (None, True, sandbox.SandboxResultRejected("Result rejected: does not descend"), "does not descend", True),
    ],
)
def test_salvage_timeout_failure_discards_with_warning(
    tmp_path, stop, finish_result, finish_error, needle, host_called
):
    execution = _SalvageExecution(stop=stop, finish_result=finish_result, finish_error=finish_error)
    be, sid, proc = _salvage_session(tmp_path, execution)
    if stop is None:
        execution._stop = proc.kill
    try:
        warning = be.salvage_timeout(sid, str(tmp_path))
        assert warning is not None and needle in warning
        assert "discard" in execution.calls
        assert ("finish_host" in execution.calls) is host_called
        assert proc.poll() is not None, "fallback must kill the client process"
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_skips_stop_when_client_already_exited(tmp_path):
    execution = _SalvageExecution(stop=lambda: pytest.fail("stop_agent must be skipped for an exited client"))
    be, sid, proc = _salvage_session(tmp_path, execution)
    proc.kill()
    proc.wait()
    try:
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert execution.calls == ["finish_sandbox", "finish_host"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_salvage_timeout_takes_over_result_when_client_exits_while_stop_fails(tmp_path):
    def stop():
        proc.kill()
        proc.wait()
        raise sandbox.SandboxError("exec failed")

    execution = _SalvageExecution(stop=stop)
    be, sid, proc = _salvage_session(tmp_path, execution)
    try:
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert execution.calls == ["stop_agent", "finish_sandbox", "finish_host"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_salvage_timeout_waits_for_client_that_delivers_after_a_failed_stop(tmp_path, monkeypatch):
    """The agent ended on its own and its result is still being copied out when the stop fails."""
    from fabrikant.backends import _oneshot

    monkeypatch.setattr(_oneshot, "_SALVAGE_STOP_SETTLE_S", 10.0)

    def stop():
        threading.Timer(0.5, proc.kill).start()
        raise sandbox.SandboxError("exec failed")

    execution = _SalvageExecution(stop=stop)
    be, sid, proc = _salvage_session(tmp_path, execution)
    try:
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert execution.calls == ["stop_agent", "finish_sandbox", "finish_host"]
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_exception_after_removal_discards_and_reraises(tmp_path, monkeypatch):
    def cancel_requested():
        raise OSError("cancel store down")

    _cancel_checks_only_between_waits(monkeypatch)
    execution = _SalvageExecution()
    be, sid, proc = _salvage_session(tmp_path, execution)
    execution._stop = lambda: (proc.kill(), proc.wait())
    try:
        with pytest.raises(OSError, match="cancel store down"):
            be.salvage_timeout(sid, str(tmp_path), cancel_requested=cancel_requested)
        assert execution.calls == ["stop_agent", "finish_sandbox", "discard"]
        assert "execution" not in be._sessions[sid]
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_failed_stop_with_running_client_discards(tmp_path):
    execution = _SalvageExecution(stop=lambda: (_ for _ in ()).throw(sandbox.SandboxError("exec failed")))
    be, sid, proc = _salvage_session(tmp_path, execution)
    try:
        warning = be.salvage_timeout(sid, str(tmp_path))
        assert warning is not None and "exec failed" in warning
        assert execution.calls == ["stop_agent", "discard"]
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_salvage_timeout_slow_stop_that_took_effect_still_takes_over_work(tmp_path, monkeypatch):
    """The stop signal arrived, only its reply is late: the client gets the full takeover limit."""
    from fabrikant.backends import _oneshot

    monkeypatch.setattr(_oneshot, "STOP_AGENT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(_oneshot, "SALVAGE_TIMEOUT_S", 2.0)
    execution = _SalvageExecution()

    def slow_stop() -> None:
        proc.kill()
        time.sleep(0.5)

    execution._stop = slow_stop
    be, sid, proc = _salvage_session(tmp_path, execution)
    try:
        started = time.monotonic()
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert time.monotonic() - started < 1.5
        assert execution.calls == ["stop_agent", "finish_sandbox", "finish_host"]
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_stop_error_at_its_time_limit_counts_as_timeout(tmp_path, monkeypatch):
    """A stop error raised when its own limit expires is a timeout, not a failure.

    The adapters enforce the same limit as the outer wait and report expiry as an ordinary error; if
    the waiting thread wakes late, the error arrives after the limit and must still get the full
    takeover wait for the client to deliver its result."""
    from fabrikant.backends import _oneshot

    monkeypatch.setattr(_oneshot, "STOP_AGENT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(_oneshot, "SALVAGE_TIMEOUT_S", 2.0)
    real_join = threading.Thread.join

    def late_join(self, timeout=None):
        if timeout is not None:
            time.sleep(timeout + 0.02)  # the waiting thread is scheduled late
        return real_join(self)

    monkeypatch.setattr(threading.Thread, "join", late_join)

    def stop_timed_out() -> None:
        time.sleep(0.06)
        raise sandbox.SandboxError("docker exec timed out")

    execution = _SalvageExecution(stop=stop_timed_out)
    be, sid, proc = _salvage_session(tmp_path, execution)
    threading.Timer(0.5, proc.kill).start()
    try:
        started = time.monotonic()
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert time.monotonic() - started >= 0.5
        assert execution.calls == ["stop_agent", "finish_sandbox", "finish_host"]
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_stop_agent_taking_too_long_falls_back(tmp_path, salvage_clock):
    from fabrikant.backends import _oneshot

    # The hanging stop uses up its own limit and the whole takeover limit.
    stop = _HangingCall(lambda: salvage_clock.expire(_oneshot.SALVAGE_TIMEOUT_S))
    execution = _SalvageExecution(stop=stop)
    be, sid, proc = _salvage_session(tmp_path, execution)
    try:
        warning = be.salvage_timeout(sid, str(tmp_path))
        assert stop.hangs, "the takeover must not wait for the stop call"
        assert warning == _t("backends._oneshot.sandbox_stop_agent_timeout")
        assert execution.calls == ["stop_agent", "discard"]
        assert proc.poll() is not None
    finally:
        stop.finish()
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_result_taking_too_long_falls_back(tmp_path, monkeypatch):
    from fabrikant.backends import _oneshot

    monkeypatch.setattr(_oneshot, "SALVAGE_TIMEOUT_S", 0.05)
    execution = _SalvageExecution()
    be, sid, proc = _salvage_session(tmp_path, execution)
    try:
        warning = be.salvage_timeout(sid, str(tmp_path))
        assert warning == _t("backends._oneshot.sandbox_result_timeout")
        assert execution.calls == ["stop_agent", "discard"]
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_sandbox_finish_taking_too_long_falls_back_without_host_apply(tmp_path, salvage_clock):
    from fabrikant.backends import _oneshot

    finish = _HangingCall(lambda: salvage_clock.expire(_oneshot.SALVAGE_TIMEOUT_S))

    class _HangingFinish(_SalvageExecution):
        def finish_sandbox(self) -> bool:
            self.calls.append("finish_sandbox")
            return finish()

    execution = _HangingFinish()
    be, sid, proc = _salvage_session(tmp_path, execution)
    execution._stop = proc.kill
    try:
        warning = be.salvage_timeout(sid, str(tmp_path))
        assert finish.hangs, "the takeover must not wait for the sandbox finish"
        assert warning == _t("backends._oneshot.sandbox_result_timeout")
        assert execution.calls == ["stop_agent", "finish_sandbox", "discard"]
        finish.finish()  # the abandoned sandbox-finish thread finishes after the fallback
        assert "finish_host" not in execution.calls
    finally:
        finish.finish()
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_cancel_before_host_apply_discards(tmp_path, monkeypatch):
    _cancel_checks_only_between_waits(monkeypatch)
    execution = _SalvageExecution()
    be, sid, proc = _salvage_session(tmp_path, execution)
    execution._stop = lambda: (proc.kill(), proc.wait())
    try:
        assert be.salvage_timeout(sid, str(tmp_path), cancel_requested=lambda: True) is None
        assert execution.calls == ["stop_agent", "finish_sandbox", "discard"]
        assert "finish_host" not in execution.calls
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_cancel_during_client_wait_discards_immediately(tmp_path, monkeypatch):
    """A cancel during the wait for the client ends it at once and applies nothing."""
    from fabrikant import cancellation
    from fabrikant.backends import _oneshot

    monkeypatch.setattr(_oneshot, "SALVAGE_TIMEOUT_S", 10.0)
    monkeypatch.setattr(cancellation, "POLL_INTERVAL_S", 0.05)
    execution = _SalvageExecution(stop=lambda: None)
    be, sid, proc = _salvage_session(tmp_path, execution)
    try:
        started = time.monotonic()
        warning = be.salvage_timeout(
            sid,
            str(tmp_path),
            cancel_requested=lambda: time.monotonic() - started >= 0.1,
        )
        assert warning is None
        assert time.monotonic() - started < 1.0
        assert execution.calls == ["stop_agent", "discard"]
        assert "finish_sandbox" not in execution.calls and "finish_host" not in execution.calls
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_captures_diagnostics_before_finish(tmp_path):
    """Diagnostics are captured before finish_sandbox can delete the sandbox, not after it."""

    class _OrderedDiagnostics(_SalvageExecution):
        def diagnostics(self) -> str:
            self.calls.append("diagnostics")
            return "pod diag"

    execution = _OrderedDiagnostics()
    be, sid, proc = _salvage_session(tmp_path, execution)
    execution._stop = proc.kill
    try:
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert execution.calls == ["stop_agent", "diagnostics", "finish_sandbox", "finish_host"]
        assert be.partial_output(sid).get("execution_diagnostics") == "pod diag"
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_cancel_during_slow_stop_discards_immediately(tmp_path, monkeypatch):
    """A cancel noticed while stop_agent is still running ends the takeover without finishing."""
    from fabrikant import cancellation
    from fabrikant.backends import _oneshot

    monkeypatch.setattr(_oneshot, "SALVAGE_TIMEOUT_S", 10.0)
    monkeypatch.setattr(_oneshot, "STOP_AGENT_TIMEOUT_S", 5.0)
    monkeypatch.setattr(cancellation, "POLL_INTERVAL_S", 0.05)
    started = time.monotonic()
    execution = _SalvageExecution(stop=lambda: time.sleep(0.5))
    be, sid, proc = _salvage_session(tmp_path, execution)
    try:
        warning = be.salvage_timeout(
            sid,
            str(tmp_path),
            cancel_requested=lambda: time.monotonic() - started >= 0.1,
        )
        assert warning is None
        assert time.monotonic() - started < 1.0
        assert execution.calls == ["stop_agent", "discard"]
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_cancel_during_result_wait_discards_immediately(tmp_path, monkeypatch):
    """A cancel while the sandbox is finishing the result ends that wait without host apply."""
    from fabrikant import cancellation
    from fabrikant.backends import _oneshot

    monkeypatch.setattr(_oneshot, "SALVAGE_TIMEOUT_S", 10.0)
    monkeypatch.setattr(cancellation, "POLL_INTERVAL_S", 0.05)
    finish = _HangingCall()

    class _HangingFinish(_SalvageExecution):
        def finish_sandbox(self) -> bool:
            self.calls.append("finish_sandbox")
            return finish()

    execution = _HangingFinish()
    be, sid, proc = _salvage_session(tmp_path, execution)
    execution._stop = proc.kill
    try:
        # Canceled once the finish runs; without the cancel the wait would end with a timeout warning.
        assert be.salvage_timeout(sid, str(tmp_path), cancel_requested=finish.started.is_set) is None
        assert finish.hangs, "the cancel must not wait for the sandbox finish"
        assert execution.calls == ["stop_agent", "finish_sandbox", "discard"]
        finish.finish()  # the abandoned finish thread finishes after the fallback
        assert "finish_host" not in execution.calls
    finally:
        finish.finish()
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_cancel_during_takeover_discards_before_host_apply(tmp_path):
    class _CancelDuringSandbox(_SalvageExecution):
        canceled = False

        def finish_sandbox(self):
            result = super().finish_sandbox()
            self.canceled = True
            return result

    execution = _CancelDuringSandbox()
    be, sid, proc = _salvage_session(tmp_path, execution)
    execution._stop = proc.kill
    try:
        assert be.salvage_timeout(sid, str(tmp_path), cancel_requested=lambda: execution.canceled) is None
        assert execution.calls == ["stop_agent", "finish_sandbox", "discard"]
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_cancel_during_host_apply_does_not_abandon_it(tmp_path):
    class _CancelDuringHost(_SalvageExecution):
        canceled = False

        def finish_host(self):
            super().finish_host()
            self.canceled = True

    execution = _CancelDuringHost()
    be, sid, proc = _salvage_session(tmp_path, execution)
    execution._stop = proc.kill
    try:
        assert be.salvage_timeout(sid, str(tmp_path), cancel_requested=lambda: execution.canceled) is None
        assert execution.calls == ["stop_agent", "finish_sandbox", "finish_host"]
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_host_apply_is_not_bounded_by_salvage_timeout(tmp_path, monkeypatch):
    # Deterministic clock instead of real delays: the host apply burns
    # far past the salvage deadline and must still run to completion
    # (it takes no timeout and runs in the calling thread). The
    # previous version used a 0.05 s real budget, so thread-start
    # jitter under pytest -n 4 on a 2-vCPU node flaked the sandbox
    # phase before finish_host was ever reached. The clock must not be
    # advanced inside finish_sandbox: it runs in the bounded worker
    # thread, and _wait_until polls monotonic() against the deadline,
    # so a jump there would race the worker's exit.
    from types import SimpleNamespace

    from fabrikant.backends import _oneshot

    clock = [1000.0]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep, time=time.time)
    monkeypatch.setattr(_oneshot, "time", fake_time)
    monkeypatch.setattr(_oneshot, "SALVAGE_TIMEOUT_S", 60.0)

    class _PastDeadlineExecution(_SalvageExecution):
        host_thread = None

        def finish_host(self):
            # The host apply itself runs far past the salvage deadline:
            # it takes no timeout, so nothing may cut it short. It must
            # also run in the calling thread — a bounded call would run
            # in a worker thread and could be abandoned halfway.
            clock[0] += 120.0
            self.host_thread = threading.current_thread()
            return super().finish_host()

    execution = _PastDeadlineExecution()
    be, sid, proc = _salvage_session(tmp_path, execution)
    execution._stop = proc.kill
    try:
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert execution.calls == ["stop_agent", "finish_sandbox", "finish_host"]
        assert execution.host_thread is threading.current_thread()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_execution_without_split_finish_is_canceled_without_wait(tmp_path):
    class _OnePhase(_SalvageExecution):
        finish_sandbox = None  # type: ignore[assignment]
        finish_host = None  # type: ignore[assignment]

        def finish(self) -> bool:
            self.calls.append("finish")
            return True

    execution = _OnePhase()
    be, sid, proc = _salvage_session(tmp_path, execution)
    execution._stop = proc.kill
    try:
        started = time.monotonic()
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert time.monotonic() - started < 1.0
        assert execution.calls == ["discard"]
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_execution_with_only_stop_agent_is_canceled_without_wait(tmp_path):
    class _StopOnly:
        def __init__(self):
            self.calls: list[str] = []

        def stop_agent(self, timeout: float) -> None:
            self.calls.append("stop_agent")

        def discard(self) -> None:
            self.calls.append("discard")

    execution = _StopOnly()
    be, sid, proc = _salvage_session(tmp_path, execution)
    try:
        started = time.monotonic()
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert time.monotonic() - started < 1.0
        assert execution.calls == ["discard"]
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_discard_taking_too_long_is_bounded(tmp_path, salvage_clock, caplog):
    from fabrikant.backends import _oneshot

    discard = _HangingCall(lambda: salvage_clock.expire(_oneshot.STOP_AGENT_TIMEOUT_S))

    class _HangingDiscard(_SalvageExecution):
        def discard(self) -> None:
            self.calls.append("discard")
            discard()

    execution = _HangingDiscard(stop=lambda: (_ for _ in ()).throw(sandbox.SandboxError("exec failed")))
    be, sid, proc = _salvage_session(tmp_path, execution)
    try:
        with caplog.at_level(logging.WARNING):
            warning = be.salvage_timeout(sid, str(tmp_path))
        assert discard.hangs, "the takeover must not wait for the discard"
        assert warning is not None and "exec failed" in warning
        assert execution.calls == ["stop_agent", "discard"]
        assert _t("backends._oneshot.sandbox_discard_timeout") in caplog.text
    finally:
        discard.finish()
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_without_sandbox_keeps_host_behavior(tmp_path):
    be, sid, proc = _salvage_session(tmp_path, _SalvageExecution())
    be._sessions[sid]["isolated"] = False
    try:
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_docker_runtime_stop_agent_execs_the_entrypoint_signal(monkeypatch):
    from fabrikant.execution import docker
    from fabrikant.execution.docker import DockerRuntime

    calls = []

    def _run(argv, **kw):
        calls.append((argv, kw))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(docker.subprocess, "run", _run)
    DockerRuntime().stop_agent("sid-1", 3.0)
    argv, kw = calls[0]
    assert argv == ["docker", "exec", sandbox.container_name("sid-1"), "sh", "-c", sandbox.STOP_AGENT_SCRIPT]
    assert kw["timeout"] == 3.0


def test_docker_runtime_stop_agent_failure_raises(monkeypatch):
    from fabrikant.execution import docker
    from fabrikant.execution.docker import DockerRuntime

    monkeypatch.setattr(
        docker.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "no such container"),
    )
    with pytest.raises(sandbox.SandboxError, match="no such container"):
        DockerRuntime().stop_agent("sid-1", 3.0)


def test_exchange_execution_stop_agent_requires_transport_capability(tmp_path):
    from fabrikant.execution.exchange import ExchangeExecution

    marker = cast(sandbox.Exchange, SimpleNamespace(session_id="sid-x", tmpdir=tmp_path))
    execution = ExchangeExecution(
        exchange=marker, top=str(tmp_path), transport=cast(Any, object()), argv=[], env={}, cwd=""
    )
    with pytest.raises(sandbox.SandboxError):
        execution.stop_agent(1.0)


def test_exchange_execution_satisfies_execution_and_salvageable_capabilities(tmp_path):
    from fabrikant.execution.exchange import ExchangeExecution
    from fabrikant.execution.port import Execution, SalvageableExecution

    marker = cast(sandbox.Exchange, SimpleNamespace(session_id="sid-x", tmpdir=tmp_path))
    execution = ExchangeExecution(
        exchange=marker, top=str(tmp_path), transport=cast(Any, object()), argv=[], env={}, cwd=""
    )
    assert isinstance(execution, Execution)
    assert isinstance(execution, SalvageableExecution)


def test_exchange_execution_finish_discards_exchange_when_stop_fails(tmp_path):
    exchange_dir = tmp_path / "exchange-dir"
    exchange_dir.mkdir()
    ex = sandbox.Exchange(tmpdir=exchange_dir, base="", ref="refs/x", session_id="sid")
    transport = SimpleNamespace(stop=lambda sid: (_ for _ in ()).throw(OSError("down")))
    execution = ExchangeExecution(
        exchange=ex, top=str(tmp_path), transport=cast(Any, transport), argv=[], env={}, cwd=str(tmp_path)
    )
    with pytest.raises(sandbox.SandboxError, match="down"):
        execution.finish()
    assert not exchange_dir.exists()


def test_salvage_timeout_without_client_process_takes_over_result(tmp_path):
    execution = _SalvageExecution()
    be, sid, proc = _salvage_session(tmp_path, execution)
    be._sessions[sid]["proc"] = None
    try:
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert execution.calls == ["stop_agent", "finish_sandbox", "finish_host"]
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_unknown_session_and_missing_execution(tmp_path):
    be = _EnvBackend()
    assert be.salvage_timeout("missing", str(tmp_path)) is None
    be, sid, proc = _salvage_session(tmp_path, None)
    be._sessions[sid]["execution"] = None
    try:
        assert be.salvage_timeout(sid, str(tmp_path)) is None
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_salvage_timeout_swallows_discard_errors(tmp_path, caplog):
    class _BadDiscard(_SalvageExecution):
        def discard(self) -> None:
            self.calls.append("discard")
            raise OSError("gone")

    execution = _BadDiscard(stop=lambda: (_ for _ in ()).throw(sandbox.SandboxError("exec failed")))
    be, sid, proc = _salvage_session(tmp_path, execution)
    try:
        with caplog.at_level(logging.WARNING):
            warning = be.salvage_timeout(sid, str(tmp_path))
        assert warning is not None and "exec failed" in warning
        assert execution.calls == ["stop_agent", "discard"]
        assert _t("backends._oneshot.sandbox_discard_failed", error="gone") in caplog.text
        assert "gone" in caplog.text
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_docker_runtime_stop_agent_timeout_and_os_error_raise(monkeypatch):
    from fabrikant.execution import docker
    from fabrikant.execution.docker import DockerRuntime

    def _timeout(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 3.0)

    monkeypatch.setattr(docker.subprocess, "run", _timeout)
    with pytest.raises(sandbox.SandboxError):
        DockerRuntime().stop_agent("sid-1", 3.0)
    monkeypatch.setattr(docker.subprocess, "run", lambda argv, **kw: (_ for _ in ()).throw(OSError("no docker")))
    with pytest.raises(sandbox.SandboxError, match="no docker"):
        DockerRuntime().stop_agent("sid-1", 3.0)


def test_one_shot_streams_output_to_a_sink_and_redacts_a_split_secret(tmp_path):
    from fabrikant.live_output import LiveOutput
    from fabrikant.secrets import REDACTED, register_secret, unregister_secret

    secret = "oneshot-live-secret-123456"
    register_secret(secret)

    class _Streaming(OneShotCliBackend):
        name = "streaming"

        def _cli(self) -> str:
            return sys.executable

        def _build_cmd(self) -> list[str]:
            first, rest = secret[:10], secret[10:]
            script = (
                "import sys, time; sys.stdin.read();"
                f"sys.stdout.write('ready {first}'); sys.stdout.flush(); time.sleep(0.05);"
                f"sys.stdout.write('{rest}\\n'); sys.stdout.flush()"
            )
            return [sys.executable, "-c", script]

        def _parse(self, out: str, err: str, returncode: int) -> dict:
            return {"status": "done" if returncode == 0 else "failed", "text": out}

    be = _Streaming()
    sid = be.create_task(str(tmp_path), "t")
    lines: list[str] = []
    be.set_output_sink(sid, LiveOutput(lines.append))
    try:
        be.send_prompt(sid, "prompt", str(tmp_path))
        deadline = time.monotonic() + _POLL_DEADLINE_S
        res = be.poll(sid, str(tmp_path))
        while res["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
            res = be.poll(sid, str(tmp_path))
    finally:
        unregister_secret(secret)
    assert res["status"] == "done"
    joined = "\n".join(lines)
    assert "ready" in joined and secret not in joined and REDACTED in joined
    assert all(secret[:10] not in line for line in lines)


def test_one_shot_flushes_a_partial_line_on_cancel_and_unknown_sink_is_ignored(tmp_path):
    from fabrikant.live_output import LiveOutput

    class _Partial(OneShotCliBackend):
        name = "partial"

        def _cli(self) -> str:
            return sys.executable

        def _build_cmd(self) -> list[str]:
            script = "import sys, time; sys.stdin.read(); sys.stdout.write('partial-no-newline'); sys.stdout.flush(); time.sleep(30)"
            return [sys.executable, "-c", script]

        def _parse(self, out: str, err: str, returncode: int) -> dict:
            return {"status": "done", "text": out}

    be = _Partial()
    be.set_output_sink("unknown-session", LiveOutput(lambda line: None))  # no-op for unknown sessions
    sid = be.create_task(str(tmp_path), "t")
    lines: list[str] = []
    sink = LiveOutput(lines.append)
    be.set_output_sink(sid, sink)
    try:
        be.send_prompt(sid, "prompt", str(tmp_path))
        assert _wait_for(lambda: bool(be.partial_output(sid).get("stdout_tail")))
    finally:
        be.cancel(sid, str(tmp_path))
    assert "partial-no-newline" in lines
    be._flush_output({"output": sink})  # fallback path without a drain, idempotent
