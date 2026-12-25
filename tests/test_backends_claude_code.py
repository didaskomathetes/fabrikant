"""Backend claude_code: one-shot `claude -p` subprocess (fake Popen, no network)."""

import json
import shutil
import subprocess
import time

import pytest

from fabrikant.backends import ClaudeCodeBackend, claude_code
from fabrikant.steps.agent import _step_agent_backend
from fabrikant.tokens import TokenCounts

_FAKE_EXIT_TIMEOUT_S = 2.0


class _FakeStdin:
    def __init__(self):
        self.data = b""
        self.closed = False

    def write(self, b):
        self.data += b

    def close(self):
        self.closed = True

    def flush(self):
        # Models subprocess.Popen.communicate(): flush after close → ValueError
        if self.closed:
            raise ValueError("flush of closed file")


class FakePopen:
    """Popen double: poll/communicate/kill controllable, stdin is recorded."""

    def __init__(self, args, cwd=None, **kw):
        self.args = args
        self.cwd = cwd
        self.kw = kw  # env etc., as passed to Popen
        self.stdin = _FakeStdin()
        self.stdin_buf = self.stdin  # stable access, even after send_prompt (stdin→None)
        self._rc: int | None = None
        self._out = b""
        self._err = b""
        self.killed = False
        self.pid = 4242  # for os.getpgid/killpg in the cancel test

    def poll(self):
        return self._rc

    def communicate(self):
        if self.stdin is not None:
            self.stdin.flush()
            self.stdin.close()
        # Like real Popen: blocks until the process ends (EOF) — the base's drain
        # thread already calls communicate() at spawn.
        deadline = time.monotonic() + _FAKE_EXIT_TIMEOUT_S
        while self._rc is None and time.monotonic() < deadline:
            time.sleep(0.005)
        return self._out, self._err

    def kill(self):
        self.killed = True


def _spawn(monkeypatch, be, sid, prompt="hello prompt", directory="/tmp/wd"):
    captured = {}

    def fake_popen(cmd, cwd=None, **kw):
        p = FakePopen(cmd, cwd=cwd, **kw)
        captured["proc"] = p
        return p

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    be.send_prompt(sid, prompt, directory)
    return captured


SUCCESS_JSON = {
    "type": "result",
    "subtype": "success",
    "result": "pong",
    "session_id": "abc",
    "total_cost_usd": 0.13,
    "usage": {
        "input_tokens": 2,
        "cache_creation_input_tokens": 16223,
        "cache_read_input_tokens": 11168,
        "output_tokens": 4,
    },
    "num_turns": 1,
    "is_error": False,
}


