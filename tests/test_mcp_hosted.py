"""The hosted MCP profile (ADR 0064, "Hosted profile"): ``/api/mcp`` on the main server with per-user API tokens.

End to end through a live fabrikant server: the SDK's own streamable-HTTP client with a token per user, plus raw
JSON-RPC posts for the refusals (401 without/with a bad, expired or revoked token; 403 outside the role; 405/404/413),
revocation cutting off a connected client, the audit actor ``mcp:<user>``, masking of results and the refusal to run
without authentication.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import urllib.error
import urllib.request
from datetime import timedelta
from urllib.parse import urlsplit

import httpx2
import pytest
from helpers import put_run
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent

from fabrikant import api_tokens, auth, config, mcp_hosted, mcp_server, server
from fabrikant.decisions import service as decisions
from fabrikant.i18n import t
from fabrikant.mcp_asgi import FORBIDDEN, MAX_BODY_BYTES, UNAUTHORIZED, HttpResponse, only_tools
from fabrikant.secrets import MASKED_VALUE

SECRET = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"
PASSWORD = "correct-horse-battery-staple"
READ_TOOLS = {t.name for t in mcp_server.TOOLS if t.gate is mcp_server.Gate.READ}
ALL_TOOLS = {t.name for t in mcp_server.TOOLS}
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


def _call(name: str, arguments: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}


# ---------------------------------------------------------------- fixtures


@pytest.fixture(autouse=True)
def hosted(monkeypatch):
    """Authentication on, the endpoint on, one user per role."""
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    monkeypatch.setenv(mcp_hosted.ENABLE_VAR, "1")
    monkeypatch.delenv(mcp_server.READ_ONLY_ENV, raising=False)
    monkeypatch.delenv(mcp_server.ALLOW_SPEC_WRITE_ENV, raising=False)
    monkeypatch.delenv("FABRIKANT_TOKEN", raising=False)
    auth._sessions.clear()
    for role in auth.ROLES:
        auth.add_user(role, PASSWORD, role)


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


@pytest.fixture
def url(live_server):
    return live_server()


def _token(user: str, **kw) -> str:
    return api_tokens.create(user, created_by="test", **kw).secret


def _post(base: str, body, token: str | None = None):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(base + mcp_hosted.PATH, data=json.dumps(body).encode(), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b"null"), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null"), dict(e.headers)


def _status(base: str, method: str, path: str = mcp_hosted.PATH) -> int:
    try:
        with urllib.request.urlopen(urllib.request.Request(base + path, method=method)) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def _mcp(base: str, token: str, action):
    """Run ``action(client)`` with the SDK's streamable-HTTP client, sending ``token`` as the bearer."""

    async def go():
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30) as http:
            transport = streamable_http_client(base + mcp_hosted.PATH, http_client=http, terminate_on_close=False)
            async with Client(transport) as client:
                return await action(client)

    return asyncio.run(go())


# ---------------------------------------------------------------- the SDK client, per role


def test_a_viewer_lists_and_calls_only_read_tools_and_results_are_masked(project, url):
    token = _token(auth.VIEWER)
    listed = _mcp(url, token, lambda c: c.list_tools())
    spec = _mcp(url, token, lambda c: c.call_tool("get_spec", {"project": "p"}))

    assert {t.name for t in listed.tools} == READ_TOOLS
    assert not spec.is_error
    assert spec.structured_content["loops"]["build"]["steps"][0]["env"]["API_TOKEN"] == MASKED_VALUE
    assert SECRET not in json.dumps(spec.structured_content)


@pytest.mark.parametrize("role", [auth.OPERATOR, auth.ADMIN])
def test_operators_and_admins_get_every_tool(project, url, role):
    listed = _mcp(url, _token(role), lambda c: c.list_tools())
    assert {t.name for t in listed.tools} == ALL_TOOLS


def test_the_server_wide_read_only_limit_applies_on_top_of_the_role(project, url, monkeypatch):
    monkeypatch.setenv(mcp_server.READ_ONLY_ENV, "1")
    token = _token(auth.ADMIN)
    assert {t.name for t in _mcp(url, token, lambda c: c.list_tools()).tools} == READ_TOOLS
    status, body, _ = _post(url, _call("start_run", {"project": "p", "loop": "build"}), token)
    assert status == 403 and body["error"]["code"] == FORBIDDEN


