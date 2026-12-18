"""The memory gateway service (ADR 0095, #632): MCP tools, session registry, forwarding and trust framing."""

# ruff: noqa: F811  (fabrikant_home fixture imported from test_server_api)

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from helpers import put_run
from test_server_api import fabrikant_home  # noqa: F401

from fabrikant import cli, config
from fabrikant.memory import gateway, gateway_service, run_reads
from fabrikant.memory.run_store import run_memory_store

CREDENTIAL = "gateway-credential-0123456789"
RUN_TOKEN = "fbk_run_secret-token-value"
SESSION = "fbk_ses_opaque-session-id"
NONCE = "0123456789abcdef"


class _FakeGateway:
    """A fake ``POST /api/memory-gateway`` route that records requests and answers a configured response."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.payload: object = {"run_id": "r1", "replay": False, "result": {"memories": []}}
        self.raw: bytes | None = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                fake.requests.append(
                    {
                        "path": self.path,
                        "headers": dict(self.headers.items()),
                        "body": json.loads(self.rfile.read(length) or b"{}"),
                    }
                )
                body = fake.raw if fake.raw is not None else json.dumps(fake.payload).encode()
                self.send_response(fake.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


@pytest.fixture
def fake_server():
    server = _FakeGateway()
    yield server
    server.close()


@pytest.fixture
def service(fake_server) -> gateway_service.GatewayService:
    svc = gateway_service.GatewayService(
        gateway_service.GatewayConfig(server_url=fake_server.url, credential=CREDENTIAL, listen=("127.0.0.1", 0))
    )
    svc.register(SESSION, RUN_TOKEN, NONCE)
    return svc


def _live_start(svc: gateway_service.GatewayService):
    httpd = gateway_service.make_server(svc)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def _request(url: str, method: str = "POST", body: bytes | None = None, headers: dict[str, str] | None = None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


# ---------------------------------------------------------------- configuration


def test_config_reads_env_and_rejects_missing_or_malformed_values(monkeypatch):
    for var in (
        gateway.TOKEN_VAR,
        gateway.SERVICE_URL_VAR,
        gateway_service.LISTEN_VAR,
        gateway_service.SERVER_URL_VAR,
        "FABRIKANT_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ValueError, match=gateway.TOKEN_VAR):
        gateway_service.GatewayConfig.from_env()
    monkeypatch.setenv(gateway.TOKEN_VAR, CREDENTIAL)
    with pytest.raises(ValueError, match=gateway_service.LISTEN_VAR):
        gateway_service.GatewayConfig.from_env()
    monkeypatch.setenv(gateway_service.LISTEN_VAR, "nope")
    with pytest.raises(ValueError, match="listen"):
        gateway_service.GatewayConfig.from_env()
    monkeypatch.setenv(gateway_service.LISTEN_VAR, "127.0.0.1:8765")
    assert gateway_service.listen_address() == ("127.0.0.1", 8765)
    monkeypatch.setenv(gateway_service.LISTEN_VAR, "[::1]:0")
    assert gateway_service.listen_address() == ("::1", 0)
    monkeypatch.setenv(gateway_service.LISTEN_VAR, "127.0.0.1:8765")
    monkeypatch.setenv(gateway_service.SERVER_URL_VAR, "file:///etc/passwd")
    with pytest.raises(ValueError, match="server URL"):
        gateway_service.server_url()
    monkeypatch.setenv(gateway_service.SERVER_URL_VAR, "http://example.test:8321/")
    cfg = gateway_service.GatewayConfig.from_env()
    assert cfg.server_url == "http://example.test:8321"
    assert cfg.credential == CREDENTIAL
    monkeypatch.setenv("FABRIKANT_URL", "https://server.example")
    monkeypatch.delenv(gateway_service.SERVER_URL_VAR)
    assert gateway_service.server_url() == "https://server.example"
    monkeypatch.delenv("FABRIKANT_URL")
    assert gateway_service.server_url() == f"http://127.0.0.1:{config.DEFAULT_PORT}"


def test_registry_missing_listen_returns_none(monkeypatch):
    monkeypatch.delenv(gateway_service.LISTEN_VAR, raising=False)
    assert gateway_service.listen_address() is None


# ---------------------------------------------------------------- forwarding / tools


@pytest.mark.parametrize(
    ("tool", "arguments", "trust"),
    [
        ("memory_list", {"kind": "convention", "limit": 5}, "trusted"),
        ("memory_get", {"memory_id": "mem_1"}, "trusted"),
        ("memory_search", {"query": "router", "limit": 3}, "trusted"),
        ("memory_proposed_in_run", {}, "unapproved"),
    ],
)
def test_each_tool_forwards_credential_run_token_and_arguments(service, fake_server, tool, arguments, trust):
    result = service.call_tool(SESSION, tool, arguments)
    assert result == {"memories": [], "trust": trust, "nonce": NONCE}
    (request,) = fake_server.requests
    assert request["path"] == gateway.PATH
    assert request["headers"]["Authorization"] == f"Bearer {CREDENTIAL}"
    assert request["headers"][gateway.RUN_TOKEN_HEADER] == RUN_TOKEN
    assert request["body"] == {"tool": tool, "arguments": arguments}


def test_server_result_is_unchanged_and_trust_framed(service, fake_server):
    payload = {
        "run_id": "r1",
        "replay": False,
        "result": {
            "memories": [{"memory_id": "mem_1", "title": "Use the v2 router"}],
            "truncated": True,
            "unavailable": [{"memory_id": "mem_2", "version": 1}],
        },
    }
    fake_server.payload = payload
    result = service.call_tool(SESSION, "memory_list", {})
    assert result["memories"] == payload["result"]["memories"]
    assert result["truncated"] is True and result["unavailable"] == [{"memory_id": "mem_2", "version": 1}]
    assert result["trust"] == "trusted" and result["nonce"] == NONCE
    fake_server.payload = {"result": {"proposals": [{"run_id": "r1", "status": "unapproved"}]}}
    proposals = service.call_tool(SESSION, "memory_proposed_in_run", {})
    assert proposals == {
        "proposals": [{"run_id": "r1", "status": "unapproved"}],
        "trust": "unapproved",
        "nonce": NONCE,
    }


def test_unknown_tool_and_unknown_session_are_refused_without_forwarding(service, fake_server):
    with pytest.raises(gateway_service.GatewayError, match="unknown memory tool"):
        service.call_tool(SESSION, "memory_write", {})
    with pytest.raises(gateway_service.GatewayError, match="unknown or has ended") as err:
        service.call_tool("fbk_ses_missing", "memory_list", {})
    assert err.value.status == 401
    assert fake_server.requests == []


def test_server_errors_map_to_tool_errors_and_never_leak_secrets(service, fake_server, caplog):
    caplog.set_level(logging.DEBUG)
    fake_server.status = 401
    fake_server.payload = {"error": f"bad {CREDENTIAL} {RUN_TOKEN}"}
    with pytest.raises(gateway_service.GatewayError) as err:
        service.call_tool(SESSION, "memory_list", {})
    assert "run token" in str(err.value)
    assert CREDENTIAL not in str(err.value) and RUN_TOKEN not in str(err.value)

    fake_server.status = 404
    fake_server.payload = {"error": "no route"}
    with pytest.raises(gateway_service.GatewayError, match="not enabled"):
        service.call_tool(SESSION, "memory_list", {})

    fake_server.status = 500
    fake_server.payload = {"error": f"boom {CREDENTIAL} {RUN_TOKEN}"}
    with pytest.raises(gateway_service.GatewayError) as err:
        service.call_tool(SESSION, "memory_list", {})
    message = str(err.value)
    assert "boom" in message and CREDENTIAL not in message and RUN_TOKEN not in message

    fake_server.status = 500
    fake_server.raw = b"not json"
    with pytest.raises(gateway_service.GatewayError, match="HTTP 500"):
        service.call_tool(SESSION, "memory_list", {})

    log_text = "".join(r.getMessage() + "\n" for r in caplog.records)
    assert CREDENTIAL not in log_text and RUN_TOKEN not in log_text


def test_unreachable_malformed_and_oversized_server_answers_become_errors(service, fake_server, monkeypatch):
    fake_server.close()  # connection refused on the configured URL
    with pytest.raises(gateway_service.GatewayError, match="unreachable"):
        service.call_tool(SESSION, "memory_list", {})


def test_bad_and_oversized_success_payloads(service, fake_server):
    fake_server.raw = b"not json"
    with pytest.raises(gateway_service.GatewayError, match="malformed"):
        service.call_tool(SESSION, "memory_list", {})
    fake_server.raw = b"[]"
    with pytest.raises(gateway_service.GatewayError, match="malformed"):
        service.call_tool(SESSION, "memory_list", {})
    fake_server.raw = json.dumps({"result": "not an object"}).encode()
    with pytest.raises(gateway_service.GatewayError, match="malformed"):
        service.call_tool(SESSION, "memory_list", {})
    fake_server.raw = b"x" * (gateway_service.MAX_RESPONSE_BYTES + 1)
    with pytest.raises(gateway_service.GatewayError, match="larger than"):
        service.call_tool(SESSION, "memory_list", {})


# ---------------------------------------------------------------- MCP endpoint


def _rpc(method: str, params: dict | None = None, id_: int = 1) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}).encode()


def test_mcp_lists_exactly_the_four_tools_and_calls_through_the_sdk(service, fake_server):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        gateway.SESSION_HEADER: SESSION,
    }
    listed = service.handle_mcp(headers, _rpc("tools/list"))
    assert listed.status == 200
    message = json.loads(listed.body)
    names = {tool["name"] for tool in message["result"]["tools"]}
    assert names == set(run_reads.TOOLS) == {"memory_list", "memory_get", "memory_search", "memory_proposed_in_run"}
    assert all(tool["description"] for tool in message["result"]["tools"])

    call = service.handle_mcp(
        headers,
        _rpc("tools/call", {"name": "memory_search", "arguments": {"query": "router endpoint", "limit": 2}}),
    )
    assert call.status == 200
    payload = json.loads(call.body)["result"]
    assert payload["isError"] is False
    assert payload["structuredContent"] == {"memories": [], "trust": "trusted", "nonce": NONCE}
    assert fake_server.requests[-1]["body"] == {
        "tool": "memory_search",
        "arguments": {"query": "router endpoint", "limit": 2},
    }


def test_mcp_tool_error_maps_to_is_error(service, fake_server):
    fake_server.status = 500
    fake_server.payload = {"error": "upstream broke"}
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        gateway.SESSION_HEADER: SESSION,
    }
    resp = service.handle_mcp(headers, _rpc("tools/call", {"name": "memory_list", "arguments": {}}))
    assert resp.status == 200
    result = json.loads(resp.body)["result"]
    assert result["isError"] is True
    assert "upstream broke" in json.dumps(result)


def test_mcp_refuses_missing_revoked_session_unknown_tool_origin_and_oversized_body(service, fake_server):
    call = _rpc("tools/call", {"name": "memory_list", "arguments": {}})
    missing = service.handle_mcp({"Content-Type": "application/json"}, call)
    assert missing.status == 401 and "unknown or has ended" in missing.body.decode()
    service.revoke(SESSION)
    revoked = service.handle_mcp({gateway.SESSION_HEADER: SESSION}, call)
    assert revoked.status == 401
    service.register(SESSION, RUN_TOKEN, NONCE)
    unknown = service.handle_mcp(
        {gateway.SESSION_HEADER: SESSION}, _rpc("tools/call", {"name": "memory_write", "arguments": {}})
    )
    assert unknown.status == 404 and "unknown memory tool" in unknown.body.decode()
    origin = service.handle_mcp({gateway.SESSION_HEADER: SESSION, "Origin": "https://evil"}, call)
    assert origin.status == 403
    big = service.handle_mcp({gateway.SESSION_HEADER: SESSION}, b"x" * (gateway_service.MAX_BODY_BYTES + 1))
    assert big.status == 413
    bearer = service.handle_mcp(
        {
            "Authorization": f"Bearer {SESSION}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        _rpc("tools/list"),
    )
    assert bearer.status == 200
    assert fake_server.requests == []


# ---------------------------------------------------------------- session registry and HTTP listener


def _reg_body(**kw) -> bytes:
    return json.dumps({"session_id": SESSION, "run_token": RUN_TOKEN, **kw}).encode()


def test_registration_endpoint_requires_credential_and_validates_body(service):
    auth = {"Authorization": f"Bearer {CREDENTIAL}"}
    assert service.handle_registration("POST", gateway.SESSIONS_PATH, {}, _reg_body()).status == 401
    assert (
        service.handle_registration(
            "POST", gateway.SESSIONS_PATH, {"Authorization": "Bearer wrong"}, _reg_body()
        ).status
        == 401
    )
    assert (
        service.handle_registration(
            "POST", gateway.SESSIONS_PATH, {**auth, "Origin": "https://evil"}, _reg_body()
        ).status
        == 403
    )
    for bad in (
        b"not json",
        b"[]",
        json.dumps({"session_id": ""}).encode(),
        json.dumps({"session_id": "s", "run_token": 3}).encode(),
        json.dumps({"session_id": "s", "run_token": "t", "nonce": 1}).encode(),
    ):
        assert service.handle_registration("POST", gateway.SESSIONS_PATH, auth, bad).status == 400
    assert service.handle_registration("GET", gateway.SESSIONS_PATH, auth, b"").status == 405
    assert service.handle_registration("POST", "/elsewhere", auth, b"").status == 404
    ok = service.handle_registration(
        "POST", gateway.SESSIONS_PATH, auth, _reg_body(session_id="fbk_ses_new", run_token="fbk_run_new", nonce="abc")
    )
    assert ok.status == 200 and json.loads(ok.body)["nonce"] == "abc"
    assert service.resolve("fbk_ses_new").run_token == "fbk_run_new"
    revoked = service.handle_registration("DELETE", f"{gateway.SESSIONS_PATH}/fbk_ses_new", auth, b"")
    assert revoked.status == 200 and service.resolve("fbk_ses_new") is None
    assert service.handle_registration("DELETE", gateway.SESSIONS_PATH + "/", auth, b"").status == 400
    unknown = service.handle_registration("POST", "/elsewhere", auth, b"")
    assert unknown.status == 404


def test_register_generates_nonce_when_absent(service):
    session = service.register("fbk_ses_two", RUN_TOKEN)
    assert len(session.nonce) == 16 and session.session_id == "fbk_ses_two"


def test_http_listener_serves_registration_and_mcp(service, fake_server):
    httpd, base = _live_start(service)
    try:
        auth_headers = {"Authorization": f"Bearer {CREDENTIAL}", "Content-Type": "application/json"}
        status, body, _ = _request(
            f"{base}{gateway.SESSIONS_PATH}",
            "POST",
            _reg_body(session_id="fbk_ses_live", run_token=RUN_TOKEN),
            auth_headers,
        )
        assert status == 200 and json.loads(body)["session_id"] == "fbk_ses_live"
        mcp_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            gateway.SESSION_HEADER: "fbk_ses_live",
        }
        status, body, _ = _request(f"{base}{gateway_service.PATH}", "POST", _rpc("tools/list"), mcp_headers)
        assert status == 200 and len(json.loads(body)["result"]["tools"]) == 4
        status, body, _ = _request(f"{base}{gateway_service.PATH}", "GET", None, mcp_headers)
        assert status == 405
        status, body, _ = _request(f"{base}/nope", "GET")
        assert status == 404
        for method in ("PUT", "PATCH", "HEAD", "OPTIONS"):
            assert _request(f"{base}/nope", method)[0] == 404
        bad_length = urllib.request.Request(
            f"{base}{gateway_service.PATH}",
            data=b"{}",
            method="POST",
            headers={"Content-Length": "not-a-number"},
        )
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(bad_length, timeout=5)
        assert err.value.code == 413
        status, body, _ = _request(
            f"{base}{gateway.SESSIONS_PATH}/fbk_ses_live", "DELETE", None, {"Authorization": f"Bearer {CREDENTIAL}"}
        )
        assert status == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_http_listener_rejects_invalid_content_length(service):
    httpd, base = _live_start(service)
    try:
        # A too-large declared body is refused before reading it.
        req = urllib.request.Request(
            f"{base}{gateway_service.PATH}",
            data=b"{}",
            method="POST",
            headers={"Content-Length": str(gateway_service.MAX_BODY_BYTES + 1)},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                status = resp.status
        except urllib.error.HTTPError as e:
            status = e.code
        assert status == 413
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---------------------------------------------------------------- engine side (#632)


@pytest.fixture
def running_run(fabrikant_home):
    put_run("uitest", {"id": "20261218-run", "loop": "t", "status": "running", "started": "2026-12-18T00:00:00"})
    return "20261218-run"


def test_engine_registers_session_id_and_never_hands_out_the_run_token(running_run, service, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv(gateway.TOKEN_VAR, CREDENTIAL)
    httpd, base = _live_start(service)
    try:
        monkeypatch.setenv(gateway.SERVICE_URL_VAR, base)
        with gateway.session(running_run) as session_id:
            assert session_id.startswith(gateway.SESSION_PREFIX)
            assert not session_id.startswith("fbk_run_")
            assert gateway.current_session_id() == session_id
            token = gateway.current_run_token()
            assert token.startswith("fbk_run_") and token != session_id
            registered = service.resolve(session_id)
            assert registered is not None and registered.run_token == token
            assert run_memory_store().token_run(token) == running_run
        assert service.resolve(session_id) is None
        assert run_memory_store().token_run(token) is None
    finally:
        httpd.shutdown()
        httpd.server_close()
    logs = "".join(r.getMessage() + "\n" for r in caplog.records)
    assert CREDENTIAL not in logs and token not in logs


def test_engine_registration_failure_loses_reads_but_never_the_step(running_run, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv(gateway.TOKEN_VAR, CREDENTIAL)
    monkeypatch.setenv(gateway.SERVICE_URL_VAR, "http://127.0.0.1:1")
    with gateway.session(running_run) as session_id:
        assert session_id == "" and gateway.current_session_id() == "" and gateway.current_run_token() == ""
    # The minted token was revoked on the failed registration path.
    with run_memory_store()._sql.read_tx() as conn:  # noqa: SLF001
        from sqlalchemy import select

        from fabrikant.runschema import run_memory_tokens

        assert conn.execute(select(run_memory_tokens)).first() is None
    logs = "".join(r.getMessage() + "\n" for r in caplog.records)
    assert CREDENTIAL not in logs


def test_session_registry_client_reports_http_and_network_errors(monkeypatch):
    with pytest.raises(RuntimeError, match="unreachable"):
        gateway.register_session("http://127.0.0.1:1", "s", "t", "n")

    class _HTTPErrorHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.send_response(500)
            self.end_headers()

        do_DELETE = do_POST

        def log_message(self, *args: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _HTTPErrorHandler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        with pytest.raises(RuntimeError, match="HTTP 500"):
            gateway.register_session(base, "s", "t", "n")
        with pytest.raises(RuntimeError, match="HTTP 500"):
            gateway.revoke_session(base, "s")
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_serve_builds_server_and_stops_on_interrupt(monkeypatch):
    cfg = gateway_service.GatewayConfig(
        server_url="http://example.test", credential=CREDENTIAL, listen=("127.0.0.1", 0)
    )
    events = []

    class _FakeServer:
        server_address = ("127.0.0.1", 8765)

        def serve_forever(self):
            events.append("serve")
            raise KeyboardInterrupt

        def server_close(self):
            events.append("close")

    server = _FakeServer()
    monkeypatch.setattr(gateway_service, "make_server", lambda svc, address: server)
    gateway_service.serve(cfg)
    assert events == ["serve", "close"]


def test_cli_memory_gateway_serve_success_and_errors(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(gateway_service, "serve", lambda: calls.append("serve"))
    cli.main(["memory-gateway", "serve"])
    assert calls == ["serve"]

    def _boom():
        raise ValueError("bad config")

    monkeypatch.setattr(gateway_service, "serve", _boom)
    with pytest.raises(SystemExit) as e:
        cli.main(["memory-gateway", "serve"])
    assert e.value.code == 1 and "bad config" in capsys.readouterr().out
