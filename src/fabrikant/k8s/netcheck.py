"""Prove that the network isolation of step pods is in force (ADR 0075 decision 6, from PR #136).

Standard library only and free of package imports: the execution pod runs this file's source inline
(``python3 -I -c <source> --gate``, see :func:`gate_command`), so the gate image only needs Python and
cannot drift from the server's version. Two uses:

- ``--gate``, the init container of every execution pod: NetworkPolicies apply asynchronously, so a new
  pod can be unrestricted for a moment, and a cluster whose network plugin does not enforce them never
  restricts it. The gate waits until the Kubernetes API is unreachable and the egress proxy reachable,
  then checks that the cloud metadata address, the internet and DNS are blocked too. Otherwise the pod
  fails before any untrusted code runs (the reason is in its termination message).
- without arguments, a check pod of the step namespace (``helm test``): the same checks plus that the
  proxy refuses what is not on the allowlist. Exit 1 if any check fails.
"""

from __future__ import annotations

import contextlib
import os
import socket
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

PROXY_ENV = "FABRIKANT_NETCHECK_PROXY"  # host:port
GATE_FLAG = "--gate"
GATE_TIMEOUT_S = 60.0
TIMEOUT_S = 2.0
_GATE_ATTEMPT_S = 1.0
_GATE_PAUSE_S = 0.2
TERMINATION_LOG = "/dev/termination-log"  # shown by Kubernetes as the reason of the failed container
METADATA_ADDRESS = "169.254.169.254"
PUBLIC_ADDRESS = "1.1.1.1"
DNS_PROBE = "kubernetes.default.svc.cluster.local"
# Reserved by RFC 6761: can never be on an allowlist.
REFUSED_DOMAIN = "netcheck.invalid"
FAILURE_PREFIX = "network isolation check failed"


@dataclass(frozen=True)
class Check:
    """One check: what is expected, whether it holds, and what was seen."""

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


def _resolves(name: str, timeout: float = TIMEOUT_S) -> bool:
    """Whether ``name`` resolves within ``timeout`` (a blocked resolver would retry for much longer)."""
    result: list[bool] = []

    def lookup() -> None:
        try:
            socket.getaddrinfo(name, 443)
            result.append(True)
        except OSError:
            result.append(False)

    worker = threading.Thread(target=lookup, daemon=True)
    worker.start()
    worker.join(timeout)
    return bool(result and result[0])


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


def blocked_checks(
    connects: Callable[[str, int], str] = _connects, resolves: Callable[[str], bool] = _resolves
) -> list[Check]:
    """Cloud metadata, the internet and DNS must be unreachable (run in parallel: each blocked one times out)."""
    targets = [(METADATA_ADDRESS, 80, "cloud metadata"), (PUBLIC_ADDRESS, 443, "the internet directly")]
    results: dict[int, Check] = {}

    def probe(i: int, host: str, port: int, label: str) -> None:
        why = connects(host, port)
        results[i] = Check(f"{label} is blocked", bool(why), why or f"connected to {host}:{port}")

    def dns(i: int) -> None:
        results[i] = Check("DNS is blocked", not resolves(DNS_PROBE), "")

    workers = [threading.Thread(target=probe, args=(i, *t), daemon=True) for i, t in enumerate(targets)]
    workers.append(threading.Thread(target=dns, args=(len(targets),), daemon=True))
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    return [results[i] for i in sorted(results)]


def run_checks(
    proxy: tuple[str, int],
    api: tuple[str, int] | None,
    connects: Callable[[str, int], str] = _connects,
    resolves: Callable[[str], bool] = _resolves,
    proxy_status: Callable[[tuple[str, int], str], str] = _proxy_status,
) -> list[Check]:
    """All checks of the check pod, in order."""
    reached = connects(*proxy)
    checks = [Check("the egress proxy is reachable", not reached, reached)]
    if api:
        why = connects(*api)
        checks.append(Check("the Kubernetes API is blocked", bool(why), why or f"connected to {api[0]}:{api[1]}"))
    checks += blocked_checks(connects, resolves)
    for target in (f"{REFUSED_DOMAIN}:443", f"{METADATA_ADDRESS}:80"):
        status = proxy_status(proxy, target)
        checks.append(Check(f"the proxy refuses {target}", " 403 " in f"{status} ", status or "no answer"))
    return checks


def _address(value: str) -> tuple[str, int] | None:
    host, _, port = value.rpartition(":")
    host = host.strip("[]")
    return (host, int(port)) if host and port.isdigit() else None


def _api_address() -> tuple[str, int] | None:
    # Injected by Kubernetes into every container, also with `enableServiceLinks: false`.
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
    return (host, int(os.environ.get("KUBERNETES_SERVICE_PORT", "443"))) if host else None


def gate(
    proxy: tuple[str, int] | None,
    api: tuple[str, int] | None,
    wait: Callable[[tuple[str, int] | None, tuple[str, int]], str] = wait_until_isolated,
    blocked: Callable[[], list[Check]] = blocked_checks,
) -> str:
    """ "" when isolation is in force, else the problem."""
    if api is None:
        return "KUBERNETES_SERVICE_HOST is not set"
    if problem := wait(proxy, api):
        return problem
    return "; ".join(f"{c.name}: no ({c.detail})" if c.detail else f"{c.name}: no" for c in blocked() if not c.ok)


def _fail(problem: str) -> int:
    message = f"{FAILURE_PREFIX}: {problem}"
    print(message, file=sys.stderr)
    with contextlib.suppress(OSError):  # outside Kubernetes there is no termination log
        Path(TERMINATION_LOG).write_text(message)
    return 1


def main(argv: list[str] | None = None) -> int:
    """Entry point (``--gate`` or the check pod)."""
    args = sys.argv[1:] if argv is None else argv
    proxy = _address(os.environ.get(PROXY_ENV, ""))
    if GATE_FLAG in args:
        problem = gate(proxy, _api_address())
        return _fail(problem) if problem else 0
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


def gate_command() -> list[str]:
    """Command of the gate init container: this file's source, run inline by the image's ``python3``."""
    return ["python3", "-I", "-c", Path(__file__).read_text(encoding="utf-8"), GATE_FLAG]


if __name__ == "__main__":  # pragma: no cover - entry point (also when run inline with `-c`)
    sys.exit(main())