# ---------------------------------------------------------------- RBAC matrix (raw JSON-RPC)


@pytest.mark.parametrize("tool", sorted(ALL_TOOLS - READ_TOOLS))
def test_a_viewer_is_refused_every_writing_tool_with_403(project, url, tool):
    status, body, _ = _post(url, _call(tool), _token(auth.VIEWER))
    assert status == 403
    assert body["error"]["code"] == FORBIDDEN and tool in body["error"]["message"]


def test_a_batch_with_one_forbidden_call_is_refused_whole(project, url):
    batch = [_call("list_projects"), _call("start_run", {"project": "p", "loop": "build"})]
    assert _post(url, batch, _token(auth.VIEWER))[0] == 403


def test_a_batch_tools_list_is_filtered_per_item():
    tools = [{"name": "get_spec"}, {"name": "start_run"}]
    batch = [
        {"jsonrpc": "2.0", "id": 1, "result": {"tools": tools}},
        {"jsonrpc": "2.0", "id": 2, "result": {"content": []}},
        {"jsonrpc": "2.0", "id": 3, "result": {"tools": tools}},
    ]
    resp = only_tools(HttpResponse(200, json.dumps(batch).encode()), {"get_spec"}.__contains__)

    filtered = json.loads(resp.body)
    assert [[tool["name"] for tool in item.get("result", {}).get("tools", [])] for item in filtered] == [
        ["get_spec"],
        [],
        ["get_spec"],
    ]


def test_an_unknown_tool_gets_the_protocol_s_error_not_403(project, url):
    status, body, _ = _post(url, _call("approve_run"), _token(auth.VIEWER))
    assert status != 403
    assert "approve_run" in json.dumps(body) and "not allowed" not in json.dumps(body)


