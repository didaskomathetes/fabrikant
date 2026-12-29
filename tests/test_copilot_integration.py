"""The chat copilot with its read-only tools, end to end (ADR 0078, "Chat copilot").

- HTTP providers: a stub OpenAI-compatible server issues tool calls; the chat (``POST /api/chat`` on a live
  fabrikant server) runs them in-process and answers with what the tools read — masked, within the loop limits.
- CLI providers: the MCP endpoint ``POST /api/chat/mcp`` with the SDK's own streamable-HTTP client: the token of
  one chat request authenticates; no token, a wrong, revoked or expired one, a tool outside the set and a response
  to a decision request are refused. A stand-in CLI reaches the endpoint with the token the chat minted for it.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2
import pytest
from conftest import SERVER_POLL_INTERVAL_S
from helpers import not_none, put_run
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from fabrikant import auth, chat, llm, llm_cli, sandbox
from fabrikant.copilot import fncall, mcp_http, tools
from fabrikant.copilot import scope as copilot_scope
from fabrikant.decisions import service as decisions
from fabrikant.execution import registry as execution_registry
from fabrikant.i18n import t
from fabrikant.secrets import MASKED_VALUE

SECRET = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def project(projects_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    spec = projects_dir / "p.fabrikant.yaml"
    spec.write_text(
        f"name: p\nroot: {root}\ndescription: the demo project\nloops:\n"
        "  build:\n    steps:\n      - type: shell\n        cmd: make\n"
        f"        env:\n          API_TOKEN: {SECRET}\n"
    )
    put_run("p", {"id": "2026-01-01-01-build", "project": "p", "loop": "build", "status": "fail", "steps": []})
    return spec


class StubLLM:
    """An OpenAI-compatible endpoint that answers from a script: each entry is the assistant message of one turn
    (a callable gets the request's messages). It records every request body."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.script: list = []
        self.status = 200
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 — http.server's name
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.requests.append(body)
                if stub.status != 200 and "tools" in body:
                    self.send_response(stub.status)
                    self.end_headers()
                    return
                step = stub.script.pop(0) if stub.script else {"content": "done"}
                message = step(body["messages"]) if callable(step) else step
                out = json.dumps({"choices": [{"message": message, "finish_reason": "stop"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(SERVER_POLL_INTERVAL_S,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1/chat/completions"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub_llm(monkeypatch, tmp_path):
    stub = StubLLM()
    monkeypatch.setattr(llm, "_ACTIVE_FILE", tmp_path / "active_llm")
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "stub")
    monkeypatch.setenv("FABRIKANT_LLM_STUB_URL", stub.url)
    monkeypatch.setenv("FABRIKANT_LLM_STUB_MODEL", "m")
    llm.reset_cache()
    yield stub
    stub.close()


PASSWORD = "correct-horse-battery-staple"
OPERATOR = auth.Principal("oper", auth.OPERATOR)


@pytest.fixture(autouse=True)
def logged_in(monkeypatch):
    """Authentication on, with one user per role (ADR 0030): the copilot's tools exist only for logged-in users."""
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    monkeypatch.delenv(mcp_http.LISTEN_VAR, raising=False)
    monkeypatch.delenv("FABRIKANT_CHAT_MCP_URL", raising=False)
    auth._sessions.clear()
    for role in auth.ROLES:
        auth.add_user(role, PASSWORD, role)


@pytest.fixture
def server_url(live_server, clean_token):
    return live_server()


@pytest.fixture
def listener():
    """The chat MCP endpoint's own listener on a free loopback port → its base URL."""
    server = not_none(mcp_http.start_listener(("127.0.0.1", 0)))
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _post(url, body, headers=None):
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read().decode(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), dict(e.headers)


def _session(url: str, user: str) -> dict[str, str]:
    status, body, headers = _post(url + "/api/login", {"user": user, "password": PASSWORD})
    assert status == 200, body
    return {"Cookie": headers["Set-Cookie"].split(";")[0], auth.CSRF_HEADER: json.loads(body)["csrf"]}


def _chat(url: str, message: str, user: str = auth.OPERATOR) -> str:
    status, body, _ = _post(f"{url}/api/chat", {"message": message}, _session(url, user))
    assert status == 200, body
    return json.loads(body)["reply"]


def _call(name: str, args: dict, call_id: str = "c1") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _tool_results(messages: list[dict]) -> list[dict]:
    return [json.loads(m["content"]) for m in messages if m["role"] == "tool"]


# ---------------------------------------------------------------- HTTP providers: function calling


def test_http_provider_reads_through_tools_and_answers(stub_llm, project, server_url):
    stub_llm.script = [
        {"content": None, "tool_calls": [_call("get_spec", {"project": "p"}, "a"), _call("list_runs", {}, "b")]},
        lambda messages: {"content": "description: " + _tool_results(messages)[0]["description"]},
    ]

    assert _chat(server_url, "what does p do?") == "description: the demo project"

    first, second = stub_llm.requests
    assert {t["function"]["name"] for t in first["tools"]} == tools.TOOL_NAMES
    assert SECRET not in json.dumps(first)  # the summary holds no spec text
    spec, runs = _tool_results(second["messages"])
    assert spec["loops"]["build"]["steps"][0]["env"]["API_TOKEN"] == MASKED_VALUE
    assert runs["runs"][0]["id"] == "2026-01-01-01-build"
    assert SECRET not in json.dumps(second)


def test_tool_errors_go_back_to_the_model(stub_llm, project, server_url):
    stub_llm.script = [
        {"content": "", "tool_calls": [_call("start_run", {"project": "p", "loop": "build"}), _call("get_spec", {})]},
        lambda messages: {"content": json.dumps(_tool_results(messages))},
    ]

    errors = json.loads(_chat(server_url, "start it"))
    assert "start_run" in errors[0]["error"]
    assert "error" in errors[1]


# ---------------------------------------------------------------- no tools without a login (ADR 0064 "Profiles")


def test_auth_none_means_no_tools(stub_llm, project, server_url, monkeypatch):
    monkeypatch.setenv("FABRIKANT_AUTH", "none")
    stub_llm.script = [{"content": "from the summary"}]

    status, body, _ = _post(f"{server_url}/api/chat", {"message": "what does p do?"})

    reply = json.loads(body)["reply"]
    assert status == 200 and reply.startswith("from the summary") and "FABRIKANT_AUTH" in reply
    assert "tools" not in stub_llm.requests[0]
    assert "p: build (fail)" in stub_llm.requests[0]["messages"][0]["content"]


def test_the_api_token_gets_no_tools(stub_llm, project, server_url, monkeypatch):
    """A tool scope (and a chat token) exists only for a logged-in session, never for the shared API token."""
    monkeypatch.setenv("FABRIKANT_TOKEN", "the-api-token")
    minted = []
    monkeypatch.setattr(copilot_scope, "mint", lambda scope: minted.append(scope) or "x")
    stub_llm.script = [{"content": "from the summary"}]

    status, body, _ = _post(f"{server_url}/api/chat", {"message": "hi"}, {"Authorization": "Bearer the-api-token"})

    assert status == 200 and "FABRIKANT_AUTH" in json.loads(body)["reply"]
    assert "tools" not in stub_llm.requests[0] and minted == []


def test_the_cli_chat_gets_no_tools(stub_llm, project):
    stub_llm.script = [{"content": "from the summary"}]
    reply = chat._chat("hi", who=auth.Principal("cli:me", auth.ADMIN))  # `fabrikant chat`: no session
    assert reply.startswith("from the summary") and "tools" not in stub_llm.requests[0]


@pytest.mark.parametrize("role", [auth.OPERATOR, auth.ADMIN])
def test_the_session_users_role_decides_the_tools(stub_llm, project, server_url, role):
    stub_llm.script = [{"content": "ok"}]
    assert _chat(server_url, "hi", role) == "ok"
    offered = {t["function"]["name"] for t in stub_llm.requests[0]["tools"]}
    assert offered == tools.tools_for(role) and {"get_spec", "list_runs"} <= offered


def test_a_viewer_cannot_post_to_the_chat_but_reads_with_tools_in_the_registry(stub_llm, project, server_url):
    status, _, _ = _post(f"{server_url}/api/chat", {"message": "hi"}, _session(server_url, auth.VIEWER))
    assert status == 403  # the chat endpoint itself needs `operator` (ADR 0030)
    stub_llm.script = [{"content": "ok"}]
    assert chat._chat("hi", tool_user=auth.Principal("vera", auth.VIEWER)) == "ok"
    offered = {t["function"]["name"] for t in stub_llm.requests[0]["tools"]}
    assert offered == tools.tools_for(auth.VIEWER)


def test_rounds_are_limited_then_an_answer_without_tools(stub_llm, project, monkeypatch):
    monkeypatch.setattr(fncall, "MAX_ROUNDS", 3)
    stub_llm.script = [{"content": "", "tool_calls": [_call("list_projects", {})]} for _ in range(3)]
    stub_llm.script.append({"content": "final"})

    assert chat._chat("loop forever", tool_user=OPERATOR) == "final"
    assert len(stub_llm.requests) == 4
    assert stub_llm.requests[-1]["tool_choice"] == "none"


def test_calls_per_round_are_limited(stub_llm, project, monkeypatch):
    monkeypatch.setattr(fncall, "MAX_CALLS_PER_ROUND", 2)
    stub_llm.script = [
        {"content": "", "tool_calls": [_call("list_projects", {}, f"c{i}") for i in range(4)]},
        lambda messages: {"content": json.dumps(["error" in r for r in _tool_results(messages)])},
    ]

    assert json.loads(chat._chat("many", tool_user=OPERATOR)) == [False, False, True, True]


def test_cancel_stops_the_tool_loop(stub_llm, project):
    cancel = threading.Event()

    def cancel_then_call(messages):
        cancel.set()  # the user presses cancel while the model asks for a tool
        return {"content": "", "tool_calls": [_call("list_projects", {})]}

    stub_llm.script = [cancel_then_call, {"content": "never"}]

    assert chat._llm_chat("hi", cancel, "r1", OPERATOR) == chat.t("chat.cancelled")
    assert len(stub_llm.requests) == 1


def test_deadline_bounds_the_whole_request(stub_llm, project):
    scope = copilot_scope.ChatScope(user="u", chat_id="c", tools=tools.TOOL_NAMES)
    stub_llm.script = [{"content": "", "tool_calls": [_call("list_projects", {})]}]
    ticks = iter([0.0, 0.0, 0.0, 999.0])
    prov = not_none(llm.active_provider())

    with pytest.raises(fncall.DeadlineExceeded):
        fncall.answer(prov, "s", "u", scope=scope, timeout=10, max_tokens=100, clock=lambda: next(ticks))


def test_provider_without_function_calling_answers_from_the_summary(stub_llm, project):
    stub_llm.status = 400  # refuses the tools parameter
    stub_llm.script = [{"content": "from the summary"}]

    assert chat._chat("hi", tool_user=OPERATOR) == "from the summary"
    assert "tools" not in stub_llm.requests[-1]
    assert "p: build (fail)" in stub_llm.requests[-1]["messages"][0]["content"]


# ---------------------------------------------------------------- CLI providers: MCP on its own listener


def _mcp(url: str, token: str | None, action):
    """Run ``action(client)`` with the SDK's streamable-HTTP client, sending ``token`` as the bearer."""

    async def go():
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with httpx2.AsyncClient(headers=headers, timeout=30) as http:
            transport = streamable_http_client(url + mcp_http.PATH, http_client=http, terminate_on_close=False)
            async with Client(transport) as client:
                return await action(client)

    return asyncio.run(go())


def _scope(role: str = auth.OPERATOR, **kw) -> copilot_scope.ChatScope:
    return copilot_scope.ChatScope(user="ada", chat_id="c", tools=tools.tools_for(role), role=role, **kw)


def test_mcp_with_the_chat_token(project, listener):
    with copilot_scope.minted(_scope()) as token:
        listed = _mcp(listener, token, lambda c: c.list_tools())
        result = _mcp(listener, token, lambda c: c.call_tool("get_spec", {"project": "p"}))

    assert {t.name for t in listed.tools} == tools.TOOL_NAMES
    assert [t.name for t in listed.tools if not t.annotations.read_only_hint] == [
        "create_spec_change",
        "propose_memory",
    ]
    assert not result.is_error
    assert result.structured_content["loops"]["build"]["steps"][0]["env"]["API_TOKEN"] == MASKED_VALUE
    assert SECRET not in json.dumps(result.structured_content)


@pytest.mark.parametrize("token", [None, "wrong-token"])
def test_mcp_refuses_without_or_with_a_wrong_token(project, listener, token):
    with copilot_scope.minted(_scope()):
        status, body, headers = _post(
            listener + mcp_http.PATH,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"Authorization": f"Bearer {token}"} if token else {},
        )
    assert status == 401
    assert headers["WWW-Authenticate"].startswith("Bearer")
    assert json.loads(body)["error"]["code"] == -32001


def test_mcp_refuses_a_revoked_or_expired_token(project, listener):
    with copilot_scope.minted(_scope()) as revoked:
        pass
    expired = copilot_scope.mint(_scope(expires_at=time.monotonic() - 1))
    for token in (revoked, expired):
        status, _, _ = _post(
            listener + mcp_http.PATH,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"Authorization": f"Bearer {token}"},
        )
        assert status == 401


def test_the_listener_serves_only_the_mcp_path(project, listener, server_url):
    with copilot_scope.minted(_scope()) as token:
        bearer = {"Authorization": f"Bearer {token}"}
        for path in ("/api/projects", "/api/chat", "/", mcp_http.PATH + "x"):
            assert _post(listener + path, {}, bearer)[0] == 404
        assert urllib_status(listener + mcp_http.PATH, "GET", bearer) == 404
        assert urllib_status(listener + "/api/projects", "GET", bearer) == 404
        # ... and the main server does not serve the endpoint at all.
        assert _post(server_url + mcp_http.PATH, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, bearer)[0] != 200


def urllib_status(url: str, method: str, headers: dict) -> int:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method=method, headers=headers)) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_mcp_token_authenticates_nothing_else(project, listener, server_url, monkeypatch):
    monkeypatch.setenv("FABRIKANT_TOKEN", "the-api-token")
    with copilot_scope.minted(_scope()) as token:
        # The API token is not a chat token, and the chat token is not an API token.
        status, _, _ = _post(
            listener + mcp_http.PATH,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"Authorization": "Bearer the-api-token"},
        )
        assert status == 401
        status, _, _ = _post(
            f"{server_url}/api/runs", {"project": "p", "loop": "build"}, {"Authorization": f"Bearer {token}"}
        )
        assert status in (401, 403)