# ---------------------------------------------------------------- health
def test_health_true_when_claude_found(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/claude")
    assert ClaudeCodeBackend("", "sonnet").health() is True


def test_health_false_when_claude_missing(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert ClaudeCodeBackend("", "sonnet").health() is False


# ---------------------------------------------------------------- create_task
def test_create_task_returns_id_and_stores_record():
    be = ClaudeCodeBackend("", "sonnet")
    sid = be.create_task("/tmp/wd", "title")
    assert sid
    rec = be._sessions[sid]
    assert rec["proc"] is None
    assert rec["workdir"] == "/tmp/wd"


# ---------------------------------------------------------------- send_prompt
def test_send_prompt_spawns_process_with_flags_and_stdin(monkeypatch):
    be = ClaudeCodeBackend("", "sonnet")
    sid = be.create_task("/tmp/wd", "t")
    cap = _spawn(monkeypatch, be, sid)
    cmd = cap["proc"].args
    assert "-p" in cmd
    assert cmd[cmd.index("--output-format") + 1] == "stream-json" and "--verbose" in cmd
    assert cmd[cmd.index("--model") + 1] == "sonnet"
    assert cap["proc"].cwd == "/tmp/wd"
    assert cap["proc"].stdin_buf.data == b"hello prompt"
    assert cap["proc"].stdin_buf.closed
    assert cap["proc"].stdin is None  # send_prompt closes stdin and sets it to None
    assert be._sessions[sid]["proc"] is cap["proc"]


def test_send_prompt_strips_anthropic_prefix(monkeypatch):
    be = ClaudeCodeBackend("", "anthropic/sonnet")
    sid = be.create_task("/tmp/wd", "t")
    cap = _spawn(monkeypatch, be, sid)
    cmd = cap["proc"].args
    assert cmd[cmd.index("--model") + 1] == "sonnet"


# ---------------------------------------------------------------- poll
def test_poll_running_when_proc_not_started():
    be = ClaudeCodeBackend("", "sonnet")
    sid = be.create_task("/tmp/wd", "t")
    r = be.poll(sid, "/tmp/wd")
    assert r == {
        "status": "running",
        "text": "",
        "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
        "cost": 0.0,
        "tools": [],
    }


def test_poll_running_while_process_alive():
    be = ClaudeCodeBackend("", "sonnet")
    sid = be.create_task("/tmp/wd", "t")
    be._sessions[sid]["proc"] = FakePopen([])  # rc=None → running
    assert be.poll(sid, "/tmp/wd")["status"] == "running"


def test_poll_done_with_success_json():
    be = ClaudeCodeBackend("", "sonnet")
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p._rc = 0
    p._out = json.dumps(SUCCESS_JSON).encode()
    be._sessions[sid]["proc"] = p
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "done"
    assert r["text"] == "pong"
    assert r["tokens"] == {"input": 2 + 16223 + 11168, "output": 4, "cache_read": 11168, "cache_write": 16223}
    assert r["cost"] == 0.13
    assert r["tools"] == []


def test_poll_failed_on_nonzero_rc():
    be = ClaudeCodeBackend("", "sonnet")
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p._rc = 1
    p._err = b"boom"
    be._sessions[sid]["proc"] = p
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "failed"
    assert "boom" in r["text"]
    assert r["tokens"] == {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    assert r["cost"] == 0.0


def test_poll_failed_on_invalid_json():
    be = ClaudeCodeBackend("", "sonnet")
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p._rc = 0
    p._out = b"not json"
    be._sessions[sid]["proc"] = p
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "failed"
    assert r["text"] == "not json"


def test_poll_failed_on_error_subtype():
    be = ClaudeCodeBackend("", "sonnet")
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p._rc = 0
    p._out = json.dumps({**SUCCESS_JSON, "subtype": "error_max_turns", "is_error": True}).encode()
    be._sessions[sid]["proc"] = p
    assert be.poll(sid, "/tmp/wd")["status"] == "failed"


# ---------------------------------------------------------------- cancel
def test_cancel_kills_process_group(monkeypatch):
    """cancel() kills the whole process group (SIGKILL via killpg), not just
    the direct child — otherwise grandchild processes remain orphaned."""
    import os
    import signal

    be = ClaudeCodeBackend("", "sonnet")
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    be._sessions[sid]["proc"] = p
    calls = []
    monkeypatch.setattr(os, "getpgid", lambda pid: (calls.append(("getpgid", pid)), pid)[1])
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: (calls.append(("killpg", pgid, sig)), p.kill())[1])
    be.cancel(sid, "/tmp/wd")
    assert p.killed
    assert ("killpg", 4242, signal.SIGKILL) in calls


def test_cancel_unknown_session_is_noop():
    be = ClaudeCodeBackend("", "sonnet")
    be.cancel("unknown", "/tmp/wd")  # no exception


# ---------------------------------------------------------------- agent.py-Dispatch
def test_agent_backend_unknown_raises():
    with pytest.raises(ValueError, match="claude_code"):
        _step_agent_backend({}, {}, lambda m: None, "bogus", "p")


def test_agent_backend_claude_code_requires_model(monkeypatch):
    monkeypatch.delenv("FABRIKANT_AGENT_MODEL", raising=False)
    r = _step_agent_backend({}, {}, lambda m: None, "claude_code", "p")
    assert r["ok"] is False
    assert "model" in r["summary"]


def test_agent_backend_opencode_requires_endpoint(monkeypatch):
    monkeypatch.delenv("FABRIKANT_AGENT_ENDPOINT", raising=False)
    monkeypatch.delenv("FABRIKANT_AGENT_MODEL", raising=False)
    r = _step_agent_backend({}, {}, lambda m: None, "opencode", "p")
    assert r["ok"] is False
    assert "endpoint" in r["summary"]


def test_poll_failed_json_with_nonzero_rc_reports_result():
    """Exit ≠ 0 with a JSON result (e.g. usage limit): `result` instead of the raw JSON start (ADR 0035)."""
    be = ClaudeCodeBackend("", "sonnet")
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p._rc = 1
    p._out = json.dumps(
        {**SUCCESS_JSON, "is_error": True, "result": "Claude AI usage limit reached|1761490800"}
    ).encode()
    be._sessions[sid]["proc"] = p
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "failed"
    assert r["text"] == "Claude AI usage limit reached|1761490800"


def test_unhealthy_kind_is_environment():
    assert ClaudeCodeBackend("", "sonnet").unhealthy_kind().value == "environment"  # CLI missing


def test_build_cmd_default_allows_edits_and_bash():
    cmd = ClaudeCodeBackend(model="m")._build_cmd()
    assert cmd[-4:] == ["--permission-mode", "acceptEdits", "--allowedTools", "Bash"]
    assert "--tools" not in cmd
    assert "--setting-sources" not in cmd and "--strict-mcp-config" not in cmd  # unrestricted: unchanged


def assert_untrusted_workdir(cmd: list[str]) -> None:
    """Restricted: only user settings, no MCP servers, every hook off (project settings can't re-enable them)."""
    assert cmd[cmd.index("--setting-sources") + 1] == "user"
    assert "--strict-mcp-config" in cmd
    assert json.loads(cmd[cmd.index("--settings") + 1]) == {"disableAllHooks": True}


@pytest.mark.parametrize("step", [{"tools": "Read"}, {"allowed_tools": "Read"}])
def test_either_restriction_key_hardens(step):
    """One key is enough: `tools` alone still runs on untrusted content, `allowed_tools` alone too."""
    assert_untrusted_workdir(ClaudeCodeBackend.create(step, "", "m", 900)._build_cmd())


def test_create_restricts_tools_from_step():
    """QA reviewer: read + write only the payload, no shell; everything else is denied headless."""
    step = {
        "tools": ["Read", "Grep", "Glob", "Edit", "Write"],
        "allowed_tools": "Read,Grep,Glob,Edit(/.fabrikant-session/review/review.json)",
    }
    cmd = ClaudeCodeBackend.create(step, "", "claude-opus-5-5", 900)._build_cmd()
    assert cmd[cmd.index("--tools") + 1] == "Read,Grep,Glob,Edit,Write"
    assert_untrusted_workdir(cmd)
    assert cmd[-4:] == [
        "--permission-mode",
        "dontAsk",
        "--allowedTools",
        "Read,Grep,Glob,Edit(/.fabrikant-session/review/review.json)",
    ]
    assert "Bash" not in cmd


@pytest.mark.parametrize("value", ["", [], " , "])
def test_create_keeps_explicit_empty_restrictions(value):
    """Empty ≠ omitted (programmatic steps bypass validation): fail closed, never the Bash default."""
    cmd = ClaudeCodeBackend.create({"tools": value, "allowed_tools": value}, "", "m", 900)._build_cmd()
    assert cmd[cmd.index("--tools") + 1] == ""
    assert_untrusted_workdir(cmd)
    assert cmd[-2:] == ["--permission-mode", "dontAsk"]
    assert "--allowedTools" not in cmd and "Bash" not in cmd


_MANAGED_MCP_ERR = b"You cannot dynamically configure MCP servers when an enterprise MCP config is present\n"


def _poll_with_stderr(be: ClaudeCodeBackend, err: bytes) -> dict:
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p._rc = 1
    p._err = err
    be._sessions[sid]["proc"] = p
    return be.poll(sid, "/tmp/wd")


def test_restricted_step_on_managed_mcp_host_is_environment_failure():
    """managed-mcp.json makes the CLI refuse --strict-mcp-config: host configuration, not a flaky agent."""
    r = _poll_with_stderr(ClaudeCodeBackend.create({"tools": "Read"}, "", "m", 900), _MANAGED_MCP_ERR)
    assert r["status"] == "failed"
    assert r["failure_kind"] == "environment"
    assert "managed-mcp.json" in r["text"] and "--strict-mcp-config" in r["text"]
    assert "eingeschränkte Steps" in r["text"]
    assert "enterprise MCP config is present" in r["text"]  # CLI text stays visible


def test_unrestricted_step_keeps_generic_failure():
    """Without the restriction the flag is not passed — no reinterpretation of the CLI output."""
    r = _poll_with_stderr(ClaudeCodeBackend("", "m"), _MANAGED_MCP_ERR)
    assert r["status"] == "failed"
    assert "failure_kind" not in r


def test_parse_stream_collects_tool_calls_and_result():
    """stream-json: tool_use/tool_result pairs → calls with arguments; the `result` line is the outcome."""
    events = [
        {"type": "system", "subtype": "init"},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/w/LICENSE", "limit": 1}}
                ]
            },
        },
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "Apache"}]}},
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "x" * 1000}}]
            },
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "is_error": True, "content": "no"}]},
        },
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}},
        SUCCESS_JSON,
    ]
    result, calls = claude_code.parse_stream("\n".join(json.dumps(e) for e in events))
    assert result == SUCCESS_JSON
    assert calls[0] == {
        "tool": "Read",
        "input": {"file_path": "/w/LICENSE", "limit": 1},
        "status": "completed",
        "output_chars": 6,
    }
    assert calls[1]["status"] == "error" and calls[1]["input"]["command"].endswith("…")
    assert claude_code.parse_stream(json.dumps(SUCCESS_JSON)) == (SUCCESS_JSON, [])  # old single-object format