def test_a_body_nested_too_deeply_is_a_bad_request(project):
    headers = {
        "Authorization": f"Bearer {_token(auth.VIEWER)}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    assert mcp_hosted.handle(headers, b"[" * 100_000).status == 400


def test_the_hosted_server_refuses_a_writing_tool_without_a_bound_caller(project, monkeypatch):
    started = []
    monkeypatch.setattr(mcp_server, "start_priority_run", lambda *a, **k: started.append(a) or False)

    async def call():
        async with Client(mcp_server.build_hosted_server()) as client:  # in memory: nobody bound a caller
            return await client.call_tool("start_run", {"project": "p", "loop": "build"})

    result = asyncio.run(call())

    content = result.content[0]
    assert result.is_error and isinstance(content, TextContent)
    assert t("mcp.no_caller", tool="start_run") in content.text
    assert started == []


def test_a_role_change_takes_effect_on_the_next_call(project, url):
    token = _token(auth.OPERATOR)
    auth.set_role(auth.OPERATOR, auth.VIEWER)
    assert _post(url, _call("start_run", {"project": "p", "loop": "build"}), token)[0] == 403


# ---------------------------------------------------------------- audit: mcp:<user>


def test_start_run_is_audited_as_the_user(project, url, monkeypatch):
    seen = {}

    def fake_start(name, loop, trigger, *, run_id, note="", initial_vars=None, actor=None):
        seen.update(trigger=trigger, actor=actor)
        return False

    monkeypatch.setattr(mcp_server, "start_priority_run", fake_start)
    result = _mcp(url, _token(auth.OPERATOR), lambda c: c.call_tool("start_run", {"project": "p", "loop": "build"}))

    assert not result.is_error
    assert seen == {"trigger": "mcp", "actor": "mcp:operator"}


def test_an_operator_may_ask_for_a_spec_change_without_the_local_opt_in(project, url):
    token = _token(auth.OPERATOR)

    async def ask(client):
        h = (await client.call_tool("get_spec", {"project": "p"})).structured_content["_hash"]
        subject = {"base_hash": h, "patch": {"description": "changed"}, "reason": "clearer"}
        return await client.call_tool(
            "create_decision_request", {"kind": "spec_change", "subject": subject, "project": "p"}
        )

    result = _mcp(url, token, ask)

    assert not result.is_error, result.content
    req = decisions.get(result.structured_content["id"])
    assert req.requested_by == "mcp:operator"
    assert "changed" not in project.read_text()  # asked, not written


def test_a_memory_proposal_names_the_user(project, url):
    args = {"op": "create", "memory": {"kind": "fact", "title": "t", "body": "b"}, "project": "p", "reason": "r"}
    result = _mcp(url, _token(auth.OPERATOR), lambda c: c.call_tool("propose_memory", args))

    assert not result.is_error, result.content
    assert decisions.get(result.structured_content["id"]).requested_by == "mcp:operator"


def test_a_user_withdraws_only_their_own_requests(project, url):
    mine = decisions.create(
        "spec_change",
        {"base_hash": mcp_server.get_spec("p")["_hash"], "patch": {"description": "x"}, "reason": "r"},
        actor=mcp_server.Actor.agent("mcp:admin"),
        project="p",
    )
    refused = _mcp(
        url, _token(auth.OPERATOR), lambda c: c.call_tool("withdraw_decision_request", {"request_id": mine.id})
    )
    withdrawn = _mcp(
        url, _token(auth.ADMIN), lambda c: c.call_tool("withdraw_decision_request", {"request_id": mine.id})
    )

    assert refused.is_error
    assert not withdrawn.is_error


# ---------------------------------------------------------------- 401: credentials


@pytest.mark.parametrize("token", [None, "", "wrong", api_tokens.PREFIX + "x" * 43])
def test_a_missing_or_unknown_token_is_401(project, url, token):
    status, body, headers = _post(url, LIST, token)
    assert status == 401
    assert body["error"]["code"] == UNAUTHORIZED
    assert headers["WWW-Authenticate"] == f'Bearer realm="{mcp_hosted.REALM}"'


def test_the_shared_api_token_is_no_mcp_credential(project, url, monkeypatch):
    monkeypatch.setenv("FABRIKANT_TOKEN", "shared-secret-token")
    assert _post(url, LIST, "shared-secret-token")[0] == 401


def test_an_expired_token_is_401(project, url, monkeypatch):
    token = _token(auth.VIEWER, expires_days=1)
    assert _post(url, LIST, token)[0] == 200
    later = config.utcnow() + timedelta(days=1, seconds=1)
    monkeypatch.setattr(config, "utcnow", lambda: later)
    assert _post(url, LIST, token)[0] == 401


def test_a_deleted_user_s_token_is_401(project, url):
    token = _token(auth.VIEWER)
    users = auth.load_users()
    del users[auth.VIEWER]
    auth._save_users(users)
    assert _post(url, LIST, token)[0] == 401


def test_a_token_outdated_by_a_password_change_is_401(project, url):
    token = _token(auth.VIEWER)
    assert _post(url, LIST, token)[0] == 200
    auth.set_password(auth.VIEWER, "another-long-password")
    assert _post(url, LIST, token)[0] == 401


def test_revoking_cuts_off_a_connected_client_on_its_next_call(project, url):
    created = api_tokens.create(auth.VIEWER, created_by="test")

    async def session(client):
        first = await client.call_tool("list_projects", {})
        api_tokens.revoke(created.token.id, revoked_by="admin")
        with pytest.raises(Exception):  # noqa: B017, PT011 — the SDK surfaces the 401 as a transport error
            await client.call_tool("list_projects", {})
        return first

    assert not _mcp(url, created.secret, session).is_error
    assert _post(url, LIST, created.secret)[0] == 401


# ---------------------------------------------------------------- the endpoint itself


def test_get_and_delete_are_405(project, url):
    assert _status(url, "GET") == 405
    assert _status(url, "DELETE") == 405


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "", "same"])
@pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
def test_a_request_with_an_origin_header_is_403(project, url, origin, method):
    """Also the server's own origin: a DNS-rebinding page sends an ``Origin`` that matches ``Host``."""
    headers = {"Origin": url if origin == "same" else origin, "Authorization": f"Bearer {_token(auth.ADMIN)}"}
    data = json.dumps(LIST).encode() if method == "POST" else None
    req = urllib.request.Request(url + mcp_hosted.PATH, data=data, method=method, headers=headers)
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 403
    assert json.loads(e.value.read())["error"]["code"] == FORBIDDEN