def test_auth_none_refuses_the_endpoint(project, listener, monkeypatch):
    monkeypatch.setenv("FABRIKANT_AUTH", "none")
    with copilot_scope.minted(_scope()) as token:
        status, _, _ = _post(
            listener + mcp_http.PATH,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"Authorization": f"Bearer {token}"},
        )
    assert status == 404
    with pytest.raises(auth.AuthError):
        mcp_http.start_listener(("127.0.0.1", 0))
    monkeypatch.setenv("FABRIKANT_CHAT_MCP_URL", "http://host.docker.internal:8766")
    with pytest.raises(auth.AuthError, match="FABRIKANT_CHAT_MCP_URL"):
        mcp_http.check_config()


def test_listen_address_parsing(monkeypatch):
    monkeypatch.setenv(mcp_http.LISTEN_VAR, "172.17.0.1:8766")
    assert mcp_http.listen_address() == ("172.17.0.1", 8766)
    monkeypatch.setenv(mcp_http.LISTEN_VAR, "[::1]:9")
    assert mcp_http.listen_address() == ("::1", 9)
    for bad in ("8766", "host:", "host:99999", ":1"):
        monkeypatch.setenv(mcp_http.LISTEN_VAR, bad)
        with pytest.raises(ValueError):
            mcp_http.listen_address()