# ---------------------------------------------------------------- stream parsing / _parse
def _tool_use(tid, name, args):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": args}]}}


def _tool_result(tid, content: object = "ok", **kw):
    block = {"type": "tool_result", "tool_use_id": tid, "content": content, **kw}
    return {"type": "user", "message": {"content": [block]}}


def _stream(*events) -> str:
    return "\n".join(e if isinstance(e, str) else json.dumps(e) for e in events)


def test_parse_stream_keeps_auth_tool_result_evidence():
    out = _stream(
        _tool_use("t1", "Bash", {"command": "gh pr comment 1"}),
        _tool_result("t1", "remote: token expired", is_error=True),
        SUCCESS_JSON,
    )
    result, calls = claude_code.parse_stream(out)
    assert result == SUCCESS_JSON
    assert calls[0]["status"] == "error"
    assert calls[0]["output_chars"] == len("remote: token expired")
    assert calls[0]["output_tail"] == "remote: token expired"


def test_parse_stream_keeps_auth_evidence_of_a_content_list():
    """The error line keeps its line start, which a successful call needs to count as evidence (#534)."""
    blocks = [{"type": "text", "text": "pushing"}, {"type": "text", "text": "remote: token expired"}, "odd"]
    out = _stream(_tool_use("t1", "Bash", {"command": "git push"}), _tool_result("t1", blocks), SUCCESS_JSON)
    _, calls = claude_code.parse_stream(out)
    assert calls[0]["output_tail"] == "pushing\nremote: token expired"


