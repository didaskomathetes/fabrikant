"""Contract suite of the sandbox runtime port (ADR 0075 decision 12, ``fabrikant.execution.port``).

Every adapter runs the same cases through the real callers (``execution.runner.run``, which shell steps
use, ``sandbox.run_shell`` and a one-shot agent backend). Targets (tests/sandbox_runtimes.py): ``host``
(the host adapter), ``host-exchange`` (the exchange without a container) and ``docker`` (marker ``docker``,
needs the stub image); further adapters register their target there.

    docker build -t fabrikant-sandbox-stub tests/sandbox_stub
    FABRIKANT_TEST_SANDBOX_IMAGE=fabrikant-sandbox-stub uv run pytest -m docker tests/test_sandbox_runtime_contract.py

Cases marked "isolated" check what only the exchange does (what comes back is checked, a missing result is
an error); the host works in the worktree itself and has neither.
"""

from __future__ import annotations

import os
import select
import subprocess
import threading
import time
from pathlib import Path

import pytest
from sandbox_runtimes import HOST_EXCHANGE_RUNTIME, TARGETS, HostExchangeRuntime, Target, target_params

from fabrikant import procs, sandbox
from fabrikant.backends import OneShotCliBackend
from fabrikant.cancellation import RunCanceled
from fabrikant.execution import ExecutionRequest, SandboxRuntime, create_runtime, runtime_for
from fabrikant.execution import registry as runtime_registry
from fabrikant.execution.port import EX_UNAVAILABLE
from fabrikant.execution.runner import run
from fabrikant.live_output import LiveOutput
from fabrikant.runmodel import FailureKind

_POLL_DEADLINE_S = 120.0
_SLEEP_LONG = "sleep 600"
_STOP_SETTLE_S = 20.0  # the Kubernetes runtime's stop looks again after a few seconds


@pytest.fixture(params=target_params())
def target(request, monkeypatch) -> Target:
    """Configure the environment for one runtime adapter."""
    tgt = TARGETS[request.param]
    tgt.configure(monkeypatch)
    return tgt


def _runtime(target: Target) -> SandboxRuntime:
    return runtime_for(target.isolated)


def _sh(cwd: Path, *cmd: str) -> str:
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    _sh(wt, "git", "init", "-q", "-b", "main")
    _sh(wt, "git", "config", "user.name", "t")
    _sh(wt, "git", "config", "user.email", "t@t")
    (wt / "a.txt").write_text("one\n")
    _sh(wt, "git", "add", "-A")
    _sh(wt, "git", "commit", "-q", "-m", "init")
    return wt


def _request(session_id: str, cmd: str, workdir: Path, env: dict[str, str] | None = None, helpers=()):
    return ExecutionRequest(
        session_id=session_id,
        cmd=("sh", "-c", cmd),
        workdir=str(workdir),
        env={"PATH": os.environ["PATH"], **(env or {})},
        helper_files=tuple(helpers),
        shell_step=True,
        extra_refs=sandbox.default_branch_refs(str(workdir)),
    )


def _run(target: Target, session_id: str, cmd: str, workdir: Path, timeout: float = 0, output=None, **kw):
    req = _request(session_id, cmd, workdir, **kw)
    return run(_runtime(target), req, timeout or target.startup_s + 60, stdin=subprocess.DEVNULL, output=output)


def _no_exchange_left(repo: Path) -> bool:
    return "refs/fabrikant/sandbox" not in _sh(repo, "git", "for-each-ref")


def _assert_stopped(target: Target, session_id: str) -> None:
    """Nothing of the execution is left once its stop has settled (a stop may look again for a late pod)."""
    if target.name == HOST_EXCHANGE_RUNTIME:
        assert session_id in HostExchangeRuntime.stopped
    deadline = time.monotonic() + _STOP_SETTLE_S
    while (left := target.leftovers(session_id)) and time.monotonic() < deadline:
        time.sleep(0.5)
    assert left == []
    _runtime(target).stop(session_id)  # idempotent


