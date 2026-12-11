"""scripts/sonar_probe.py: the curl-alike contract of scripts/sonar-scan.sh (exit codes, body, status).

Runs the helper as a subprocess against local HTTP stubs — the contract sonar-scan.sh relies on:
exit 0/22/6/28 like curl -f, body via --output, status via --write-status.
"""

from __future__ import annotations

import base64
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROBE = Path(__file__).resolve().parent.parent / "scripts" / "sonar_probe.py"

EXIT_HTTP = 22
EXIT_CONN = 6
EXIT_TIMEOUT = 28


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Handler(BaseHTTPRequestHandler):
    """Configurable stub: status, body, delay; records the last request's method and auth header."""

    status = 200
    body = b'{"health": "GREEN"}'
    delay = 0.0
    seen_auth: str | None = None
    seen_method: str | None = None

    def _handle(self) -> None:
        type(self).seen_method = self.command
        type(self).seen_auth = self.headers.get("Authorization")
        if type(self).delay:
            time.sleep(type(self).delay)
        body = type(self).body
        self.send_response(type(self).status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _handle  # noqa: N815 — BaseHTTPRequestHandler-API
    do_POST = _handle  # noqa: N815

    def log_message(self, *_args):
        pass


@contextmanager
def _serve(classes: list[type[_Handler]] | None = None, **attrs: object) -> Iterator[str]:
    """Serve a fresh stub class (appended to `classes` when given) with `attrs`; yield its base URL."""
    handler = type("Stub", (_Handler,), dict(attrs))
    handler.seen_auth = None
    handler.seen_method = None
    if classes is not None:
        classes.append(handler)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def _run(url: str, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(PROBE), url, *args], capture_output=True, text=True, timeout=timeout)


def test_200_writes_body_and_exits_zero(tmp_path):
    with _serve() as url:
        out = tmp_path / "body.json"
        p = _run(f"{url}/api/system/health", "--output", str(out))
    assert p.returncode == 0, p.stderr
    assert out.read_text() == '{"health": "GREEN"}'


def test_http_error_exits_22_and_still_writes_body(tmp_path):
    with _serve(status=404, body=b"not found") as url:
        out = tmp_path / "body.txt"
        p = _run(f"{url}/x", "--output", str(out))
    assert p.returncode == EXIT_HTTP, p.stderr
    assert out.read_text() == "not found"


def test_connection_failure_exits_6(tmp_path):
    p = _run(f"http://127.0.0.1:{_closed_port()}/x", "--max-time", "2")
    assert p.returncode == EXIT_CONN, p.stdout + p.stderr


def test_timeout_exits_28(tmp_path):
    with _serve(delay=1.5) as url:
        p = _run(f"{url}/slow", "--max-time", "0.3")
    assert p.returncode == EXIT_TIMEOUT, p.stdout + p.stderr


def test_write_status_appends_the_status_code(tmp_path):
    with _serve(status=503) as url:
        out = tmp_path / "body.txt"
        p = _run(f"{url}/x", "--output", str(out), "--write-status")
    assert p.returncode == EXIT_HTTP
    assert p.stdout == "503\n"
    assert out.read_text() == '{"health": "GREEN"}'  # stub default body


def test_output_is_truncated_before_the_request(tmp_path):
    """A failed request must not leave the previous body behind (the readiness loop reuses the file)."""
    out = tmp_path / "body.json"
    out.write_text('{"health": "GREEN"}')
    p = _run(f"http://127.0.0.1:{_closed_port()}/x", "--output", str(out), "--max-time", "2")
    assert p.returncode == EXIT_CONN
    assert out.read_text() == ""


def test_user_sends_basic_auth():
    handlers: list[type[_Handler]] = []
    with _serve(handlers) as url:
        p = _run(f"{url}/x", "--user", "tok:")
    assert p.returncode == 0, p.stderr
    assert handlers[0].seen_auth == "Basic " + base64.b64encode(b"tok:").decode()


def test_method_post_is_sent():
    handlers: list[type[_Handler]] = []
    with _serve(handlers) as url:
        p = _run(f"{url}/api/user_tokens/generate", "--method", "POST")
    assert p.returncode == 0, p.stderr
    assert handlers[0].seen_method == "POST"


def test_body_goes_to_stdout_without_output():
    with _serve(body=b"plain") as url:
        p = _run(f"{url}/x")
    assert p.returncode == 0
    assert p.stdout == "plain"