@pytest.mark.parametrize("tool", ["start_run", "respond_decision_request", "approve_run", "create_decision_request"])
def test_mcp_refuses_tools_outside_the_set(project, listener, tool):
    with copilot_scope.minted(_scope()) as token:
        status, body, _ = _post(
            listener + mcp_http.PATH,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}},
            {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
        )
    assert status == 403
    assert tool in json.loads(body)["error"]["message"]


def test_mcp_role_narrows_the_tools(project, listener):
    """RBAC in the registry: a scope whose role does not allow a tool cannot call it, even if it is in its set."""
    unknown = copilot_scope.ChatScope(user="x", chat_id="c", tools=tools.TOOL_NAMES, role="nobody")
    with copilot_scope.minted(unknown) as token:
        listed = _mcp(listener, token, lambda c: c.list_tools())
        status, _, _ = _post(
            listener + mcp_http.PATH,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_projects", "arguments": {}}},
            {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
        )
    assert listed.tools == [] and status == 403


def test_mcp_never_responds_to_a_decision_request(project, listener):
    """No tool of the set decides anything, and the chat agent's principal could not respond anyway (decision 5)."""
    from fabrikant.decisions.model import RequestForbidden

    with copilot_scope.minted(_scope(auth.ADMIN)) as token:
        listed = _mcp(listener, token, lambda c: c.list_tools())
    names = {t.name for t in listed.tools}
    assert not {n for n in names if any(word in n for word in ("respond", "approve", "reject", "withdraw", "start"))}
    with pytest.raises(RequestForbidden):
        decisions.respond("dr_" + "0" * 24, "approve", actor=_scope(auth.ADMIN).actor)


def test_mcp_call_budget(project, listener):
    with copilot_scope.minted(_scope(max_calls=1)) as token:
        first = _mcp(listener, token, lambda c: c.call_tool("list_projects", {}))
        status, body, _ = _post(
            listener + mcp_http.PATH,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_projects", "arguments": {}}},
            {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
        )
    assert not first.is_error
    assert status == 429 and json.loads(body)["error"]["code"] == -32002


# ---------------------------------------------------------------- CLI providers: the chat's side


@pytest.fixture
def cli_provider(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "_ACTIVE_FILE", tmp_path / "active_llm")
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "claude")
    monkeypatch.setenv("FABRIKANT_LLM_CLAUDE_CLI", "claude")
    monkeypatch.setenv("FABRIKANT_LLM_CLAUDE_MODEL", "m")
    llm.reset_cache()


def test_cli_provider_is_refused_without_the_sandbox(cli_provider, project, monkeypatch):
    monkeypatch.delenv(sandbox.ENABLE_VAR, raising=False)
    called = []
    monkeypatch.setattr(llm_cli, "complete", lambda *a, **k: called.append(a))

    for user in (OPERATOR, None):  # with or without tools: never on the host
        reply = chat._chat("hi", tool_user=user)
        assert reply.startswith("✖") and sandbox.ENABLE_VAR in reply
    assert called == []


@pytest.mark.parametrize(
    ("env", "reason", "args"),
    [
        (
            {"FABRIKANT_CHAT_MCP_URL": "http://host.docker.internal:8766"},
            "copilot.cli_needs_listener",
            {"var": mcp_http.LISTEN_VAR},
        ),
        (
            {"FABRIKANT_SANDBOX_RUNTIME": "kubernetes", mcp_http.LISTEN_VAR: "127.0.0.1:8766"},
            "copilot.cli_needs_mcp_url",
            {"var": "FABRIKANT_CHAT_MCP_URL"},
        ),
        (
            {"FABRIKANT_SANDBOX_RUNTIME": "kubernetes-nope"},
            "copilot.cli_runtime_unsupported",
            {"runtime": "kubernetes-nope"},
        ),
    ],
)
def test_cli_provider_with_tools_needs_the_listener_and_its_url(cli_provider, project, monkeypatch, env, reason, args):
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(llm_cli, "complete", lambda *a, **k: pytest.fail("must not run"))

    assert t(reason, **args) in chat._chat("hi", tool_user=OPERATOR)


def test_cli_provider_without_a_login_names_the_chat_egress_fix(cli_provider, project, monkeypatch):
    """Without the MCP URL Docker never creates the chat network; the reply names the fix, not the runtime error."""
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setattr(llm_cli, "complete", lambda *a, **k: pytest.fail("must not run"))

    reply = chat._chat("hi")
    assert "FABRIKANT_AUTH" in reply
    assert mcp_http.LISTEN_VAR in reply and "FABRIKANT_CHAT_MCP_URL" in reply
    assert "fabrikant egress start" in reply

    # A tool request without the URL is refused with the same fix, not only "URL not set".
    assert chat._chat("hi", tool_user=OPERATOR).count("fabrikant egress start") == 1


def test_cli_provider_chat_egress_check_is_docker_only(monkeypatch):
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv(execution_registry.RUNTIME_VAR, execution_registry.KUBERNETES_RUNTIME)
    assert mcp_http.cli_unavailable_reason(with_tools=False) == ""


def test_cli_provider_runs_on_the_operators_own_chat_network(monkeypatch):
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv(sandbox.CHAT_NETWORK_VAR, "own-chat-net")
    monkeypatch.setenv(sandbox.CHAT_PROXY_URL_VAR, "http://own-proxy:8888")
    assert mcp_http.cli_unavailable_reason(with_tools=False) == ""
    needs_listener = t("copilot.cli_needs_listener", var=mcp_http.LISTEN_VAR)  # tools still need the endpoint
    assert mcp_http.cli_unavailable_reason(with_tools=True) == needs_listener


def test_cli_provider_without_a_login_runs_sandboxed_without_tools(cli_provider, project, monkeypatch):
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv("FABRIKANT_CHAT_MCP_URL", "http://host.docker.internal:8766")
    seen = {}

    def stand_in(cli, model, system, user, timeout, cancel_event=None, **kw):
        seen.update(kw)
        return "from the summary", {}

    monkeypatch.setattr(llm_cli, "complete", stand_in)

    reply = chat._chat("hi")
    assert reply.startswith("from the summary") and "FABRIKANT_AUTH" in reply
    assert seen == {"chat": True}  # the chat sandbox and egress, no MCP access


def test_opencode_chat_degrades_to_no_tools_for_a_logged_in_user(project, monkeypatch, tmp_path):
    """M2: opencode cannot offer MCP tools on its first request (llm_cli.CLIS_WITHOUT_TOOLS): a logged-in user's chat
    runs in the chat sandbox without tools, no token is minted, and the reply says why."""
    monkeypatch.setattr(llm, "_ACTIVE_FILE", tmp_path / "active_llm")
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "oc")
    monkeypatch.setenv("FABRIKANT_LLM_OC_CLI", "opencode")
    monkeypatch.setenv("FABRIKANT_LLM_OC_MODEL", "m")
    llm.reset_cache()
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv("FABRIKANT_CHAT_MCP_URL", "http://host.docker.internal:8766")
    seen = {}
    minted = []
    monkeypatch.setattr(copilot_scope, "mint", lambda *a, **k: minted.append(a) or "t")

    def stand_in(cli, model, system, user, timeout, cancel_event=None, **kw):
        seen.update(kw, cli=cli)
        return "from the summary", {}

    monkeypatch.setattr(llm_cli, "complete", stand_in)

    reply = chat._chat("hi", tool_user=OPERATOR)
    assert reply.startswith("from the summary") and "opencode" in reply.split("from the summary", 1)[1]
    assert seen == {"cli": "opencode", "chat": True} and minted == []
    llm.reset_cache()


