"""Backends: opencode serve (HTTP API, 1.x and 2.x — dual support)."""

import base64
import json
import urllib.error
import urllib.request

import pytest
from helpers import http_error

from fabrikant.backends.opencode import OpenCodeBackend, _default_permissions, _ServeApi

# Test-only dummy credentials (no real secret) — maintained centrally.
TEST_AUTH_USER = "fabrikant"
TEST_AUTH_PASS = "secret"


# ---------------------------------------------------------------- fakes
class _FakeResp:
    def __init__(self, status, body):
        self.status = status
        self._body = json.dumps(body).encode() if isinstance(body, (dict, list)) else body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeUrlopen:
    """urlopen-Fake: Routes (method, url-prefix) → (status, body) | Exception."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, req, timeout=None):
        url = req.full_url
        data = json.loads(req.data.decode()) if req.data else None
        self.calls.append({"method": req.get_method(), "url": url, "headers": dict(req.headers), "data": data})
        for method, prefix, resp in self.routes:
            if req.get_method() == method and prefix in url:
                if isinstance(resp, Exception):
                    raise resp
                return _FakeResp(*resp)
        raise AssertionError(f"unrouted: {req.get_method()} {url}")


def _install(monkeypatch, routes):
    fake = _FakeUrlopen(routes)
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return fake


def _v1(routes):
    """1.x server: /api/health → healthy, /api/info → 404."""
    return [("GET", "/api/info", (404, {})), ("GET", "/api/health", (200, {"healthy": True})), *routes]


def _v2(routes):
    """2.x server: /api/info → version, /api/health → 404."""
    return [("GET", "/api/health", (404, {})), ("GET", "/api/info", (200, {"version": "2.0.32"})), *routes]


def _be(monkeypatch, routes, **kw):
    _install(monkeypatch, routes)
    return OpenCodeBackend("http://srv:1", "ollama/llama3.2:3b", **kw)


# ---------------------------------------------------------------- _ServeApi v1
def test_v1_health_true(monkeypatch):
    api = _ServeApi("http://srv:1", "1", None, "opencode")
    _install(monkeypatch, [("GET", "/api/health", (200, {"healthy": True}))])
    assert api.health() is True


def test_v1_health_false_on_unhealthy_or_error(monkeypatch):
    api = _ServeApi("http://srv:1", "1", None, "opencode")
    _install(monkeypatch, [("GET", "/api/health", (200, {"healthy": False}))])
    assert api.health() is False
    _install(monkeypatch, [("GET", "/api/health", (500, {}))])
    assert api.health() is False
    _install(monkeypatch, [("GET", "/api/health", ConnectionRefusedError("down"))])
    assert api.health() is False


def test_v1_create_session_uses_directory_param_and_permission_field(monkeypatch):
    api = _ServeApi("http://srv:1", "1", None, "opencode")
    fake = _install(monkeypatch, [("POST", "/session", (200, {"id": "ses_1"}))])
    sid = api.create_session("/tmp/wd", "t", {"providerID": "ollama", "id": "m"}, _default_permissions())
    assert sid == "ses_1"
    c = fake.calls[0]
    assert c["url"] == "http://srv:1/session?directory=/tmp/wd"
    assert c["data"]["permission"] == _default_permissions()
    assert "permissions" not in c["data"]
    assert "Authorization" not in c["headers"]


def test_v1_create_session_raises_without_id(monkeypatch):
    api = _ServeApi("http://srv:1", "1", None, "opencode")
    _install(monkeypatch, [("POST", "/session", (200, {}))])
    with pytest.raises(RuntimeError, match="ohne id"):
        api.create_session("/tmp/wd", "t", {}, [])


def test_v1_send_prompt_uses_prompt_async_parts(monkeypatch):
    api = _ServeApi("http://srv:1", "1", None, "opencode")
    fake = _install(monkeypatch, [("POST", "/session/s1/prompt_async", (204, {}))])
    api.send_prompt("s1", "hello", "/tmp/wd")
    c = fake.calls[0]
    assert c["url"] == "http://srv:1/session/s1/prompt_async?directory=/tmp/wd"
    assert c["data"] == {"parts": [{"type": "text", "text": "hello"}]}


def test_v1_send_prompt_raises_on_error_status(monkeypatch):
    api = _ServeApi("http://srv:1", "1", None, "opencode")
    _install(monkeypatch, [("POST", "/session/s1/prompt_async", (500, {}))])
    with pytest.raises(RuntimeError, match="HTTP 500"):
        api.send_prompt("s1", "x", "/tmp/wd")


def test_v1_fetch_messages_returns_bare_list(monkeypatch):
    api = _ServeApi("http://srv:1", "1", None, "opencode")
    msgs = [{"info": {"role": "assistant"}, "parts": []}]
    _install(monkeypatch, [("GET", "/session/s1/message", (200, msgs))])
    assert api.fetch_messages("s1", "/tmp/wd") == msgs


def test_v1_abort_posts_abort_with_directory(monkeypatch):
    api = _ServeApi("http://srv:1", "1", None, "opencode")
    fake = _install(monkeypatch, [("POST", "/session/s1/abort", (200, {}))])
    api.abort("s1", "/tmp/wd")
    assert fake.calls[0]["url"] == "http://srv:1/session/s1/abort?directory=/tmp/wd"


# ---------------------------------------------------------------- _ServeApi v2
def test_v2_health_true_on_info(monkeypatch):
    api = _ServeApi("http://srv:1", "2", "pw", "opencode")
    _install(monkeypatch, [("GET", "/api/info", (200, {"version": "2.0.32"}))])
    assert api.health() is True


def test_v2_create_session_maps_rules_location_and_unwraps_data(monkeypatch):
    api = _ServeApi("http://srv:1", "2", None, "opencode")
    fake = _install(monkeypatch, [("POST", "/api/session", (200, {"data": {"id": "ses_2"}}))])
    sid = api.create_session("/tmp/wd", "t", {"providerID": "ollama", "id": "m"}, _default_permissions())
    assert sid == "ses_2"
    c = fake.calls[0]
    assert c["url"] == "http://srv:1/api/session"  # no ?directory=
    assert c["data"]["location"] == {"directory": "/tmp/wd"}
    assert c["data"]["permissions"] == [
        {"action": "edit", "resource": "*", "effect": "allow"},
        {"action": "bash", "resource": "*", "effect": "allow"},
    ]
    assert "permission" not in c["data"]


def test_v2_create_session_raises_without_id(monkeypatch):
    api = _ServeApi("http://srv:1", "2", None, "opencode")
    _install(monkeypatch, [("POST", "/api/session", (200, {"data": {}}))])
    with pytest.raises(RuntimeError, match="ohne id"):
        api.create_session("/tmp/wd", "t", {}, [])


def test_v2_send_prompt_uses_text_body(monkeypatch):
    api = _ServeApi("http://srv:1", "2", None, "opencode")
    fake = _install(monkeypatch, [("POST", "/api/session/s2/prompt", (200, {"data": {}}))])
    api.send_prompt("s2", "hello", "/tmp/wd")
    c = fake.calls[0]
    assert c["url"] == "http://srv:1/api/session/s2/prompt"
    assert c["data"] == {"text": "hello"}


def test_v2_send_prompt_raises_on_error_status(monkeypatch):
    api = _ServeApi("http://srv:1", "2", None, "opencode")
    _install(monkeypatch, [("POST", "/api/session/s2/prompt", (400, {}))])
    with pytest.raises(RuntimeError, match="HTTP 400"):
        api.send_prompt("s2", "x", "/tmp/wd")


def test_v2_fetch_messages_follows_cursor_and_normalizes(monkeypatch):
    api = _ServeApi("http://srv:1", "2", None, "opencode")
    # 2.x pages are NEWEST FIRST: page1 (without cursor) = newest batch,
    # page2 (via cursor) = older batch. created values accordingly.
    page1 = {
        "data": [
            {"type": "user", "payload": {"text": "hi"}},  # is filtered out
            {
                "type": "assistant",
                "time": {"created": 200},
                "finish": "tool-calls",
                "tokens": {"input": 5, "output": 1, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "cost": 0,
                "content": [
                    {"type": "tool", "name": "bash", "state": {"status": "completed", "input": {}}},
                ],
            },
        ],
        "cursor": {"previous": None, "next": "c2"},
    }
    page2 = {
        "data": [
            {
                "type": "assistant",
                "time": {"created": 100},
                "finish": "stop",
                "tokens": {"input": 7, "output": 3, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "cost": 0.01,
                "content": [{"type": "text", "text": "done"}],
            }
        ],
        "cursor": {"previous": "c2", "next": None},
    }
    fake = _install(
        monkeypatch,
        [
            ("GET", "/api/session/s2/message?cursor=c2", (200, page2)),
            ("GET", "/api/session/s2/message", (200, page1)),
        ],
    )
    msgs = api.fetch_messages("s2", "/tmp/wd")
    assert len(msgs) == 2  # user message filtered out
    # Reversed → oldest first: page2 (created=100) first, page1 (200) last.
    assert msgs[0]["info"]["finish"] == "stop"
    assert msgs[0]["parts"][0] == {"type": "text", "text": "done"}
    assert msgs[1]["info"]["finish"] == "tool-calls"
    tool = msgs[1]["parts"][0]
    assert tool["type"] == "tool"
    assert json.loads(tool["text"])["name"] == "bash"
    assert tool["state"]["status"] == "completed"
    assert len(fake.calls) == 2  # cursor followed


def test_v2_abort_posts_interrupt(monkeypatch):
    api = _ServeApi("http://srv:1", "2", None, "opencode")
    fake = _install(monkeypatch, [("POST", "/api/session/s2/interrupt", (200, {"interrupted": True}))])
    api.abort("s2", "/tmp/wd")
    assert fake.calls[0]["url"] == "http://srv:1/api/session/s2/interrupt"


def test_v2_sends_basic_auth_header(monkeypatch):
    api = _ServeApi("http://srv:1", "2", TEST_AUTH_PASS, TEST_AUTH_USER)
    fake = _install(monkeypatch, [("GET", "/api/info", (200, {"version": "2"}))])
    api.health()
    expected = "Basic " + base64.b64encode(f"{TEST_AUTH_USER}:{TEST_AUTH_PASS}".encode()).decode()
    assert fake.calls[0]["headers"].get("Authorization") == expected


# ---------------------------------------------------------------- _normalize_v2
def test_normalize_v2_skips_non_assistant():
    assert _ServeApi._normalize_v2({"type": "user"}) is None
    assert _ServeApi._normalize_v2({"type": "system"}) is None


def test_normalize_v2_maps_flat_message_to_envelope():
    m = {
        "type": "assistant",
        "time": {"created": 42},
        "finish": "stop",
        "tokens": {"input": 1, "output": 2, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        "cost": 0.5,
        "error": {"type": "x", "message": "boom"},
        "content": [
            {"type": "text", "text": "hello"},
            {"type": "reasoning", "text": "thinking"},  # is ignored
            {"type": "tool", "name": "write", "state": {"status": "error", "input": {}}},
        ],
    }
    n = _ServeApi._normalize_v2(m)
    assert n["info"] == {
        "role": "assistant",
        "tokens": m["tokens"],
        "cost": 0.5,
        "finish": "stop",
        "error": {"type": "x", "message": "boom"},
        "time": {"created": 42},
    }
    assert [p["type"] for p in n["parts"]] == ["text", "tool"]
    assert n["parts"][1]["state"]["status"] == "error"
    assert json.loads(n["parts"][1]["text"])["name"] == "write"


# ---------------------------------------------------------------- version detection
def test_detect_v2_server(monkeypatch):
    be = _be(monkeypatch, _v2([]))
    assert be._detect().version == "2"
    assert be.health() is True


def test_detect_v1_server(monkeypatch):
    be = _be(monkeypatch, _v1([]))
    assert be._detect().version == "1"
    assert be.health() is True


def test_detect_unreachable_is_none_and_health_false(monkeypatch):
    be = _be(
        monkeypatch,
        [("GET", "/api/info", ConnectionRefusedError("down")), ("GET", "/api/health", ConnectionRefusedError("down"))],
    )
    assert be._detect() is None
    assert be.health() is False


def test_detect_caches_result(monkeypatch):
    be = _be(monkeypatch, _v2([]))
    first = be._detect()
    assert be._detect() is first


@pytest.mark.parametrize(
    ("lang", "message"),
    [
        ("en", " (2.x: set FABRIKANT_AGENT_PASSWORD?)"),
        ("de", " (2.x: FABRIKANT_AGENT_PASSWORD setzen?)"),
    ],
)
def test_require_api_raises_with_password_hint(monkeypatch, lang, message):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    be = _be(monkeypatch, [("GET", "/api/info", (401, {})), ("GET", "/api/health", (404, {}))])
    with pytest.raises(RuntimeError) as e:
        be.create_task("/tmp/wd", "t")
    assert message in str(e.value)


def test_v2_without_password_is_unhealthy(monkeypatch):
    # 2.x server with an (auto-generated) password, fabrikant does not know it → 401
    be = _be(monkeypatch, [("GET", "/api/info", (401, {})), ("GET", "/api/health", (404, {}))])
    assert be.health() is False


# ---------------------------------------------------------------- diagnose
def test_diagnose_healthy_is_none(monkeypatch):
    be = _be(monkeypatch, _v2([]))
    assert be.diagnose() is None


def test_diagnose_unreachable_mentions_default_port(monkeypatch):
    # Regression (port mismatch 2026-10-18): server ran on 4096, config
    # pointed at 8945 — the diagnosis must name the default port.
    be = _be(
        monkeypatch,
        [("GET", "/api/info", ConnectionRefusedError("down")), ("GET", "/api/health", ConnectionRefusedError("down"))],
    )
    d = be.diagnose()
    assert d is not None
    assert "http://srv:1" in d
    assert "4096" in d


def test_diagnose_401_mentions_password(monkeypatch):
    # Real urlopen raises HTTPError on 401 (the fake does the same here).
    be = _be(
        monkeypatch,
        [
            ("GET", "/api/info", http_error(401, "http://srv:1/api/info", "Unauthorized")),
            ("GET", "/api/health", http_error(404, "http://srv:1/api/health", "Not Found")),
        ],
    )
    d = be.diagnose()
    assert d is not None
    assert "401" in d
    assert "FABRIKANT_AGENT_PASSWORD" in d


# ---------------------------------------------------------------- create() / Model
def test_create_reads_env_password_and_username(monkeypatch):
    monkeypatch.setenv("FABRIKANT_AGENT_PASSWORD", "pw-env")
    monkeypatch.setenv("FABRIKANT_AGENT_USERNAME", "user-env")
    be = OpenCodeBackend.create({}, "http://e", "m", 900)
    assert be.password == "pw-env"
    assert be.username == "user-env"


def test_create_step_overrides_env(monkeypatch):
    monkeypatch.setenv("FABRIKANT_AGENT_PASSWORD", "pw-env")
    be = OpenCodeBackend.create({"password": "pw-step"}, "http://e", "m", 900)
    assert be.password == "pw-step"


def test_create_without_password_is_none(monkeypatch):
    monkeypatch.delenv("FABRIKANT_AGENT_PASSWORD", raising=False)
    be = OpenCodeBackend.create({}, "http://e", "m", 900)
    assert be.password is None
    assert be.username == "opencode"


def test_variant_is_part_of_model_ref():
    be = OpenCodeBackend.create({"variant": " medium "}, "http://e", "llama/m", 900)
    assert be.model == {"providerID": "llama", "id": "m", "variant": "medium"}


@pytest.mark.parametrize("step", [{}, {"variant": ""}, {"variant": None}])
def test_no_variant_keeps_model_ref_unchanged(step):
    assert "variant" not in OpenCodeBackend.create(step, "http://e", "llama/m", 900).model


@pytest.mark.parametrize(
    "model,expected",
    [
        ("ollama/llama3.2:3b", {"providerID": "ollama", "id": "llama3.2:3b"}),
        ("anthropic/claude-x", {"providerID": "anthropic", "id": "claude-x"}),
        ("llama3.2:3b", {"providerID": "ollama", "id": "llama3.2:3b"}),  # default provider
    ],
)
def test_model_parsing(model, expected):
    assert OpenCodeBackend("http://e", model).model == expected


# ---------------------------------------------------------------- create_task
def test_create_task_v1_default_permissions(monkeypatch):
    be = _be(monkeypatch, _v1([("POST", "/session", (200, {"id": "ses_1"}))]))
    assert be.create_task("/tmp/wd", "t") == "ses_1"


def test_create_task_v2_custom_permissions(monkeypatch):
    be = _be(monkeypatch, _v2([("POST", "/api/session", (200, {"data": {"id": "ses_2"}}))]))
    perms = [{"permission": "edit", "pattern": "src/*", "action": "allow"}]
    assert be.create_task("/tmp/wd", "t", perms) == "ses_2"


# ---------------------------------------------------------------- poll (shared logic)
def _v1_msg(role="assistant", finish=None, parts=None, tokens=None, cost: float = 0, error=None, created=None):
    info = {"role": role, "tokens": tokens or {}, "cost": cost, "finish": finish, "error": error}
    if created is not None:
        info["time"] = {"created": created}
    return {"info": info, "parts": parts or []}


def _poll_v1(monkeypatch, msgs, **kw):
    be = _be(monkeypatch, _v1([("GET", "/session/s1/message", (200, msgs))]), **kw)
    return be.poll("s1", "/tmp/wd")


def test_poll_no_messages_is_running(monkeypatch):
    r = _poll_v1(monkeypatch, [])
    assert r["status"] == "running"
    assert r["text"] == ""
    assert r["tokens"] == {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    assert r["tools"] == []


def test_poll_running_while_finish_none(monkeypatch):
    r = _poll_v1(monkeypatch, [_v1_msg(finish=None, parts=[{"type": "text", "text": "thinking…"}], created=1e12)])
    assert r["status"] == "running"
    assert r["text"] == "thinking…"


def test_poll_stale_when_no_parts_and_old(monkeypatch):
    old = 1_000_000_000  # far in the past
    r = _poll_v1(monkeypatch, [_v1_msg(finish=None, parts=[], created=old)], stale_after=1)
    assert r["status"] == "failed"
    assert "inaktiv" in r["text"]
    # Hanging model = transient → the agent step may restart the session (ADR 0035).
    assert r["retryable"] is True


def test_poll_not_stale_when_stale_after_zero(monkeypatch):
    """ADR 0081: `stale_after: 0` is the explicit opt-out — an old message must not fail as stale."""
    old = 1_000_000_000  # far in the past
    r = _poll_v1(monkeypatch, [_v1_msg(finish=None, parts=[], created=old)], stale_after=0)
    assert r["status"] == "running"
    assert r.get("retryable") is not True


def test_tool_call_from_part_keeps_auth_output_evidence():
    from fabrikant.backends.opencode import tool_call_from_part

    call = tool_call_from_part(
        {
            "tool": "bash",
            "state": {
                "status": "error",
                "input": {"command": "gh pr comment 1"},
                "output": "remote: token expired",
            },
        }
    )
    assert call["status"] == "error"
    assert call["output_chars"] == len("remote: token expired")
    assert call["output_tail"] == "remote: token expired"
    error_call = tool_call_from_part(
        {"tool": "bash", "state": {"status": "error", "error": "fatal: remote: 401 Unauthorized"}}
    )
    assert error_call["output_tail"] == "fatal: remote: 401 Unauthorized"


def test_poll_running_on_tool_calls_finish(monkeypatch):
    r = _poll_v1(monkeypatch, [_v1_msg(finish="tool-calls", parts=[], created=1e12)])
    assert r["status"] == "running"


def test_poll_done_with_final_text(monkeypatch):
    r = _poll_v1(monkeypatch, [_v1_msg(finish="stop", parts=[{"type": "text", "text": "all clear"}])])
    assert r["status"] == "done"
    assert r["text"] == "all clear"


def test_poll_done_with_completed_tool(monkeypatch):
    parts = [{"type": "tool", "text": json.dumps({"name": "write"}), "state": {"status": "completed"}}]
    r = _poll_v1(monkeypatch, [_v1_msg(finish="stop", parts=parts)])
    assert r["status"] == "done"
    assert r["tools"] == ["write"]


def test_poll_carries_tool_calls_step_finishes_and_model_calls(monkeypatch):
    """Trace explainable per run: tool calls with arguments/start time/result size, per model call
    the context tokens (`step_finish`) and the number of calls (cache share readable)."""
    tool_part = {
        "type": "tool",
        "text": json.dumps({"name": "bash"}),
        "state": {"status": "completed", "input": {"command": "ls -la"}, "output": "x" * 50, "time": {"start": 0}},
    }
    msgs = [
        _v1_msg(finish="tool-calls", parts=[tool_part], tokens={"input": 100}, cost=0.1),
        _v1_msg(finish="stop", parts=[tool_part, {"type": "text", "text": "done"}], tokens={"input": 200, "output": 9}),
    ]
    r = _poll_v1(monkeypatch, msgs)
    assert r["status"] == "done" and r["text"] == "done"
    call = r["tool_calls"][0]
    assert call["tool"] == "bash" and call["input"] == {"command": "ls -la"}
    assert call["output_chars"] == 50 and call["ts"] == "1970-01-01T00:00:00+00:00"
    assert r["model_calls"] == 2
    assert [s["tokens"]["input"] for s in r["step_finishes"]] == [100, 200]
    # Without messages: empty trace fields (running path).
    r0 = _poll_v1(monkeypatch, [])
    assert r0["tool_calls"] == [] and r0["step_finishes"] == [] and r0["model_calls"] == 0


def test_poll_failed_on_tool_error_with_text(monkeypatch):
    parts = [{"type": "tool", "text": json.dumps({"name": "bash"}), "state": {"status": "error"}}]
    r = _poll_v1(monkeypatch, [_v1_msg(finish="stop", parts=parts + [{"type": "text", "text": "worked"}])])
    assert r["status"] == "failed"
    assert "unreliable" in r["text"]


def test_poll_failed_on_empty_finished_message(monkeypatch):
    r = _poll_v1(monkeypatch, [_v1_msg(finish="stop", parts=[])])
    assert r["status"] == "failed"
    assert "Substanz" in r["text"]


def test_poll_failed_on_message_error(monkeypatch):
    r = _poll_v1(monkeypatch, [_v1_msg(finish="stop", parts=[], error={"message": "LLM 500"})])
    assert r["status"] == "failed"
    assert "LLM 500" in r["text"]


def test_poll_tool_call_json_as_text_is_no_substance(monkeypatch):
    tc = json.dumps({"name": "write", "parameters": {"path": "x"}})
    r = _poll_v1(monkeypatch, [_v1_msg(finish="stop", parts=[{"type": "text", "text": tc}])])
    assert r["status"] == "failed"


def test_poll_aggregates_tokens_cost_tools_across_messages(monkeypatch):
    msgs = [
        _v1_msg(
            finish="tool-calls",
            parts=[{"type": "tool", "text": json.dumps({"name": "read"}), "state": {"status": "completed"}}],
            tokens={"input": 10, "output": 2},
            cost=0.01,
        ),
        _v1_msg(finish="stop", parts=[{"type": "text", "text": "done"}], tokens={"input": 20, "output": 4}, cost=0.02),
    ]
    r = _poll_v1(monkeypatch, msgs)
    assert r["status"] == "done"
    assert r["tokens"] == {"input": 30, "output": 6, "cache_read": 0, "cache_write": 0}
    assert r["cost"] == pytest.approx(0.03)
    assert r["tools"] == ["read"]


def test_poll_v2_normalized_messages_done(monkeypatch):
    # 2.x flat message (via cursor page) → done via normalized envelope
    be = _be(
        monkeypatch,
        _v2(
            [
                (
                    "GET",
                    "/api/session/s2/message",
                    (
                        200,
                        {
                            "data": [
                                {
                                    "type": "assistant",
                                    "time": {"created": 1},
                                    "finish": "stop",
                                    "tokens": {
                                        "input": 3,
                                        "output": 1,
                                        "reasoning": 0,
                                        "cache": {"read": 0, "write": 0},
                                    },
                                    "cost": 0,
                                    "content": [{"type": "text", "text": "v2 done"}],
                                }
                            ],
                            "cursor": {"previous": None, "next": None},
                        },
                    ),
                )
            ]
        ),
    )
    r = be.poll("s2", "/tmp/wd")
    assert r["status"] == "done"
    assert r["text"] == "v2 done"
    assert r["tokens"] == {"input": 3, "output": 1, "cache_read": 0, "cache_write": 0}


def test_poll_v2_newest_first_api_order_is_done_not_running(monkeypatch):
    # Regression (Issue #50): 2.x delivers messages newest first. Without
    # reversing in fetch_messages(), poll() would read the OLDEST assistant message
    # (finish=tool-calls) as the "last" one → forever "running" → step timeout,
    # although the session was long finished with finish=stop + final text.
    be = _be(
        monkeypatch,
        _v2(
            [
                (
                    "GET",
                    "/api/session/s2/message",
                    (
                        200,
                        {
                            # page is sorted newest first:
                            "data": [
                                {
                                    "type": "assistant",
                                    "time": {"created": 200},
                                    "finish": "stop",
                                    "tokens": {
                                        "input": 3,
                                        "output": 1,
                                        "reasoning": 0,
                                        "cache": {"read": 0, "write": 0},
                                    },
                                    "cost": 0,
                                    "content": [{"type": "text", "text": "nothing to do — no new comments"}],
                                },
                                {
                                    "type": "assistant",
                                    "time": {"created": 100},
                                    "finish": "tool-calls",
                                    "tokens": {
                                        "input": 2,
                                        "output": 1,
                                        "reasoning": 0,
                                        "cache": {"read": 0, "write": 0},
                                    },
                                    "cost": 0,
                                    "content": [
                                        {"type": "tool", "name": "shell", "state": {"status": "completed", "input": {}}}
                                    ],
                                },
                            ],
                            "cursor": {"previous": None, "next": None},
                        },
                    ),
                )
            ]
        ),
    )
    r = be.poll("s2", "/tmp/wd")
    assert r["status"] == "done"
    assert r["text"] == "nothing to do — no new comments"
    assert r["tools"] == ["shell"]


# ---------------------------------------------------------------- cancel
def test_cancel_v2_posts_interrupt(monkeypatch):
    be = _be(monkeypatch, _v2([("POST", "/api/session/s2/interrupt", (200, {}))]))
    be.cancel("s2", "/tmp/wd")  # no exception


def test_cancel_suppresses_errors(monkeypatch):
    be = _be(monkeypatch, _v2([("POST", "/api/session/s2/interrupt", ConnectionRefusedError("down"))]))
    be.cancel("s2", "/tmp/wd")  # no exception


# ---------------------------------------------------------------- failure kind (ADR 0035)
def test_unhealthy_kind_unreachable_is_transient(monkeypatch):
    err = urllib.error.URLError("refused")
    be = _be(monkeypatch, [("GET", "/api/info", err), ("GET", "/api/health", err)])
    assert be.health() is False
    assert be.unhealthy_kind().value == "transient"


def test_unhealthy_kind_auth_is_environment(monkeypatch):
    err = http_error(401, "http://srv:1/api/info", "Unauthorized")
    be = _be(monkeypatch, [("GET", "/api/info", err), ("GET", "/api/health", err)])
    assert be.health() is False
    assert be.unhealthy_kind().value == "environment"