# ── what every runtime shares ──


def test_adapter_satisfies_the_port(target):
    runtime = _runtime(target)
    assert isinstance(runtime, SandboxRuntime)
    assert runtime.name == target.name and runtime.isolated is target.isolated
    assert runtime.diagnose() is None


def test_exit_code_output_and_changes_come_back(target, repo):
    cmd = "cat a.txt; echo to-stderr >&2; echo two >> a.txt; echo new > b.txt; exit 3"
    p = _run(target, "contract-exit", cmd, repo)
    assert p.returncode == 3
    assert p.stdout == "one\n" and "to-stderr" in p.stderr
    assert (repo / "a.txt").read_text() == "one\ntwo\n" and (repo / "b.txt").read_text() == "new\n"
    assert _no_exchange_left(repo)


def test_a_quiet_command_stays_quiet(target, repo):
    """The runtime adds nothing to the command's output, e.g. no git message from the exchange when
    nothing is carried ("Nothing specified, nothing added.", #149)."""
    p = _run(target, "contract-quiet", "true", repo)
    assert (p.returncode, p.stdout, p.stderr) == (0, "", "")


def test_env_values_reach_the_command_but_not_the_argv(target, repo):
    secret = "contract-secret-value"
    execution = _runtime(target).start(_request("contract-argv", "true", repo, {"CONTRACT_TOKEN": secret}))
    try:
        assert not any(secret in arg for arg in execution.argv)
    finally:
        execution.discard()
    p = _run(target, "contract-env", 'printf %s "$CONTRACT_TOKEN"', repo, env={"CONTRACT_TOKEN": secret})
    assert p.stdout == secret


def test_env_values_keep_quotes_newlines_and_unicode(target, repo):
    value = "a 'single' \"double\" $(not run) `nor this` \\ back\nsecond line\tünïcödé €"
    p = _run(target, "contract-env-values", 'printf %s "$CONTRACT_VALUE"', repo, env={"CONTRACT_VALUE": value})
    assert p.stdout == value


def test_subdirectory_and_helper_file(target, repo, tmp_path):
    (repo / "pkg").mkdir()
    (repo / "pkg" / "m.txt").write_text("m\n")
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "pkg")
    helper_dir = tmp_path / "spec" / "scripts"
    helper_dir.mkdir(parents=True)
    helper = helper_dir / "check.sh"
    helper.write_text("echo helper-ran\n")
    p = _run(target, "contract-sub", f'basename "$PWD"; sh {helper}; echo x > made.txt', repo / "pkg", helpers=[helper])
    assert p.returncode == 0, p.stderr
    assert p.stdout.splitlines() == ["pkg", "helper-ran"]
    assert (repo / "pkg" / "made.txt").read_text() == "x\n"


def test_remote_default_branch_is_available(target, repo):
    _sh(repo, "git", "update-ref", "refs/remotes/origin/main", "HEAD")
    p = _run(target, "contract-ref", "git rev-parse -q --verify origin/main >/dev/null && echo base-ok", repo)
    assert p.stdout.strip() == "base-ok", p.stderr


