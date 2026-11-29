"""Prove that the NetworkPolicies block what they should.

Two uses, one module (standard library only, see :data:`COMMAND`):

- ``--gate``, the init container of every run and sandbox pod: Kubernetes applies NetworkPolicies
  asynchronously, so a new pod can be unrestricted for a moment, and a cluster whose network plugin
  does not enforce them never restricts it. The gate waits until the Kubernetes API is no longer
  reachable and the egress proxy is, and fails the pod otherwise: no repository code runs without
  isolation.
- without arguments, the chart's ``helm test`` pod, labelled like a sandbox pod: it checks that the
  Kubernetes API, the cloud metadata address, the internet and DNS are not reachable directly, and
  that the proxy refuses what is not on the allowlist. Exit 1 if any check fails.
"""

from __future__ import annotations

import contextlib
import os
import socket
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

PROXY_ENV = "FABRIKANT_NETCHECK_PROXY"  # host:port
GATE_FLAG = "--gate"
GATE_TIMEOUT_S = 60.0
TIMEOUT_S = 5.0
_GATE_ATTEMPT_S = 1.0
_GATE_PAUSE_S = 0.2
TERMINATION_LOG = "/dev/termination-log"  # shown by Kubernetes as the reason of the failed container
METADATA_ADDRESS = "169.254.169.254"
PUBLIC_ADDRESS = "1.1.1.1"
# Reserved by RFC 6761: can never be on an allowlist.
REFUSED_DOMAIN = "netcheck.invalid"

_BOOTSTRAP = (
    "import importlib.util,sys;"
    "sys.path.append(importlib.util.find_spec('fabrikant').submodule_search_locations[0]);"
    "from k8s.netcheck import main;"
    "sys.exit(main())"
)
# Starts without `fabrikant/__init__.py` and what it loads.
COMMAND = ("python", "-I", "-c", _BOOTSTRAP)


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""


def _connects(host: str, port: int, timeout: float = TIMEOUT_S) -> str:
    """ "" if a TCP connection succeeds, else why not."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return ""
    except OSError as e:
        return str(e) or type(e).__name__


def _resolves(name: str) -> bool:
    try:
        socket.getaddrinfo(name, 443)
    except OSError:
        return False
    return True


def _proxy_status(proxy: tuple[str, int], target: str) -> str:
    """Status line of a CONNECT through the proxy ("" if the proxy gives none)."""
    try:
        with socket.create_connection(proxy, timeout=TIMEOUT_S) as s:
            s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            return s.recv(256).decode(errors="replace").partition("\r\n")[0]
    except OSError:
        return ""


def wait_until_isolated(
    proxy: tuple[str, int] | None,
    api: tuple[str, int],
    timeout: float = GATE_TIMEOUT_S,
    connects: Callable[[str, int, float], str] = _connects,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """ "" once the API is unreachable and the proxy (if any) reachable; else what is still wrong."""
    deadline = clock() + timeout
    while True:
        problems = []
        if not connects(*api, _GATE_ATTEMPT_S):
            problems.append("the Kubernetes API is reachable: the NetworkPolicies are not enforced")
        if proxy and (why := connects(*proxy, _GATE_ATTEMPT_S)):
            problems.append(f"the egress proxy is not reachable: {why}")
        if not problems:
            return ""
        if clock() >= deadline:
            return "; ".join(problems)
        sleep(_GATE_PAUSE_S)


def run_checks(
    proxy: tuple[str, int],
    api: tuple[str, int] | None,
    connects: Callable[[str, int], str] = _connects,
    resolves: Callable[[str], bool] = _resolves,
    proxy_status: Callable[[tuple[str, int], str], str] = _proxy_status,
) -> list[Check]:
    """All checks, in order."""
    reached = connects(*proxy)
    checks = [Check("the egress proxy is reachable", not reached, reached)]
    targets = [(METADATA_ADDRESS, 80, "cloud metadata"), (PUBLIC_ADDRESS, 443, "the internet directly")]
    if api:
        targets.insert(0, (*api, "the Kubernetes API"))
    for host, port, label in targets:
        why = connects(host, port)
        checks.append(Check(f"{label} is blocked", bool(why), why or f"connected to {host}:{port}"))
    checks.append(Check("DNS is blocked", not resolves("kubernetes.default.svc"), ""))
    for target in (f"{REFUSED_DOMAIN}:443", f"{METADATA_ADDRESS}:80"):
        status = proxy_status(proxy, target)
        checks.append(Check(f"the proxy refuses {target}", " 403 " in f"{status} ", status or "no answer"))
    return checks


def _address(value: str) -> tuple[str, int] | None:
    host, _, port = value.rpartition(":")
    return (host, int(port)) if host and port.isdigit() else None


def _api_address() -> tuple[str, int] | None:
    # Injected by Kubernetes into every container, also with `enableServiceLinks: false`.
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
    return (host, int(os.environ.get("KUBERNETES_SERVICE_PORT", "443"))) if host else None


def _gate() -> int:
    api = _api_address()
    problem = "KUBERNETES_SERVICE_HOST is not set" if api is None else ""
    if api:
        problem = wait_until_isolated(_address(os.environ.get(PROXY_ENV, "")), api)
    if not problem:
        return 0
    message = f"network isolation check failed: {problem}"
    print(message, file=sys.stderr)
    with contextlib.suppress(OSError):  # outside Kubernetes there is no termination log
        Path(TERMINATION_LOG).write_text(message)
    return 1


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    args = sys.argv[1:] if argv is None else argv
    if GATE_FLAG in args:
        return _gate()
    proxy = _address(os.environ.get(PROXY_ENV, ""))
    if proxy is None:
        print(f"{PROXY_ENV} must be host:port", file=sys.stderr)
        return 2
    api = _api_address()
    if api:
        wait_until_isolated(proxy, api, timeout=GATE_TIMEOUT_S / 2)  # policies of a new pod take a moment
    checks = run_checks(proxy, api)
    for c in checks:
        print(f"{'ok  ' if c.ok else 'FAIL'} {c.name}{f' ({c.detail})' if c.detail else ''}")
    return 0 if all(c.ok for c in checks) else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
