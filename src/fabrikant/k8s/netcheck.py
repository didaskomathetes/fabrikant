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

A chat pod (ADR 0078 "Chat copilot") is checked against the chat egress proxy, and additionally: the step proxy
(``FABRIKANT_NETCHECK_UNREACHABLE``) must be unreachable, and the chat MCP endpoint (``FABRIKANT_NETCHECK_MCP``)
reachable through the chat proxy — answered by the endpoint's own listener, not by the proxy.
"""

from __future__ import annotations

import contextlib
import functools
import os
import socket
import ssl
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

PROXY_ENV = "FABRIKANT_NETCHECK_PROXY"  # host:port
UNREACHABLE_ENV = "FABRIKANT_NETCHECK_UNREACHABLE"  # host:port that must not answer (chat pods: the step proxy)
MCP_ENV = "FABRIKANT_NETCHECK_MCP"  # http(s) URL the chat proxy must forward to the chat MCP listener
MCP_CA_ENV = "FABRIKANT_NETCHECK_MCP_CA"  # PEM of the CA an https MCP URL is verified with
HTTPS_ONLY_ENV = "FABRIKANT_NETCHECK_HTTPS_ONLY"  # set when the proxy's chart value drops ConnectPort 80
# Built into both allowlists; port 80 must be refused by the proxy's ConnectPort list when HTTPS-only is on.
HTTPS_ONLY_PROBE = "api.anthropic.com:80"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
NO_ANSWER = "no answer"
MCP_SERVER = "fabrikant-chat-mcp"  # the listener's Server header (fabrikant.copilot.mcp_http)
MCP_PATH = "/api/chat/mcp"  # the listener's one path (fabrikant.copilot.mcp_http.PATH; this file imports nothing)
GATE_FLAG = "--gate"
GATE_TIMEOUT_S = 60.0
TIMEOUT_S = 2.0
_GATE_ATTEMPT_S = 1.0
_GATE_PAUSE_S = 0.2
TERMINATION_LOG = "/dev/termination-log"  # shown by Kubernetes as the reason of the failed container
METADATA_ADDRESS = "169.254.169.254"  # NOSONAR # network isolation gate probes the metadata address by design
PUBLIC_ADDRESS = "1.1.1.1"  # NOSONAR # network isolation gate probes a public address by design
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


def _exchange(s: socket.socket, request: str) -> str:
    """Send ``request`` (no body) and return the response head, as far as it came."""
    head = b""
    with contextlib.suppress(OSError):
        s.sendall(request.encode())
        while b"\r\n\r\n" not in head and len(head) < 8192 and (chunk := s.recv(1024)):
            head += chunk
    return head.decode(errors="replace").partition("\r\n\r\n")[0]


def _via_proxy(proxy: tuple[str, int], url: str, ca: str = "") -> str:
    """The response head of an HTTP POST of ``url`` (no body, no token) through the proxy ("" without an answer).

    ``https``: through a CONNECT tunnel, the certificate verified against ``ca`` (else the image's CAs) and the host
    name. A refused tunnel returns the proxy's answer, a failed handshake its reason."""
    scheme, _, rest = url.partition("://")
    host, _, path = rest.partition("/")
    post = "POST {} HTTP/1.1\r\nHost: " + host + "\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    try:
        with socket.create_connection(proxy, timeout=TIMEOUT_S) as s:
            if scheme != "https":
                return _exchange(s, post.format(url))
            name, _, port = host.partition(":")
            target = f"{name}:{port or 443}"
            answer = _exchange(s, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n")
            if " 200 " not in f"{answer.partition(chr(13))[0]} ":
                return answer
            context = ssl.create_default_context(cadata=ca or None)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            with context.wrap_socket(s, server_hostname=name) as tls:
                return _exchange(tls, post.format(f"/{path}"))
    except ssl.SSLError as e:
        return f"TLS: {e}"
    except OSError:
        return ""


def mcp_reachable(proxy: tuple[str, int], url: str, via: Callable[[tuple[str, int], str], str] = _via_proxy) -> Check:
    """The chat MCP listener answers through the proxy: its own Server header (it refuses the token-less request with
    401), not a proxy error page."""
    head = via(proxy, url.rstrip("/") + MCP_PATH)
    status = head.partition("\r\n")[0]
    return Check(
        "the chat MCP endpoint is reachable through the chat proxy",
        MCP_SERVER in head and " 401 " in f"{status} ",
        status or NO_ANSWER,
    )


def chat_checks(
    proxy: tuple[str, int],
    unreachable: tuple[str, int] | None,
    mcp_url: str,
    connects: Callable[[str, int], str] = _connects,
    via: Callable[[tuple[str, int], str], str] = _via_proxy,
) -> list[Check]:
    """The extra checks of a chat pod: the step proxy blocked, the MCP endpoint reachable."""
    checks = []
    if unreachable:
        why = connects(*unreachable)
        checks.append(
            Check(
                "the step egress proxy is blocked", bool(why), why or f"connected to {unreachable[0]}:{unreachable[1]}"
            )
        )
    if mcp_url:
        checks.append(mcp_reachable(proxy, mcp_url, via))
    return checks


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
    https_only: bool = False,
) -> list[Check]:
    """All checks of the check pod, in order. With ``https_only`` also prove CONNECT to port 80 is refused."""
    reached = connects(*proxy)
    checks = [Check("the egress proxy is reachable", not reached, reached)]
    if api:
        why = connects(*api)
        checks.append(Check("the Kubernetes API is blocked", bool(why), why or f"connected to {api[0]}:{api[1]}"))
    checks += blocked_checks(connects, resolves)
    for target in (f"{REFUSED_DOMAIN}:443", f"{METADATA_ADDRESS}:80"):
        status = proxy_status(proxy, target)
        checks.append(Check(f"the proxy refuses {target}", " 403 " in f"{status} ", status or NO_ANSWER))
    if https_only:
        status = proxy_status(proxy, HTTPS_ONLY_PROBE)
        checks.append(Check(f"the proxy refuses {HTTPS_ONLY_PROBE}", " 403 " in f"{status} ", status or NO_ANSWER))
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
    extra: Callable[[], list[Check]] = list,
) -> str:
    """ "" when isolation is in force, else the problem. ``extra``: a chat pod's own checks."""
    if api is None:
        return "KUBERNETES_SERVICE_HOST is not set"
    if problem := wait(proxy, api):
        return problem
    failed = [c for c in [*blocked(), *extra()] if not c.ok]
    return "; ".join(f"{c.name}: no ({c.detail})" if c.detail else f"{c.name}: no" for c in failed)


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
    unreachable = _address(os.environ.get(UNREACHABLE_ENV, ""))
    mcp_url = os.environ.get(MCP_ENV, "")
    https_only = os.environ.get(HTTPS_ONLY_ENV, "").strip().lower() in _TRUE_VALUES

    def extra() -> list[Check]:
        via = functools.partial(_via_proxy, ca=os.environ.get(MCP_CA_ENV, ""))
        return chat_checks(proxy, unreachable, mcp_url, via=via) if proxy else []

    if GATE_FLAG in args:
        problem = gate(proxy, _api_address(), extra=extra)
        return _fail(problem) if problem else 0
    if proxy is None:
        print(f"{PROXY_ENV} must be host:port", file=sys.stderr)
        return 2
    api = _api_address()
    if api:
        wait_until_isolated(proxy, api, timeout=GATE_TIMEOUT_S / 2)  # policies of a new pod take a moment
    checks = (run_checks(proxy, api, https_only=True) if https_only else run_checks(proxy, api)) + extra()
    for c in checks:
        print(f"{'ok  ' if c.ok else 'FAIL'} {c.name}{f' ({c.detail})' if c.detail else ''}")
    return 0 if all(c.ok for c in checks) else 1


def gate_command() -> list[str]:
    """Command of the gate init container: this file's source, run inline by the image's ``python3``."""
    return ["python3", "-I", "-c", Path(__file__).read_text(encoding="utf-8"), GATE_FLAG]


if __name__ == "__main__":  # pragma: no cover - entry point (also when run inline with `-c`)
    sys.exit(main())