def test_an_oversized_body_is_413_before_it_is_read(project, url):
    conn = http.client.HTTPConnection(urlsplit(url).netloc, timeout=10)
    try:
        conn.putrequest("POST", mcp_hosted.PATH)
        conn.putheader("Authorization", f"Bearer {_token(auth.VIEWER)}")
        conn.putheader("Content-Length", str(MAX_BODY_BYTES + 1))
        conn.endheaders()
        assert conn.getresponse().status == 413
    finally:
        conn.close()


def test_an_oversized_body_is_413_also_inside_handle():
    resp = mcp_hosted.handle({"Authorization": f"Bearer {_token(auth.VIEWER)}"}, b" " * (MAX_BODY_BYTES + 1))
    assert resp.status == 413


def test_switched_off_the_path_is_unknown(project, url, monkeypatch):
    monkeypatch.delenv(mcp_hosted.ENABLE_VAR)
    assert _post(url, LIST, _token(auth.ADMIN))[0] == 404
    assert _status(url, "GET") == 404


def test_without_authentication_the_endpoint_never_answers(project, url, monkeypatch):
    token = _token(auth.ADMIN)
    monkeypatch.setenv("FABRIKANT_AUTH", "none")
    assert _post(url, LIST, token)[0] == 404


def test_the_server_refuses_to_start_it_without_authentication(monkeypatch):
    monkeypatch.setenv("FABRIKANT_AUTH", "none")
    with pytest.raises(auth.AuthError, match=mcp_hosted.ENABLE_VAR):
        mcp_hosted.check_config()
    with pytest.raises(auth.AuthError, match=mcp_hosted.ENABLE_VAR):
        server.serve(port=0, host="127.0.0.1")
    monkeypatch.delenv(mcp_hosted.ENABLE_VAR)
    mcp_hosted.check_config()  # off: nothing to refuse


def test_the_tunnel_host_does_not_reach_it(project, url, monkeypatch):
    monkeypatch.setenv("FABRIKANT_WEBHOOK_ORIGIN", "https://tunnel.example")
    req = urllib.request.Request(
        url + mcp_hosted.PATH,
        data=json.dumps(LIST).encode(),
        method="POST",
        headers={"Host": "tunnel.example", "Authorization": f"Bearer {_token(auth.ADMIN)}"},
    )
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 404


# ---------------------------------------------------------------- defence in depth inside the tools


def test_a_tool_reached_without_the_endpoint_check_still_refuses_a_viewer(project):
    with (
        mcp_server.acting_as(mcp_server.HostedCaller("viewer", auth.VIEWER)),
        pytest.raises(ToolError, match="operator"),
    ):
        mcp_server.start_run("p", "build")
    with mcp_server.acting_as(mcp_server.HostedCaller("op", auth.OPERATOR, read_only=True)), pytest.raises(ToolError):
        mcp_server.propose_memory(memory=None, reason="r")


def test_the_local_profile_is_unchanged(project, monkeypatch):
    seen = {}
    monkeypatch.setattr(mcp_server, "start_priority_run", lambda *a, **k: seen.update(actor=k["actor"]) or False)
    mcp_server.start_run("p", "build")
    assert seen == {"actor": "mcp"}
    assert mcp_server.current_caller() is None
    assert mcp_server._mcp_agent("x").name == f"mcp:{os.getpid()}"


def test_hosted_tools_follow_role_and_limit():
    assert mcp_server.hosted_tools(mcp_server.HostedCaller("v", auth.VIEWER)) == READ_TOOLS
    assert mcp_server.hosted_tools(mcp_server.HostedCaller("o", auth.OPERATOR)) == ALL_TOOLS
    assert mcp_server.hosted_tools(mcp_server.HostedCaller("a", auth.ADMIN, read_only=True)) == READ_TOOLS
