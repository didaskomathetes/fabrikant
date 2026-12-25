"""serve(): ending via Ctrl+C/SIGTERM/SIGHUP terminates the step process groups (procs)."""

from __future__ import annotations

import signal

import pytest

from fabrikant import mcp_hosted, procs
from fabrikant.server import handler as server


def test_exit_on_signals_raises_system_exit(monkeypatch):
    installed = {}
    monkeypatch.setattr(signal, "signal", lambda sig, handler: installed.__setitem__(sig, handler))
    server._exit_on_signals()
    assert set(installed) == set(server.EXIT_SIGNALS)
    with pytest.raises(SystemExit) as exc:
        installed[signal.SIGTERM](signal.SIGTERM, None)
    assert exc.value.code == 128 + signal.SIGTERM


class _InterruptedServer:
    def __init__(self, *_a, **_k):
        pass

    def serve_forever(self):
        raise KeyboardInterrupt


class _IdleScheduler:
    def __init__(self, *_args):
        pass

    def start(self):
        pass


def test_serve_primes_the_secret_snapshot(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(server, "ThreadingHTTPServer", _InterruptedServer)
    monkeypatch.setattr(server, "Scheduler", _IdleScheduler)
    monkeypatch.setattr(server, "_exit_on_signals", lambda: None)
    monkeypatch.setattr(procs, "kill_all", lambda: 0)
    monkeypatch.setattr(server.secrets, "refresh_source_snapshot", lambda: calls.append(1) or [])
    server.serve(port=0, host="127.0.0.1")
    assert calls == [1]


def test_serve_runs_the_identity_check_before_binding(monkeypatch):
    from fabrikant import specs

    events: list[str] = []

    class Bound(_InterruptedServer):
        def __init__(self, *_a, **_k):
            events.append("bind")
            super().__init__()

    monkeypatch.setattr(server, "ThreadingHTTPServer", Bound)
    monkeypatch.setattr(server, "Scheduler", _IdleScheduler)
    monkeypatch.setattr(server, "_exit_on_signals", lambda: None)
    monkeypatch.setattr(procs, "kill_all", lambda: 0)
    monkeypatch.setattr(specs, "_log_identity_warnings", lambda projects: events.append("identity"))
    server.serve(port=0, host="127.0.0.1")
    assert events.index("identity") < events.index("bind")


def test_serve_kills_process_groups_on_exit(monkeypatch):
    killed = []
    monkeypatch.setattr(server, "ThreadingHTTPServer", _InterruptedServer)
    monkeypatch.setattr(server, "Scheduler", _IdleScheduler)
    monkeypatch.setattr(server, "_exit_on_signals", lambda: None)
    monkeypatch.setattr(procs, "kill_all", lambda: killed.append(True) or 2)
    server.serve(port=0, host="127.0.0.1")
    assert killed == [True]


def test_serve_logs_the_hosted_mcp_endpoint(monkeypatch, logs):
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    monkeypatch.setenv(mcp_hosted.ENABLE_VAR, "1")
    monkeypatch.setattr(server, "ThreadingHTTPServer", _InterruptedServer)
    monkeypatch.setattr(server, "Scheduler", _IdleScheduler)
    monkeypatch.setattr(server, "_exit_on_signals", lambda: None)
    monkeypatch.setattr(procs, "kill_all", lambda: 0)
    server.serve(port=0, host="127.0.0.1")
    assert mcp_hosted.PATH in logs()


@pytest.mark.parametrize("interrupt", [SystemExit(128 + signal.SIGTERM), KeyboardInterrupt()])
def test_kill_all_runs_when_the_drain_is_interrupted(monkeypatch, interrupt):
    """A second SIGTERM/SIGHUP/Ctrl+C during the system-lane drain cuts it short, but the step process groups
    are still killed (otherwise they keep running orphaned on the host)."""
    killed = []

    def interrupted_drain():
        raise interrupt

    monkeypatch.setattr(server, "shutdown_launcher", interrupted_drain)
    monkeypatch.setattr(procs, "kill_all", lambda: killed.append(True) or 1)
    with pytest.raises(type(interrupt)):
        server._shutdown()
    assert killed == [True]


def test_kill_ignores_exit_signals_and_restores_the_handlers(monkeypatch):
    """While the step process groups are killed, further exit signals are ignored; the handlers come back after."""
    seen = {}

    def kill_all():
        seen.update({sig: signal.getsignal(sig) for sig in (*server.EXIT_SIGNALS, signal.SIGINT)})
        return 0

    before = {sig: signal.getsignal(sig) for sig in (*server.EXIT_SIGNALS, signal.SIGINT)}
    monkeypatch.setattr(server, "shutdown_launcher", lambda: None)
    monkeypatch.setattr(procs, "kill_all", kill_all)
    server._shutdown()
    assert set(seen.values()) == {signal.SIG_IGN}
    assert {sig: signal.getsignal(sig) for sig in before} == before