def test_parse_stream_without_result_line_keeps_calls():
    """Crash mid-run: no `result` line, but the tool calls so far survive."""
    out = _stream({"type": "system"}, _tool_use("t1", "Read", {"file_path": "a"}), _tool_result("t1"))
    result, calls = claude_code.parse_stream(out)
    assert result is None
    assert [c["tool"] for c in calls] == ["Read"] and calls[0]["status"] == "completed"
    assert claude_code.parse_stream("") == (None, [])


def test_parse_stream_ignores_unmatched_results_and_odd_blocks():
    out = _stream(
        _tool_result("ghost"),  # no matching tool_use
        "garbage {",
        "[1, 2]",
        '"text"',
        {"type": "assistant", "message": "not a dict"},
        {"type": "assistant", "message": {"content": "not a list"}},
        {"type": "assistant", "message": {"content": ["str", {"type": "tool_use", "name": ""}]}},
        _tool_use("t1", "Bash", ["not", "a", "dict"]),
        _tool_result("t1", [{"type": "text", "text": "abc"}], is_error=False),
        SUCCESS_JSON,
    )
    result, calls = claude_code.parse_stream(out)
    assert result == SUCCESS_JSON
    assert len(calls) == 1 and calls[0]["tool"] == "Bash" and calls[0]["input"] == {}
    assert calls[0]["status"] == "completed" and calls[0]["output_chars"] > 0


