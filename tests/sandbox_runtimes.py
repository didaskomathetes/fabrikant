"""Targets of the sandbox runtime contract suite (tests/test_sandbox_runtime_contract.py).

A target configures the environment for one runtime adapter and can tell what of an execution is still
left on its substrate. ``host`` is the real host adapter; ``host-exchange`` is a test adapter that runs the
sandbox entrypoint as a plain host process, so the isolated half of the contract (the ADR 0054 exchange)
runs without Docker or Kubernetes; ``docker`` needs the stub image (marker ``docker``); ``kubernetes`` a namespace and the stub image in a
cluster (marker ``k8s``, see ``conftest.use_kubernetes_runtime``).
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

import pytest
from conftest import SANDBOX_IMAGE_ENV, use_kubernetes_runtime

from fabrikant import sandbox
from fabrikant.execution import exchange
from fabrikant.execution import registry as runtime_registry
from fabrikant.execution.port import ExecutionRequest

HOST_EXCHANGE_RUNTIME = "host-exchange"
HOST_EXCHANGE_TARGET = "sandbox_runtimes:HostExchangeRuntime"


class HostExchangeRuntime:
    """Isolated in name only: the entrypoint on the host, in a fresh work directory per execution."""

    name = HOST_EXCHANGE_RUNTIME
    isolated = True
    stopped: list[str] = []  # class-level: the registry creates a new instance per lookup

    def start(self, request: ExecutionRequest) -> exchange.ExchangeExecution:
        return exchange.start(self, request)

    def command(self, cfg, session_id, cmd, exchange, env: Mapping[str, str], shell=None) -> list[str]:
        # Inside the exchange's own directory: removed with the exchange, nothing left in the system temp dir.
        work = exchange.tmpdir / "work"
        script = sandbox.entrypoint_script(
            work_dir=str(work), in_bundle=str(exchange.in_bundle), out_dir=str(exchange.out_dir)
        )
        return ["sh", "-c", script, "fabrikant-sandbox", exchange.ref, *cmd]

    def process_env(self, env: Mapping[str, str]) -> dict[str, str]:
        # The host needs its PATH to find sh and git; nothing else of the host leaks in.
        return {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", **env}

    def stop(self, session_id: str) -> None:
        type(self).stopped.append(session_id)

    def sweep(self) -> int:
        return 0

    def diagnose(self) -> str | None:
        return None

    def has_program(self, program: str) -> None:
        return None  # like a real isolated runtime: only the execution can tell

    def egress_allowlist_env(self) -> None:
        return None  # no proxy of its own: the process env, as for Docker


def _no_leftovers(session_id: str) -> list[str]:
    return []


@dataclass(frozen=True)
class Target:
    """One runtime adapter under the contract suite."""

    name: str  # registry name (or "host")
    isolated: bool
    configure: Callable[[pytest.MonkeyPatch], None]
    leftovers: Callable[[str], list[str]] = field(default=_no_leftovers)
    # Seconds an execution may take to start (pull, schedule) before the command itself runs.
    startup_s: float = 5.0
    # Step timeout of the test that waits it out, so it costs that long on every run. It covers the start and
    # the command's first output. Deliberately below `startup_s`: that is the worst case of a cold start (image
    # pull), this assumes the image is already there, as after the earlier tests of the suite and in CI.
    timeout_probe_s: float = 7.0


def _configure_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(sandbox.ENABLE_VAR, raising=False)


def _configure_host_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setitem(runtime_registry.ADAPTERS, HOST_EXCHANGE_RUNTIME, HOST_EXCHANGE_TARGET)
    monkeypatch.setenv(runtime_registry.RUNTIME_VAR, HOST_EXCHANGE_RUNTIME)
    HostExchangeRuntime.stopped.clear()


def _configure_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    image = os.environ.get(SANDBOX_IMAGE_ENV)
    if not image:
        pytest.skip(f"{SANDBOX_IMAGE_ENV} is not set")
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv(runtime_registry.RUNTIME_VAR, "docker")
    monkeypatch.setenv(sandbox.IMAGE_VAR, image)
    monkeypatch.setenv(sandbox.NETWORK_VAR, "none")


def _docker_leftovers(session_id: str) -> list[str]:
    name = sandbox.container_name(session_id)
    out = subprocess.run(["docker", "ps", "-aq", "--filter", f"name=^{name}$"], capture_output=True, text=True)
    return out.stdout.split()


def _kubernetes_leftovers(session_id: str) -> list[str]:
    from fabrikant.k8s import manifests
    from fabrikant.k8s.runtime import KubernetesRuntime, runtime_api

    settings = KubernetesRuntime().settings
    api = runtime_api(settings)
    pods = api.list_namespaced_pod(settings.namespace, label_selector=manifests.selector(settings, session_id))
    # A pod being deleted is still listed for a moment; it is gone once it has a deletion timestamp.
    return [p.metadata.name for p in pods.items if p.metadata.deletion_timestamp is None]


TARGETS: dict[str, Target] = {
    "host": Target("host", isolated=False, configure=_configure_host, startup_s=1.0, timeout_probe_s=3.0),
    HOST_EXCHANGE_RUNTIME: Target(
        HOST_EXCHANGE_RUNTIME, isolated=True, configure=_configure_host_exchange, startup_s=2.0, timeout_probe_s=4.0
    ),
    "docker": Target(
        "docker",
        isolated=True,
        configure=_configure_docker,
        leftovers=_docker_leftovers,
        startup_s=20.0,
        timeout_probe_s=8.0,
    ),
    "kubernetes": Target(
        "kubernetes",
        isolated=True,
        configure=use_kubernetes_runtime,
        leftovers=_kubernetes_leftovers,
        startup_s=60.0,
        timeout_probe_s=25.0,
    ),
}
# pytest marker of each target that needs real infrastructure.
MARKS: dict[str, pytest.MarkDecorator] = {"docker": pytest.mark.docker, "kubernetes": pytest.mark.k8s}


def target_params() -> list:
    """``pytest.param`` per target, marked for its infrastructure."""
    return [pytest.param(name, marks=[MARKS[name]] if name in MARKS else []) for name in TARGETS]
