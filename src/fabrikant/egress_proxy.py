#!/usr/bin/env python3
"""Default-deny egress forward proxy with per-host byte accounting (ADR 0051, ADR 0083).

A deliberately small, stdlib-only proxy that the Docker sandbox (`fabrikant.egress.start`) and the steps
chart's proxy pods run instead of tinyproxy (which logs requests but no transfer sizes, so egress bytes
per host — issue #284 — could not be exported). It reads the same rendered ``tinyproxy.conf``/``filter.txt``
pair (:func:`fabrikant.egress.render_proxy_config`/:func:`fabrikant.egress.render_filter_file`): ``Port``,
``Listen``, ``Timeout``, ``MaxClients``, the ``ConnectPort`` allowlist of destination ports, the ``Allow``
client subnets and the ``Filter`` file whose anchored ERE patterns each name one allowed domain (exact host
plus subdomains). ``FilterDefaultDeny Yes`` is required — without a filter the proxy refuses to start
(fail-closed), mirroring the tinyproxy semantics the config was written for.

Per connection it handles one HTTP request (``CONNECT`` tunnels and plain absolute-form/origin-form HTTP):
the request is logged in the tinyproxy log format (``Connect``/``Request``/``Established connection``/
``Proxying refused`` lines, so :mod:`fabrikant.egress`' denied-log parsing keeps working unchanged), refused
targets get ``403 Filtered``, and the relayed payload is counted in both directions. At close it logs
``Closed connection to host "<host>": <n> bytes received, <m> bytes sent`` (received = host → client,
sent = client → host; the proxy's own handshake replies are not counted). ``fabrikant.egress`` turns those
lines into ``fabrikant_egress_bytes_total{host,direction}``.

The file is standalone (no package imports) so it can run from a single-file mount in a bare ``python``
image: ``python3 egress_proxy.py --config tinyproxy.conf --log-file tinyproxy.log|-`` (``-`` = stdout,
the Kubernetes proxy pods). Run as ``python -m fabrikant.egress_proxy`` it behaves identically.
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import itertools
import os
import re
import select
import socket
import sys
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

MAX_HEADER_BYTES = 64 * 1024  # request line + headers; larger heads are dropped (memory bound)
RECV_BUFSIZE = 64 * 1024
CONNECT_TIMEOUT_S = 30.0  # upstream connect deadline, independent of the (long) idle timeout
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_FILTER_PREFIX = "^([a-z0-9-]+\\.)*"  # the anchored prefix `_filter_pattern` puts before every domain
_BAD_HOST_CHARS = set('"\\/ \t')  # never legitimate in a host we log or match against


def _timestamp() -> str:
    """Tinyproxy-style log timestamp (`Nov 07 22:51:04.029`, local time)."""
    now = time.time()
    return time.strftime("%b %d %H:%M:%S", time.localtime(now)) + f".{int((now % 1) * 1000):03d}"


def _clean_log_text(raw: str) -> str:
    """Request targets come from the client (untrusted): no control characters in the log, bounded length."""
    return _CTRL_RE.sub("", raw)[:512]


def _clean_host(raw: str) -> str:
    """Client-supplied host → lowercase, trailing dot/brackets off; ``""`` when unusable as a label/log host."""
    host = raw.strip().lower()
    if host.startswith("[") and "]" in host:
        host = host[1 : host.index("]")]
    host = host.rstrip(".")
    if not host or any(c in _BAD_HOST_CHARS or ord(c) < 0x21 or ord(c) == 0x7F for c in host):
        return ""
    return _CTRL_RE.sub("", host)[:253]


def domain_from_filter_pattern(pattern: str) -> str:
    """One rendered filter pattern (`^([a-z0-9-]+\\.)*github\\.com$`) → its domain (`github.com`).

    The patterns are machine-rendered by :func:`fabrikant.egress._filter_pattern`; anything else is a
    configuration error and raises, so a changed renderer fails the proxy start loudly instead of
    silently allowing or denying the wrong hosts."""
    pat = pattern.strip()
    if not (pat.startswith(_FILTER_PREFIX) and pat.endswith("$")):
        raise ValueError(f"unrecognized filter pattern: {pattern!r}")
    return re.sub(r"\\(.)", r"\1", pat[len(_FILTER_PREFIX) : -1]).lower()


def host_allowed(host: str, domains: Iterable[str]) -> bool:
    """Is ``host`` one of ``domains`` or a subdomain of one? (The exact match of the ERE filter patterns.)"""
    return any(host == d or host.endswith("." + d) for d in domains)


@dataclass(frozen=True)
class ProxyConfig:
    """Everything the proxy needs, parsed from the rendered tinyproxy.conf/filter pair."""

    port: int
    allowed_domains: tuple[str, ...]
    connect_ports: frozenset[int] = frozenset({443, 80})
    client_subnets: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    listen_host: str = "0.0.0.0"  # nosec B104 -- the proxy must listen on its container networks; clients are restricted by `Allow` subnets/NetworkPolicy
    idle_timeout_s: float = 600.0
    max_clients: int = 50


@dataclass
class _ProxyLogger:
    """Thread-safe line writer to the log file (or stdout with ``log_file="-"``)."""

    stream: object  # writable text stream with write/flush
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def log(self, level: str, message: str) -> None:
        line = f"{level:<10}{_timestamp()} [{_PID}]: {message}\n"
        with self._lock:
            self.stream.write(line)  # type: ignore[attr-defined]
            self.stream.flush()  # type: ignore[attr-defined]


_PID = str(os.getpid())  # log attribution; tinyproxy prints its pid likewise


def load_config(conf_path: Path) -> ProxyConfig:
    """Parse the rendered config: Port/Listen/Timeout/MaxClients/ConnectPort/Allow + the Filter file.

    Fails (ValueError) on anything it does not understand that matters: a missing ``Filter`` +
    ``FilterDefaultDeny Yes`` would silently allow everything, so the proxy refuses to start."""
    port: int | None = None
    listen_host = "0.0.0.0"  # nosec B104 -- see ProxyConfig.listen_host
    idle_timeout = 600.0
    max_clients = 50
    connect_ports: set[int] = set()
    subnets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    filter_path: str | None = None
    default_deny = False
    for raw in conf_path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        key = parts[0]
        value = parts[1].strip() if len(parts) > 1 else ""
        if key == "Port":
            port = int(value)
        elif key == "Listen":
            listen_host = value.strip('"')
        elif key == "Timeout":
            idle_timeout = float(value)
        elif key == "MaxClients":
            max_clients = int(value)
        elif key == "ConnectPort":
            connect_ports.add(int(value))
        elif key == "Allow":
            subnets.append(ipaddress.ip_network(value, strict=False))
        elif key == "Filter":
            filter_path = value.strip('"')
        elif key == "FilterDefaultDeny":
            default_deny = value.lower() == "yes"
        # LogFile/FilterExtended and comments are accepted and ignored: logging is directed by --log-file.
    if port is None:
        raise ValueError(f"no Port in {conf_path}")
    if filter_path is None or not default_deny:
        raise ValueError(f"{conf_path} has no Filter with FilterDefaultDeny Yes — refusing to start default-allow")
    domains = tuple(
        domain_from_filter_pattern(line) for line in Path(filter_path).read_text().splitlines() if line.strip()
    )
    return ProxyConfig(
        port=port,
        allowed_domains=domains,
        connect_ports=frozenset(connect_ports or {443, 80}),
        client_subnets=tuple(subnets),
        listen_host=listen_host,
        idle_timeout_s=idle_timeout,
        max_clients=max_clients,
    )


def _parse_host_port(target: str) -> tuple[str, int | None]:
    """`host:port` / `[v6]:port` / bare host → (host, port or None). The host is NOT cleaned here."""
    target = target.strip()
    if target.startswith("["):
        end = target.find("]")
        if end < 0:
            return target, None
        rest = target[end + 1 :]
        return target[1:end], int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else None
    if target.count(":") == 1:
        host, _, port = target.rpartition(":")
        if port.isdigit():
            return host, int(port)
    return target, None


class EgressProxyServer:
    """Thread-per-connection forward proxy; call :meth:`serve_forever` (blocking) or run it in a thread."""

    def __init__(self, config: ProxyConfig, log_stream):
        self.config = config
        self._log = _ProxyLogger(log_stream)
        self._slots = threading.BoundedSemaphore(config.max_clients)
        self._fds = itertools.count(5)
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def bind(self) -> int:
        """Create the listening socket; returns the actual port (meaningful for ``port=0`` in tests)."""
        sock = socket.socket(socket.AF_INET6 if ":" in self.config.listen_host else socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.config.listen_host, self.config.port))
        sock.listen(128)
        self._sock = sock
        return int(sock.getsockname()[1])

    @property
    def port(self) -> int:
        assert self._sock is not None
        return int(self._sock.getsockname()[1])

    def serve_forever(self) -> None:
        if self._sock is None:
            self.bind()
        assert self._sock is not None
        while True:
            try:
                client, addr = self._sock.accept()
            except OSError:
                return  # listener closed (shutdown/tests)
            if not self._slots.acquire(blocking=False):
                client.close()
                continue
            threading.Thread(target=self._handle_guarded, args=(client, addr), daemon=True).start()

    def start_background(self) -> int:
        """Bind and serve on a daemon thread (tests); returns the listening port."""
        port = self.bind()
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()
        return port

    def shutdown(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    # ------------------------------------------------------------- one connection
    def _handle_guarded(self, client: socket.socket, addr) -> None:
        try:
            self._handle(client, addr)
        except (OSError, ValueError):
            pass  # a broken connection never takes the proxy (or its log) down
        finally:
            self._slots.release()
            client.close()

    def _handle(self, client: socket.socket, addr) -> None:
        fd = next(self._fds)
        client_ip = str(addr[0])
        self._log.log("CONNECT", f"Connect (file descriptor {fd}): {client_ip}")
        cfg = self.config
        if cfg.client_subnets:
            try:
                allowed_client = any(ipaddress.ip_address(client_ip) in n for n in cfg.client_subnets)
            except ValueError:
                allowed_client = False
            if not allowed_client:
                self._log.log("NOTICE", f"Access denied for client {client_ip}")
                return
        client.settimeout(cfg.idle_timeout_s)
        head = self._read_head(client)
        if head is None:
            return
        head_bytes, leftover = head
        lines = head_bytes.decode("latin-1", errors="replace").splitlines()
        if not lines:
            return
        parts = lines[0].split()
        if len(parts) < 2:
            self._reply(client, b"HTTP/1.1 400 Bad Request")
            return
        method, target = parts[0].upper(), parts[1]
        version = parts[2] if len(parts) > 2 else "HTTP/1.1"
        self._log.log("CONNECT", f"Request (file descriptor {fd}): {method} {_clean_log_text(target)} {version}")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, _, v = line.partition(":")
                headers.setdefault(k.strip().lower(), v.strip())
        parsed = self._target_host_port(method, target, headers)
        if parsed is None:
            self._reply(client, b"HTTP/1.1 400 Bad Request")
            return
        host, port = parsed
        if not host_allowed(host, cfg.allowed_domains):
            self._log.log("NOTICE", f'Proxying refused on filtered domain "{host}"')
            self._reply(client, b"HTTP/1.1 403 Filtered")
            return
        if port not in cfg.connect_ports:
            self._log.log("NOTICE", f'Proxying refused on disallowed port for host "{host}"')
            self._reply(client, b"HTTP/1.1 403 Filtered")
            return
        try:
            upstream = socket.create_connection((host, port), timeout=min(cfg.idle_timeout_s, CONNECT_TIMEOUT_S))
        except OSError:
            self._reply(client, b"HTTP/1.1 502 Bad Gateway")
            return
        bytes_in = bytes_out = 0
        try:
            upstream.settimeout(cfg.idle_timeout_s)
            if method == "CONNECT":
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                initial = leftover  # tunnel payload the client already sent past the CONNECT head
            else:
                initial = head_bytes + leftover  # the request itself is egress payload to the host
            self._log.log("INFO", f'Established connection to host "{host}"')
            bytes_in, bytes_out = self._relay(client, upstream, initial)
        finally:
            # In `finally`: a connection whose relay dies (reset, failed initial send) still gets
            # its `Closed` byte line instead of being silently dropped from the export.
            upstream.close()
            self._log.log(
                "INFO",
                f'Closed connection to host "{host}": {bytes_in} bytes received, {bytes_out} bytes sent',
            )

    def _target_host_port(self, method: str, target: str, headers: dict) -> tuple[str, int] | None:
        """CONNECT / absolute-form / origin-form → cleaned (host, defaulted port); None = malformed."""
        if method == "CONNECT":
            raw_host, port = _parse_host_port(target)
            host = _clean_host(raw_host)
            return (host, 443 if port is None else port) if host else None
        if "://" in target:
            split = urlsplit(target)
            if split.scheme not in ("http", "https"):
                return None
            try:
                port = split.port
            except ValueError:
                return None
            host = _clean_host(split.hostname or "")
            if not host:
                return None
            return host, (443 if split.scheme == "https" else 80) if port is None else port
        host_header = headers.get("host", "")
        if not host_header:
            return None
        raw_host, port = _parse_host_port(host_header)
        host = _clean_host(raw_host)
        return (host, 80 if port is None else port) if host else None

    @staticmethod
    def _reply(client: socket.socket, status_line: bytes) -> None:
        with contextlib.suppress(OSError):
            client.sendall(status_line + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    def _read_head(self, client: socket.socket) -> tuple[bytes, bytes] | None:
        """Read until the end of the request head; returns (head incl. terminator, leftover) or None."""
        buf = b""
        while len(buf) <= MAX_HEADER_BYTES:
            ends = [i for i in (buf.find(b"\r\n\r\n"), buf.find(b"\n\n")) if i >= 0]
            if ends:
                i = min(ends)
                head_end = i + (4 if buf[i : i + 4] == b"\r\n\r\n" else 2)
                return buf[:head_end], buf[head_end:]
            try:
                chunk = client.recv(RECV_BUFSIZE)
            except (TimeoutError, OSError):
                return None
            if not chunk:
                return None
            buf += chunk
        return None  # head larger than the cap: drop the connection

    def _relay(self, client: socket.socket, upstream: socket.socket, initial: bytes) -> tuple[int, int]:
        """Copy bytes both ways until both sides EOF (half-close propagates) or the idle timeout hits.

        Returns (bytes_in, bytes_out): received from the upstream host / sent to it. The initial chunk
        (a plain-HTTP request head, or tunnel bytes already buffered past a CONNECT head) counts as sent."""
        bytes_out = 0
        bytes_in = 0
        if initial:
            upstream.sendall(initial)
            bytes_out += len(initial)
        open_sides = {client, upstream}
        idle = self.config.idle_timeout_s
        while open_sides:
            try:
                readable, _, _ = select.select(list(open_sides), [], [], idle)
            except (OSError, ValueError):
                break
            if not readable:
                break  # idle for the full timeout: close (tinyproxy's Timeout semantics)
            for src in readable:
                dst = upstream if src is client else client
                try:
                    data = src.recv(RECV_BUFSIZE)
                except (TimeoutError, OSError):
                    data = b""
                if not data:
                    open_sides.discard(src)
                    with contextlib.suppress(OSError):  # half-close: let the peer finish its direction
                        dst.shutdown(socket.SHUT_WR)
                    continue
                try:
                    dst.sendall(data)
                except OSError:
                    return bytes_in, bytes_out
                if src is client:
                    bytes_out += len(data)
                else:
                    bytes_in += len(data)
        return bytes_in, bytes_out


def main(argv: list[str] | None = None) -> int:
    """Entry point: `python -m fabrikant.egress_proxy --config tinyproxy.conf --log-file <path|->`."""
    parser = argparse.ArgumentParser(prog="fabrikant.egress_proxy", description=__doc__)
    parser.add_argument("--config", required=True, help="rendered tinyproxy.conf (filter file resolved from it)")
    parser.add_argument("--log-file", default="-", help="log file path, or '-' for stdout (default)")
    args = parser.parse_args(argv)
    try:
        config = load_config(Path(args.config))
    except (OSError, ValueError) as e:
        print(f"egress proxy: cannot start: {e}", file=sys.stderr)
        return 2
    stream = sys.stdout if args.log_file == "-" else open(args.log_file, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    server = EgressProxyServer(config, stream)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