def _backend(**kw) -> ClaudeCodeBackend:
    return ClaudeCodeBackend.create(kw, "", "m", 900)


def test_parse_stream_end_to_end_success():
    out = _stream(_tool_use("t1", "Bash", {"command": "ls"}), _tool_result("t1"), SUCCESS_JSON)
    r = _backend()._parse(out, "", 0)
    assert r["status"] == "done" and r["text"] == "pong" and r["cost"] == 0.13
    assert r["tools"] == ["Bash"]
    assert r["tool_calls"][0]["input"] == {"command": "ls"}
    assert r["tokens"] == TokenCounts(input=2 + 16223 + 11168, output=4, cache_read=11168, cache_write=16223).as_poll()


def test_parse_is_error_result_fails():
    out = _stream(_tool_use("t1", "Bash", {"command": "ls"}), {**SUCCESS_JSON, "is_error": True})
    r = _backend()._parse(out, "", 0)
    assert r["status"] == "failed" and r["tools"] == ["Bash"]


def test_parse_nonzero_exit_with_result_line_reports_result_text():
    out = _stream(_tool_use("t1", "Bash", {}), {**SUCCESS_JSON, "is_error": True, "result": "usage limit reached"})
    r = _backend()._parse(out, "stderr noise", 1)
    assert r["status"] == "failed" and r["text"] == "usage limit reached" and len(r["tool_calls"]) == 1


def test_parse_without_result_line_fails_with_stderr_or_stdout():
    out = _stream({"type": "system"}, _tool_use("t1", "Read", {"file_path": "a"}))
    r = _backend()._parse(out, "panic: boom", 1)
    assert r["status"] == "failed" and r["text"] == "panic: boom" and r["tools"] == ["Read"]
    assert _backend()._parse("only stdout", "", 1)["text"] == "only stdout"


def test_parse_old_single_json_output_still_works():
    r = _backend()._parse(json.dumps(SUCCESS_JSON), "", 0)
    assert r["status"] == "done" and r["text"] == "pong" and r["tools"] == [] and r["tool_calls"] == []


def test_parse_restricted_stream_still_detects_managed_mcp_conflict():
    out = _stream({"type": "system"}, _tool_use("t1", "Read", {}))
    r = _backend(tools="Read")._parse(out, _MANAGED_MCP_ERR.decode(), 1)
    assert r["status"] == "failed" and r["failure_kind"] == "environment" and r["tools"] == ["Read"]


def test_parse_stream_single_non_result_event_is_not_a_result():
    assert claude_code.parse_stream(_stream({"type": "system", "subtype": "init"}))[0] is None


def test_staleness_is_enabled_byte_level_with_opt_out_via_zero():
    """ADR 0081/#466: claude_code no longer opts out of staleness — a silent session
    fails retryable after `stale_after`; only an explicit `stale_after: 0` disables it.
    A legacy silent tool execution / slow first token produces no byte while working,
    so the effective window is floored at `SILENT_TOOL_STALE_FLOOR_S`."""
    from fabrikant.backends._oneshot import SILENT_TOOL_STALE_FLOOR_S

    assert _backend()._stale_after() == SILENT_TOOL_STALE_FLOOR_S
    assert ClaudeCodeBackend(stale_after=5)._stale_after() == SILENT_TOOL_STALE_FLOOR_S
    assert ClaudeCodeBackend(stale_after=9999)._stale_after() == 9999
    assert ClaudeCodeBackend(stale_after=0)._stale_after() is None