def test_output_is_forwarded_while_the_command_runs(target, repo):
    """The client forwards output as it is written, not when the command ends (ADR 0075 decision 3)."""
    execution = _runtime(target).start(_request("contract-stream", f"echo started; {_SLEEP_LONG}", repo))
    proc = subprocess.Popen(
        execution.argv,
        cwd=execution.cwd,
        env=execution.env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert proc.stdout is not None
        ready, _, _ = select.select([proc.stdout], [], [], target.startup_s + 30)
        assert ready, "no output while the command was running"
        assert proc.stdout.readline() == b"started\n"
        assert proc.poll() is None  # the command is still sleeping
    finally:
        procs.kill_group(proc)
        proc.wait()
        execution.discard()
    _assert_stopped(target, "contract-stream")
    assert _no_exchange_left(repo)


def test_output_before_a_timeout_is_kept(target, repo):
    cmd = f"echo before; echo err-before >&2; touch started; {_SLEEP_LONG}"
    streamed: list[str] = []
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        _run(target, "contract-timeout", cmd, repo, timeout=target.timeout_probe_s, output=LiveOutput(streamed.append))
    assert b"before" in (exc.value.output or b"") and b"err-before" in (exc.value.stderr or b""), (
        f"no output within timeout_probe_s={target.timeout_probe_s}: output lost, or the start was slower than that"
    )
    assert "before" in streamed and "err-before" in streamed  # live sink keeps partial output too (ADR 0081)
    _assert_stopped(target, "contract-timeout")
    assert _no_exchange_left(repo)
    # An isolated execution's changes are discarded on timeout; on the host they are already there.
    assert (repo / "started").exists() is (not target.isolated)


class _CatBackend(OneShotCliBackend):
    """Agent stand-in: writes its prompt into the worktree and answers on stdout."""

    name = "contract-cat"

    def _cli(self) -> str:
        return "sh"

    def _build_cmd(self) -> list[str]:
        return ["sh", "-c", "cat > prompt.txt; echo answered"]

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        return {"status": "done" if returncode == 0 else "failed", "text": out}


def _poll_until_done(be: OneShotCliBackend, sid: str, repo: Path) -> dict:
    deadline = time.monotonic() + _POLL_DEADLINE_S
    res = be.poll(sid, str(repo))
    while res["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.1)
        res = be.poll(sid, str(repo))
    return res


def test_output_is_streamed_to_the_run_log_while_running_and_on_cancel(target, repo):
    """The run-log sink receives lines while the command runs, and a cancel flushes what remains."""
    streamed: list[str] = []
    ready = threading.Event()

    def emit(line: str) -> None:
        streamed.append(line)
        if line == "started":
            ready.set()

    cancelled = threading.Event()
    error: list[BaseException] = []

    def live_worker() -> None:
        try:
            run(
                _runtime(target),
                _request("contract-live-log", f"echo started; {_SLEEP_LONG}", repo),
                target.startup_s + 60,
                stdin=subprocess.DEVNULL,
                cancel=cancelled.is_set,
                output=LiveOutput(emit),
            )
        except BaseException as exc:  # noqa: BLE001 - asserted below
            error.append(exc)

    thread = threading.Thread(target=live_worker, daemon=True)
    thread.start()
    try:
        assert ready.wait(target.startup_s + 30), "no output reached the live sink while the command was running"
        assert thread.is_alive(), "the command had already ended when its first line arrived"
        cancelled.set()
        thread.join(target.startup_s + 30)
        assert not thread.is_alive()
        assert any(isinstance(exc, RunCanceled) for exc in error), error
        assert "started" in streamed
    finally:
        if thread.is_alive():
            cancelled.set()
            thread.join(5)
        _runtime(target).stop("contract-live-log")
    _assert_stopped(target, "contract-live-log")


def test_agent_output_is_streamed_while_running(target, repo):
    """A one-shot CLI agent's stdout reaches the live sink before the process ends, also on cancel."""

    class _Streaming(_CatBackend):
        def _build_cmd(self) -> list[str]:
            return ["sh", "-c", f"cat >/dev/null; echo ready; {_SLEEP_LONG}"]

    streamed: list[str] = []
    ready = threading.Event()

    def emit(line: str) -> None:
        streamed.append(line)
        if line == "ready":
            ready.set()

    be = _Streaming()
    sid = be.create_task(str(repo), "t")
    be.set_output_sink(sid, LiveOutput(emit))
    try:
        be.send_prompt(sid, "x", str(repo))
        assert ready.wait(target.startup_s + 30), "no agent output reached the live sink while running"
        assert be.poll(sid, str(repo))["status"] == "running"
    finally:
        be.cancel(sid, str(repo))
    assert "ready" in streamed
    _assert_stopped(target, sid)
    assert _no_exchange_left(repo)


def test_agent_stdin_stdout_and_result(target, repo):
    be = _CatBackend()
    sid = be.create_task(str(repo), "t")
    be.send_prompt(sid, "the prompt", str(repo))
    res = _poll_until_done(be, sid, repo)
    assert res["status"] == "done", res
    assert res["text"].strip() == "answered"
    assert (repo / "prompt.txt").read_text() == "the prompt"
    assert _no_exchange_left(repo)


def test_agent_in_a_subdirectory(target, repo):
    """Unchanged by the port: on the host the agent runs in its working directory; an isolated runtime
    refuses a session that does not start in the worktree root, before anything runs."""
    (repo / "pkg").mkdir()
    (repo / "pkg" / "keep.txt").write_text("k\n")
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "pkg")
    be = _CatBackend()
    sid = be.create_task(str(repo / "pkg"), "t")
    if target.isolated:
        with pytest.raises(sandbox.SandboxError, match=r"wt/pkg"):
            be.send_prompt(sid, "sub prompt", str(repo / "pkg"))
        assert not (repo / "pkg" / "prompt.txt").exists()
    else:
        be.send_prompt(sid, "sub prompt", str(repo / "pkg"))
        res = _poll_until_done(be, sid, repo / "pkg")
        assert res["status"] == "done", res
        assert (repo / "pkg" / "prompt.txt").read_text() == "sub prompt"
    assert not (repo / "prompt.txt").exists()
    assert _no_exchange_left(repo)


_MISSING_CLI = "fabrikant-contract-no-such-cli"


class _MissingCli(_CatBackend):
    """An agent whose CLI exists nowhere."""

    def _cli(self) -> str:
        return _MISSING_CLI

    def _build_cmd(self) -> list[str]:
        return [_MISSING_CLI]


def test_programs_are_looked_up_where_the_command_runs(target):
    """The host's PATH answers for the host only; an isolated runtime never asks it (ADR 0075)."""
    runtime = _runtime(target)
    if target.isolated:
        assert runtime.has_program("sh") is None and runtime.has_program(_MISSING_CLI) is None
    else:
        assert runtime.has_program("sh") is True and runtime.has_program(_MISSING_CLI) is False


def test_a_missing_agent_cli_is_an_environment_failure(target, repo):
    """On the host the health gate finds it; isolated, the execution does (exit 127) and says so."""
    be = _MissingCli()
    if not target.isolated:
        problem = be.diagnose()
        assert not be.health() and problem and _MISSING_CLI in problem
        assert be.unhealthy_kind() is FailureKind.ENVIRONMENT
        return
    assert be.health() and be.diagnose() is None
    sid = be.create_task(str(repo), "t")
    be.send_prompt(sid, "p", str(repo))
    res = _poll_until_done(be, sid, repo)
    assert res["status"] == "failed" and res["failure_kind"] == FailureKind.ENVIRONMENT.value, res
    assert _MISSING_CLI in res["text"] and sandbox.IMAGE_VAR in res["text"] and res["exit_code"] == 127
    assert _no_exchange_left(repo)


def test_agent_cancel_stops_the_execution(target, repo):
    class _Sleeper(_CatBackend):
        def _build_cmd(self) -> list[str]:
            return ["sh", "-c", f"cat >/dev/null; {_SLEEP_LONG}"]

    be = _Sleeper()
    sid = be.create_task(str(repo), "t")
    be.send_prompt(sid, "x", str(repo))
    time.sleep(1)
    be.cancel(sid, str(repo))
    assert _no_exchange_left(repo)
    _assert_stopped(target, sid)
    assert _poll_until_done(be, sid, repo)["status"] != "running"


def test_agent_stop_takes_over_work_on_a_real_sandbox(target, repo):
    """Stopping only the agent in a real container/pod lets the entrypoint export its changes."""
    if target.name not in ("docker", "kubernetes"):
        pytest.skip("only the real isolated runtimes can stop the agent alone")

    class _Stoppable(_CatBackend):
        def _build_cmd(self) -> list[str]:
            return ["sh", "-c", f"cat >/dev/null; echo kept > kept.txt; echo ready; {_SLEEP_LONG}"]

    be = _Stoppable()
    sid = be.create_task(str(repo), "t")
    be.send_prompt(sid, "x", str(repo))
    deadline = time.monotonic() + target.startup_s + 60
    while "ready" not in str(be.partial_output(sid).get("stdout_tail") or "") and time.monotonic() < deadline:
        time.sleep(0.1)
    assert "ready" in str(be.partial_output(sid).get("stdout_tail") or ""), "agent did not start"
    try:
        assert be.salvage_timeout(sid, str(repo)) is None
        assert (repo / "kept.txt").read_text() == "kept\n"
        assert _no_exchange_left(repo)
    finally:
        be.cancel(sid, str(repo))
    _assert_stopped(target, sid)


# ── isolated runtimes only: the exchange ──


@pytest.fixture
def isolated(target) -> Target:
    if not target.isolated:
        pytest.skip("the host works in the worktree itself: no exchange")
    return target


def test_missing_result_is_a_sandbox_error_not_an_outcome(isolated, repo):
    with pytest.raises(sandbox.SandboxError):
        sandbox.run_shell("contract-noresult", "rm -rf .git; exit 1", str(repo), {}, timeout=isolated.startup_s + 60)
    assert _no_exchange_left(repo)


def test_no_result_with_the_unavailable_code_is_transient(isolated, repo):
    """Exit EX_UNAVAILABLE without a result: the runtime could not be reached, a retry may succeed."""
    with pytest.raises(sandbox.SandboxUnavailable):
        _run(isolated, "contract-unavailable", f"rm -rf .git; exit {EX_UNAVAILABLE}", repo)
    assert _no_exchange_left(repo)


def test_the_result_goes_through_the_exchange_checks(isolated, repo):
    """A path with a `.git` component never reaches the worktree: the shared exchange code rejects it."""
    cmd = "mkdir -p sub/.git && echo x > sub/.git/config && echo kept > kept.txt"
    sandbox.run_shell("contract-gitpath", cmd, str(repo), {}, timeout=isolated.startup_s + 60)
    assert not (repo / "sub" / ".git").exists() and (repo / "kept.txt").read_text() == "kept\n"


def test_run_shell_uses_the_configured_runtime(isolated, repo):
    p = sandbox.run_shell("contract-run-shell", "echo hi", str(repo), {}, timeout=isolated.startup_s + 60)
    assert p.stdout == "hi\n" and create_runtime().name == isolated.name


def _other_repo(tmp_path: Path) -> Path:
    """A second repository on the host that the exchange must never bundle."""
    other = tmp_path / "other"
    other.mkdir()
    _sh(other, "git", "init", "-q", "-b", "main")
    _sh(other, "git", "config", "user.name", "t")
    _sh(other, "git", "config", "user.email", "t@t")
    (other / "private.txt").write_text("private\n")
    _sh(other, "git", "add", "-A")
    _sh(other, "git", "commit", "-q", "-m", "init")
    return other


def test_agent_workdir_link_to_another_repo_root_is_rejected(isolated, repo, tmp_path):
    """The agent variant: a session whose workdir is a link to another repository's root must not bundle
    that repository. The guard runs on the request's workdir, before the worktree root is resolved."""
    other = _other_repo(tmp_path)
    (repo / "to-other").symlink_to(other)
    req = ExecutionRequest(
        session_id="contract-agent-link",
        cmd=("sh", "-c", "true"),
        workdir=str(repo / "to-other"),
        env={"PATH": os.environ["PATH"]},
        shell_step=False,
    )
    with pytest.raises(sandbox.SandboxError, match="symlink|Symlink"):
        _runtime(isolated).start(req)
    assert _no_exchange_left(repo)


def test_shell_workdir_link_out_of_the_worktree_is_rejected_at_start(isolated, repo, tmp_path):
    """The exchange entry point guards the request's workdir before `worktree_root` resolves a link to
    another repository (whose root the exchange would otherwise bundle)."""
    other = _other_repo(tmp_path)
    (repo / "to-other").symlink_to(other)
    req = _request("contract-shell-link", "true", repo / "to-other")
    with pytest.raises(sandbox.SandboxError, match="symlink|Symlink"):
        _runtime(isolated).start(req)
    assert _no_exchange_left(repo)


# ── registry ──


def test_not_isolated_is_the_host_whatever_is_configured(monkeypatch):
    monkeypatch.setenv(runtime_registry.RUNTIME_VAR, "docker")
    assert runtime_for(False).name == "host" and runtime_for(False).isolated is False


def test_unknown_runtime_is_a_sandbox_error(monkeypatch):
    monkeypatch.setenv(runtime_registry.RUNTIME_VAR, "nope")
    with pytest.raises(sandbox.SandboxError, match="docker"):
        create_runtime()


def test_unloadable_runtime_is_a_sandbox_error(monkeypatch):
    monkeypatch.setitem(runtime_registry.ADAPTERS, "broken", "fabrikant_missing_module:X")
    with pytest.raises(sandbox.SandboxError, match="broken"):
        create_runtime("broken")


def test_start_failure_leaves_no_exchange(monkeypatch, repo):
    """A transport that fails while rendering its command must not leave refs or bundles behind."""

    class _Broken(HostExchangeRuntime):
        def command(self, *a, **k):
            raise sandbox.SandboxError("cannot render")

    monkeypatch.setattr(HostExchangeRuntime, "command", _Broken.command)
    TARGETS[HOST_EXCHANGE_RUNTIME].configure(monkeypatch)
    with pytest.raises(sandbox.SandboxError, match="cannot render"):
        runtime_for(True).start(_request("contract-broken", "true", repo))
    assert _no_exchange_left(repo)


def test_a_finished_execution_is_stopped_through_its_own_runtime(monkeypatch, repo):
    """`finish()` stops through the transport that started the execution, not a freshly configured runtime."""
    TARGETS[HOST_EXCHANGE_RUNTIME].configure(monkeypatch)
    runtime = runtime_for(True)

    def _no_lookup():
        raise AssertionError("the configured runtime was looked up again")

    monkeypatch.setattr(sandbox, "_runtime", _no_lookup)
    run(runtime, _request("contract-own-stop", "echo ok > own.txt", repo), 60, stdin=subprocess.DEVNULL)
    assert HostExchangeRuntime.stopped == ["contract-own-stop"] and (repo / "own.txt").read_text() == "ok\n"


# ── a chosen runtime needs the sandbox ──


@pytest.mark.parametrize("name", ["kubernetes", "host-exchange"])
def test_a_chosen_runtime_with_the_sandbox_off_is_an_error(monkeypatch, name):
    """Never a silent fallback to the host: the message names both variables."""
    monkeypatch.delenv(sandbox.ENABLE_VAR, raising=False)
    monkeypatch.setenv(runtime_registry.RUNTIME_VAR, name)
    with pytest.raises(sandbox.SandboxError, match=f"{runtime_registry.RUNTIME_VAR}.*{sandbox.ENABLE_VAR}"):
        runtime_for(False)
    with pytest.raises(sandbox.SandboxError, match=name):
        runtime_registry.check_sandbox_switch()


@pytest.mark.parametrize("value", ["", "docker", " Docker "])
def test_the_default_runtime_with_the_sandbox_off_stays_the_host(monkeypatch, value):
    """Existing installations (runtime unset, or the default) keep running on the host without the sandbox."""
    monkeypatch.delenv(sandbox.ENABLE_VAR, raising=False)
    monkeypatch.setenv(runtime_registry.RUNTIME_VAR, value)
    assert runtime_for(False).name == "host"


def test_a_chosen_runtime_with_the_sandbox_on_runs_unmarked_steps_on_the_host(monkeypatch):
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv(runtime_registry.RUNTIME_VAR, "kubernetes")
    assert runtime_for(False).name == "host"