def test_cli_provider_reaches_the_tools_with_its_users_token(cli_provider, project, listener, monkeypatch):
    """A stand-in CLI (in place of the sandboxed one) uses the MCP access the chat handed it: the token carries the
    logged-in user and their role; after the chat request it is gone."""
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv(mcp_http.LISTEN_VAR, "127.0.0.1:1")  # configured; the test's listener stands in for it
    monkeypatch.setenv("FABRIKANT_CHAT_MCP_URL", listener)
    seen = {}

    def stand_in(cli, model, system, user, timeout, cancel_event=None, *, mcp=None):
        seen["access"] = mcp
        seen["scope"] = copilot_scope.resolve(mcp.token)
        assert mcp.url == listener + mcp_http.PATH
        result = _mcp(listener, mcp.token, lambda c: c.call_tool("get_spec", {"project": "p"}))
        return "the description is " + result.structured_content["description"], {}

    monkeypatch.setattr(llm_cli, "complete", stand_in)

    viewer = auth.Principal("vera", auth.VIEWER)
    assert chat._chat("what is p?", tool_user=viewer) == "the description is the demo project"
    assert (seen["scope"].principal, seen["scope"].role) == ("chat:vera", auth.VIEWER)
    assert seen["scope"].tools == tools.tools_for(auth.VIEWER)
    assert seen["access"].tools == tuple(sorted(tools.tools_for(auth.VIEWER)))  # what the CLI offers its model
    assert copilot_scope.resolve(seen["access"].token) is None  # revoked when the request ended