def test_parse_partial_exposes_tools_and_text_while_running():
    """Live view (ADR 0088): before the `result` line, tool calls and assistant text
    are already visible — the token totals only arrive with it."""
    text_event = {"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}}
    out = _stream({"type": "system", "subtype": "init"}, _tool_use("t1", "Read", {"file_path": "a"}), text_event)
    partial = _backend()._parse_partial(out, "")
    assert partial["text"] == "working"
    assert partial["tools"] == ["Read"] and partial["tool_calls"][0]["tool"] == "Read"
    assert partial["tokens"] == {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    done = _backend()._parse_partial(out + "\n" + json.dumps(SUCCESS_JSON), "")
    assert done["text"] == "pong" and done["tokens"]["output"] == 4 and done["cost"] == 0.13


# ---------------------------------------------------------------- connection secret (own Claude auth)
_API_KEY = "sk-ant-api03-connection-key-0123456789"
_OAUTH_TOKEN = "sk-ant-oat01-connection-token-0123456789"


@pytest.fixture
def bedrock_server_env(monkeypatch):
    """A deployment whose default claude_code route is Amazon Bedrock plus a server-wide Claude login."""
    monkeypatch.setenv(
        "FABRIKANT_AGENT_ENV_EXTRA",
        "CLAUDE_CODE_USE_BEDROCK,CLAUDE_CODE_USE_VERTEX,AWS_BEARER_TOKEN_BEDROCK,AWS_REGION,"
        "ANTHROPIC_BASE_URL,ANTHROPIC_DEFAULT_SONNET_MODEL,CLAUDE_CODE_OAUTH_TOKEN",
    )
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-key")
    monkeypatch.setenv("AWS_REGION", "eu-central-1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.invalid")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "eu.anthropic.claude-sonnet")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "server-api-key")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "server-oauth-token")


def _spawned_env(monkeypatch, be) -> dict:
    sid = be.create_task("/tmp/wd", "t")
    return _spawn(monkeypatch, be, sid)["proc"].kw["env"]


