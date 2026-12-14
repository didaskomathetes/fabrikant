"""Builtin egress proxy (`fabrikant.egress_proxy`, ADR 0051/0083): default-deny forwarding with byte counts.

Integration tests over real sockets: a local origin HTTP server behind the proxy, CONNECT tunnels,
plain absolute-form requests, denied hosts/ports — asserting both the forwarded traffic and the
tinyproxy-format log lines (incl. the `Closed connection` byte counts `/api/metrics` parses).
"""

from __future__ import annotations

import http.server
import io
import ipaddress
import socket
import threading

import pytest

from fabrikant import egress
from fabrikant.egress_proxy import (
    EgressProxyServer,
    ProxyConfig,
    domain_from_filter_pattern,
    host_allowed,
    load_config,
)


class _OriginHandler(http.server.BaseHTTPRequestHandler):
    body = b"hello-egress"  # 12 bytes

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args):  # keep test output clean
        pass


@pytest.fixture()
def origin():
    httpd = http.server.HTTPServer(("127.0.0.1", 0), _OriginHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()


@pytest.fixture()
def proxy(origin):
    log = io.StringIO()
    server = EgressProxyServer(
        ProxyConfig(
            port=0,
            listen_host="127.0.0.1",
            allowed_domains=("localhost",),
            connect_ports=frozenset({origin, 443}),
            idle_timeout_s=5.0,
        ),
        log,
    )
    server.start_background()
    yield server, log
    server.shutdown()


def _exchange(port: int, payload: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(payload)
        data = b""
        while True:
            try:
                chunk = s.recv(4096)
            except OSError:  # the proxy drops some refused connections with a reset
                break
            if not chunk:
                break
            data += chunk
    return data


def _wait_for_log(log: io.StringIO, needle: str) -> str:
    """The proxy thread logs `Closed connection` after the client already saw EOF — poll briefly."""
    import time

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        text = log.getvalue()
        if needle in text:
            return text
        time.sleep(0.01)
    return log.getvalue()


def test_plain_http_absolute_form_is_forwarded_and_bytes_counted(origin, proxy):
    server, log = proxy
    request = (
        f"GET http://localhost:{origin}/x HTTP/1.1\r\nHost: localhost:{origin}\r\nConnection: close\r\n\r\n"
    ).encode()
    response = _exchange(server.port, request)
    assert b"200 OK" in response and b"hello-egress" in response
    text = _wait_for_log(log, "Closed connection")
    assert 'Established connection to host "localhost"' in text
    # sent = the whole request head the client handed the proxy; received = the origin's response.
    assert f'Closed connection to host "localhost": {len(response)} bytes received, {len(request)} bytes sent' in text


def test_connect_tunnel_counts_only_tunnel_payload(origin, proxy):
    server, log = proxy
    inner = b"GET /y HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
    with socket.create_connection(("127.0.0.1", server.port), timeout=5) as s:
        s.sendall(f"CONNECT localhost:{origin} HTTP/1.1\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += s.recv(4096)
        assert head.startswith(b"HTTP/1.1 200")
        s.sendall(inner)
        data = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
    assert b"hello-egress" in data
    text = _wait_for_log(log, "Closed connection")
    # The CONNECT head and the proxy's 200 reply are handshake, not payload: only the inner
    # request/response bytes are counted (sent = inner request, received = origin response).
    assert f'Closed connection to host "localhost": {len(data)} bytes received, {len(inner)} bytes sent' in text


def test_denied_host_gets_403_filtered_and_no_byte_line(proxy):
    server, log = proxy
    response = _exchange(server.port, b"CONNECT example.org:443 HTTP/1.1\r\n\r\n")
    assert response.startswith(b"HTTP/1.1 403 Filtered")
    text = log.getvalue()
    assert 'Proxying refused on filtered domain "example.org"' in text
    assert "Closed connection" not in text  # never established → no byte counts for denied hosts


def test_disallowed_port_is_refused_even_for_an_allowed_host(origin, proxy):
    server, log = proxy
    response = _exchange(server.port, b"CONNECT localhost:22 HTTP/1.1\r\n\r\n")
    assert response.startswith(b"HTTP/1.1 403 Filtered")
    assert "disallowed port" in log.getvalue()
    assert "Proxying refused on filtered domain" not in log.getvalue()  # not an allowlist denial
    # The metrics parser counts it as denied (never as a proxied request, no byte counts).
    counts = egress.parse_egress_counts(log.getvalue().splitlines())
    assert counts.denied == {"localhost": 1}
    assert counts.requests == {} and counts.bytes_in == {} and counts.bytes_out == {}


def test_relay_failure_still_logs_closed_byte_line(origin, proxy, monkeypatch):
    server, log = proxy

    def boom(client, upstream, initial):
        raise OSError("connection reset")

    monkeypatch.setattr(server, "_relay", boom)
    _exchange(server.port, f"CONNECT localhost:{origin} HTTP/1.1\r\n\r\n".encode())
    text = _wait_for_log(log, "Closed connection")
    assert 'Closed connection to host "localhost": 0 bytes received, 0 bytes sent' in text


def test_malformed_request_gets_400(proxy):
    server, _log = proxy
    assert _exchange(server.port, b"GET\r\n\r\n").startswith(b"HTTP/1.1 400")


def test_client_subnet_outside_allow_is_dropped(origin):
    log = io.StringIO()
    server = EgressProxyServer(
        ProxyConfig(
            port=0,
            listen_host="127.0.0.1",
            allowed_domains=("localhost",),
            connect_ports=frozenset({origin}),
            client_subnets=(ipaddress.ip_network("10.0.0.0/8"),),  # the test client is on loopback
            idle_timeout_s=5.0,
        ),
        log,
    )
    server.start_background()
    try:
        assert _exchange(server.port, f"GET http://localhost:{origin}/ HTTP/1.1\r\n\r\n".encode()) == b""
    finally:
        server.shutdown()
    assert "Access denied for client 127.0.0.1" in log.getvalue()


def test_host_allowed_matches_exact_and_subdomains_only():
    assert host_allowed("github.com", ["github.com"])
    assert host_allowed("api.github.com", ["github.com"])
    assert not host_allowed("github.com.attacker.net", ["github.com"])  # suffix overlap (ADR 0051)
    assert not host_allowed("evilgithub.com", ["github.com"])  # prefix overlap


@pytest.mark.parametrize("domain", ["github.com", "api.github.com", "a-b1.example.org", "x.co"])
def test_domain_from_filter_pattern_round_trips_the_renderer(domain):
    assert domain_from_filter_pattern(egress._filter_pattern(domain)) == domain


def test_domain_from_filter_pattern_rejects_foreign_patterns():
    with pytest.raises(ValueError):
        domain_from_filter_pattern("github.com")


def test_load_config_reads_the_rendered_config(tmp_path):
    """The rendered tinyproxy.conf/filter pair is the proxy's config — Port, ports, clients, domains."""
    cfg = egress.EgressConfig(allowlist=("github.com", "example.org"))
    conf = tmp_path / "tinyproxy.conf"
    flt = tmp_path / "filter.txt"
    conf.write_text(egress.render_proxy_config(cfg).replace(egress.FILTER_PATH, str(flt)))
    flt.write_text(egress.render_filter_file(cfg))
    loaded = load_config(conf)
    assert loaded.port == egress.PROXY_PORT_IN_CONTAINER
    assert loaded.connect_ports == frozenset({443, 80})
    assert loaded.allowed_domains == ("github.com", "example.org")
    assert loaded.client_subnets == tuple(ipaddress.ip_network(s) for s in cfg.client_subnets)


def test_load_config_refuses_default_allow(tmp_path):
    """Without Filter + FilterDefaultDeny Yes the proxy must not start (it would allow everything)."""
    conf = tmp_path / "tinyproxy.conf"
    conf.write_text(f"Port {egress.PROXY_PORT_IN_CONTAINER}\n")
    with pytest.raises(ValueError, match="FilterDefaultDeny"):
        load_config(conf)
    conf.write_text(f'Port {egress.PROXY_PORT_IN_CONTAINER}\nFilter "{tmp_path}/filter.txt"\n')
    with pytest.raises(ValueError, match="FilterDefaultDeny"):
        load_config(conf)