def test_one_user_cannot_churn_chat_sandboxes(cli_provider, project, monkeypatch):
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv("FABRIKANT_CHAT_MCP_URL", "http://host.docker.internal:8766")
    monkeypatch.setattr(chat, "CLI_CHATS_PER_USER", 1)
    inner = []

    def stand_in(cli, model, system, user, timeout, cancel_event=None, **kw):
        inner.append(chat._chat("again"))  # a second request while the first one runs
        return "first", {}

    monkeypatch.setattr(llm_cli, "complete", stand_in)

    assert chat._chat("hi").startswith("first")
    assert inner[0].startswith("✖") and "1" in inner[0]
    assert chat._cli_chats[""] == 0  # the slot is given back


def test_the_listener_takes_the_absolute_form_a_proxy_forwards(project, listener):
    """Found on a real cluster: tinyproxy forwards `POST http://host:port/api/chat/mcp`; that is still the path."""
    import http.client

    port = int(listener.rsplit(":", 1)[1])
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(
        "POST", f"http://fab-chat-mcp.srv.svc:{port}{mcp_http.PATH}", body=b"{}", headers={"Content-Length": "2"}
    )
    response = conn.getresponse()
    assert response.status == 401 and "fabrikant-chat-mcp" in response.getheader("Server", "")
    conn.close()