@pytest.mark.parametrize(
    ("secret", "mode", "var", "other"),
    [
        (_API_KEY, "api_key", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
        (_OAUTH_TOKEN, "subscription", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"),
    ],
)
def test_connection_secret_authenticates_and_drops_server_routing(
    monkeypatch, bedrock_server_env, secret, mode, var, other
):
    be = ClaudeCodeBackend.create({"password": secret, "auth_mode": mode}, "", "sonnet", 900)
    env = _spawned_env(monkeypatch, be)
    assert env[var] == secret
    assert other not in env
    for name in (
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "AWS_BEARER_TOKEN_BEDROCK",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
    ):
        assert name not in env, name
    assert env["AWS_REGION"] == "eu-central-1"  # unrelated extras stay
    assert all(secret not in arg for arg in be._build_cmd())  # never in the argv (visible in ps / pod specs)


def test_without_connection_secret_the_server_route_is_unchanged(monkeypatch, bedrock_server_env):
    be = ClaudeCodeBackend.create({}, "", "sonnet", 900)
    env = _spawned_env(monkeypatch, be)
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert env["AWS_BEARER_TOKEN_BEDROCK"] == "bedrock-key"
    assert env["ANTHROPIC_BASE_URL"] == "https://gateway.invalid"
    assert env["ANTHROPIC_API_KEY"] == "server-api-key"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "server-oauth-token"


def test_step_extra_env_still_overlays_a_secret_step(monkeypatch, bedrock_server_env):
    """`drop` only filters the server-wide part: the step's own additions (gh identity) stay."""
    be = ClaudeCodeBackend.create({"password": _OAUTH_TOKEN, "auth_mode": "subscription"}, "", "sonnet", 900)
    be.extra_env = {"GH_TOKEN": "step-identity"}
    assert _spawned_env(monkeypatch, be)["GH_TOKEN"] == "step-identity"


@pytest.mark.parametrize("blank", ["", "   ", None])
def test_blank_secret_means_server_auth(monkeypatch, bedrock_server_env, blank):
    be = ClaudeCodeBackend.create({"password": blank}, "", "sonnet", 900)
    assert be._env_drop() is None
    assert be._env() == {"ANTHROPIC_API_KEY": "server-api-key", "CLAUDE_CODE_OAUTH_TOKEN": "server-oauth-token"}


@pytest.mark.parametrize(
    ("secret", "mode", "expected"),
    [(_API_KEY, "api_key", "api"), (_OAUTH_TOKEN, "subscription", "subscription")],
)
def test_billing_follows_the_connection_mode(bedrock_server_env, secret, mode, expected):
    """The server's API key would make every step `api`; the connection's explicit mode decides."""
    assert (
        ClaudeCodeBackend.create({"password": secret, "auth_mode": mode}, "", "sonnet", 900).billing().value == expected
    )


def test_connection_secret_without_mode_is_refused_before_starting(bedrock_server_env):
    """A claude_code secret without an explicit auth_mode never falls back to the server-wide login."""
    from fabrikant.connections import InvalidConnection

    with pytest.raises(InvalidConnection) as err:
        ClaudeCodeBackend.create({"password": _OAUTH_TOKEN}, "", "sonnet", 900)
    assert "auth_mode" in str(err.value) and _OAUTH_TOKEN not in str(err.value)
    with pytest.raises(InvalidConnection) as err:
        ClaudeCodeBackend.create({"password": _OAUTH_TOKEN, "auth_mode": "api_key"}, "", "sonnet", 900)
    assert "sk-ant-api" in str(err.value) and _OAUTH_TOKEN not in str(err.value)


@pytest.mark.parametrize(
    ("mode", "secret"),
    [("api_key", _OAUTH_TOKEN), ("subscription", _API_KEY)],
)
def test_step_password_prefix_error_without_a_connection_names_the_step(mode, secret, bedrock_server_env):
    from fabrikant.connections import InvalidConnection

    with pytest.raises(InvalidConnection) as err:
        ClaudeCodeBackend.create({"name": "build", "password": secret, "auth_mode": mode}, "", "sonnet", 900)
    message = str(err.value)
    assert "Step 'build'" in message and "auth_mode" in message
    assert "Connection 'build'" not in message and "Verbindung 'build'" not in message
    assert secret not in message


def test_step_password_invalid_auth_mode_without_a_connection_names_the_step(bedrock_server_env):
    from fabrikant.connections import InvalidConnection

    wrong_mode = "sk-ant-api03-pasted-into-auth_mode"
    with pytest.raises(InvalidConnection) as err:
        ClaudeCodeBackend.create(
            {"name": "build", "password": _OAUTH_TOKEN, "auth_mode": wrong_mode}, "", "sonnet", 900
        )
    message = str(err.value)
    assert "Step 'build'" in message and "auth_mode" in message
    assert "Connection 'build'" not in message and "Verbindung 'build'" not in message
    assert wrong_mode not in message and _OAUTH_TOKEN not in message


def test_env_rejects_a_secret_without_auth_mode_instead_of_asserting(bedrock_server_env):
    from fabrikant.connections import InvalidConnection

    be = ClaudeCodeBackend.create({"password": _OAUTH_TOKEN, "auth_mode": "subscription"}, "", "sonnet", 900)
    be._auth_mode = None
    with pytest.raises(InvalidConnection) as err:
        be._env()
    assert "auth_mode" in str(err.value) and _OAUTH_TOKEN not in str(err.value)


def test_stored_claude_code_connection_reaches_the_cli_but_not_the_intent(monkeypatch, bedrock_server_env):
    """End to end over the store: `connection: <name>` → step `password` → CLI auth; the display
    resolution (step intent) carries no secret, and the secret is registered for log masking."""
    from fabrikant import connections, secrets
    from fabrikant.connections import AuthMode, Connection, ConnectionKind

    monkeypatch.delenv("FABRIKANT_AGENT_BACKEND", raising=False)
    connections.save_connection(
        Connection(
            name="claude-sub",
            kind=ConnectionKind.AGENT,
            driver="claude_code",
            model="sonnet",
            secret=_OAUTH_TOKEN,
            auth_mode=AuthMode.SUBSCRIPTION,
        )
    )
    step = {"type": "agent", "connection": "claude-sub", "prompt": "p"}
    display = connections.apply_to_step(step, with_secret=False)
    assert "password" not in display and _OAUTH_TOKEN not in repr(display)
    assert display.get("auth_mode") == "subscription"  # the mode is not a secret
    resolved = connections.apply_to_step(step)
    assert resolved["backend"] == "claude_code" and resolved["auth_mode"] == "subscription"
    be = ClaudeCodeBackend.create(resolved, "", resolved["model"], 900)
    env = _spawned_env(monkeypatch, be)
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == _OAUTH_TOKEN
    assert "CLAUDE_CODE_USE_BEDROCK" not in env and "ANTHROPIC_API_KEY" not in env
    assert be.billing().value == "subscription"
    assert secrets._redact(f"token={_OAUTH_TOKEN}") == "token=[REDACTED]"  # log masking knows it


def test_parse_expired_oauth_token_is_actionable_auth_failure():
    """Issue #543: expired subscription token → `auth` class + actionable credential hint."""
    result = {
        **SUCCESS_JSON,
        "subtype": "error_during_execution",
        "is_error": True,
        "api_error_status": 401,
        "is_api_error_message": True,
        "result": "Failed to authenticate: OAuth token revoked. Please log in again or contact your administrator.",
    }
    r = _backend()._parse(_stream(result), "", 0)
    assert r["status"] == "failed" and r["failure_kind"] == "auth"
    assert "CLAUDE_CODE_OAUTH_TOKEN" in r["text"] and "ANTHROPIC_API_KEY" in r["text"]
    assert "OAuth token revoked" in r["text"]
    r2 = _backend()._parse(_stream(result), "", 1)
    assert r2["failure_kind"] == "auth" and "CLAUDE_CODE_OAUTH_TOKEN" in r2["text"]


def test_parse_401_with_connection_secret_points_to_the_connection(monkeypatch):
    """Rejected connection secret: point to the connection's secret, not unused server auth variables."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    result = {
        **SUCCESS_JSON,
        "subtype": "error_during_execution",
        "is_error": True,
        "api_error_status": 401,
        "result": "Failed to authenticate: invalid token",
    }
    r = ClaudeCodeBackend.create({"password": _OAUTH_TOKEN, "auth_mode": "subscription"}, "", "sonnet", 900)._parse(
        _stream(result), "", 0
    )
    assert r["status"] == "failed" and r["failure_kind"] == "auth" and r["connection_auth"] is True
    assert "connection's secret" in r["text"] and "invalid token" in r["text"]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in r["text"] and "ANTHROPIC_API_KEY" not in r["text"]


def test_parse_401_with_terse_or_empty_result_is_auth_and_keeps_usage():
    """Issue #543 review: api_error_status 401 is authoritative even when `result` is empty or terse."""
    tokens = TokenCounts(input=2 + 16223 + 11168, output=4, cache_read=11168, cache_write=16223).as_poll()
    for text in ("", "unauthorized"):
        result = {
            **SUCCESS_JSON,
            "subtype": "error_during_execution",
            "is_error": True,
            "api_error_status": 401,
            "result": text,
        }
        r = _backend()._parse(_stream(result), "", 0)
        assert r["status"] == "failed" and r["failure_kind"] == "auth"
        assert "CLAUDE_CODE_OAUTH_TOKEN" in r["text"] and "ANTHROPIC_API_KEY" in r["text"]
        assert r["tokens"] == tokens and r["cost"] == 0.13


def test_stream_events_skips_lines_that_are_no_json_object():
    assert list(claude_code._stream_events('noise\n[1]\n{"type": "a"}\n\n{"type": "b"}')) == [
        {"type": "a"},
        {"type": "b"},
    ]


@pytest.mark.parametrize("event", [{}, {"message": "text"}, {"message": {}}, {"message": {"content": "text"}}])
def test_content_blocks_without_a_content_list(event):
    assert claude_code._content_blocks(event) == []


def test_content_blocks_skips_odd_blocks():
    assert claude_code._content_blocks({"message": {"content": ["x", {"type": "text"}, None]}}) == [{"type": "text"}]


def test_stream_text_joins_only_text_blocks():
    blocks = [{"type": "text", "text": "a"}, {"type": "tool_use"}, {"type": "text", "text": 1}]
    out = "\n".join(json.dumps({"message": {"content": b}}) for b in (blocks, [{"type": "text", "text": "b"}]))
    assert claude_code._stream_text(out) == "a\nb"
