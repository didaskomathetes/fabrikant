"""Backends: copilot (GitHub Copilot CLI, One-Shot `copilot -p`)."""

import io
import json
import os
import shutil
import signal
import subprocess
import time

import pytest

from fabrikant.backends import CopilotBackend
from fabrikant.backends.copilot import COPILOT_NO_TOOLS
from fabrikant.steps.agent import _step_agent_backend

_FAKE_EXIT_TIMEOUT_S = 2.0


class FakeStdin:
    """Bytes buffer; close() marks closed, flush() after close → ValueError.

    Models `subprocess.Popen`: `communicate()` flushes the (possibly already
    closed) stdin stream — exactly what triggered
    `ValueError: flush of closed file` in production."""

    def __init__(self):
        self.buf = io.BytesIO()
        self.closed = False

    def write(self, b):
        self.buf.write(b)

    def close(self):
        self.closed = True

    def flush(self):
        if self.closed:
            raise ValueError("flush of closed file")

    def getvalue(self):
        return self.buf.getvalue()


class FakePopen:
    initial_returncode: int | None = None

    def __init__(self, cmd, cwd=None, **kw):
        self.cmd = cmd
        self.cwd = cwd
        self.kw = kw
        self.pid = 777
        self.returncode = FakePopen.initial_returncode
        self._out = b""
        self._err = b""
        self.killed = False
        self.stdin = FakeStdin()
        self.stdin_buf = self.stdin  # stable access, even after send_prompt (stdin→None)

    def poll(self):
        return self.returncode

    def communicate(self):
        if self.stdin is not None:
            self.stdin.flush()
            self.stdin.close()
        # Like real Popen: blocks until the process ends (EOF) — the base's drain
        # thread already calls communicate() at spawn.
        deadline = time.monotonic() + _FAKE_EXIT_TIMEOUT_S
        while self.returncode is None and time.monotonic() < deadline:
            time.sleep(0.005)
        return self._out, self._err

    def kill(self):
        self.killed = True


def _mk(tmp_path, monkeypatch):
    """copilot CLI stub on PATH + FakePopen; → (popen calls)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "copilot"
    exe.write_text("#!/bin/sh\nexit 0\n")
    os.chmod(exe, 0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    calls: list = []

    def fake_popen(cmd, cwd=None, **kw):
        p = FakePopen(cmd, cwd=cwd, **kw)
        calls.append(p)
        return p

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    return calls


def _spawn(monkeypatch, be, sid, prompt="hello prompt", directory="/tmp/wd"):
    captured = {}

    def fake_popen(cmd, cwd=None, **kw):
        p = FakePopen(cmd, cwd=cwd, **kw)
        captured["proc"] = p
        return p

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    be.send_prompt(sid, prompt, directory)
    return captured


# ---------------------------------------------------------------- health
def test_health_true_when_copilot_found(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/copilot")
    assert CopilotBackend().health() is True


def test_health_false_when_copilot_missing(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert CopilotBackend().health() is False


# ---------------------------------------------------------------- create_task
def test_create_task_returns_id_and_stores_record():
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "title")
    assert sid.startswith("copilot-")
    rec = be._sessions[sid]
    assert rec["proc"] is None
    assert rec["workdir"] == "/tmp/wd"


# ---------------------------------------------------------------- send_prompt
def test_send_prompt_spawns_with_default_flags_and_stdin(monkeypatch):
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    cap = _spawn(monkeypatch, be, sid)
    cmd = cap["proc"].cmd
    assert cmd[0] == "copilot"
    assert cmd[cmd.index("--output-format") + 1] == "json"
    assert "--no-ask-user" in cmd
    assert "--allow-all-tools" in cmd
    assert "--model" not in cmd
    assert cap["proc"].cwd == "/tmp/wd"
    assert cap["proc"].stdin_buf.getvalue() == b"hello prompt"
    assert cap["proc"].stdin is None  # send_prompt closes stdin and sets it to None
    assert be._sessions[sid]["proc"] is cap["proc"]


def test_send_prompt_sets_model_and_strips_anthropic_prefix(monkeypatch):
    be = CopilotBackend(model="anthropic/claude-sonnet-4-5")
    sid = be.create_task("/tmp/wd", "t")
    cap = _spawn(monkeypatch, be, sid)
    cmd = cap["proc"].cmd
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-4-5"


def test_send_prompt_tools_override_uses_allow_tool(monkeypatch):
    be = CopilotBackend(tools="shell,write")
    sid = be.create_task("/tmp/wd", "t")
    cap = _spawn(monkeypatch, be, sid)
    cmd = cap["proc"].cmd
    assert "--allow-tool=shell,write" in cmd
    assert "--allow-all-tools" not in cmd


def test_create_accepts_tools_list(monkeypatch):
    monkeypatch.delenv("FABRIKANT_COPILOT_TOOLS", raising=False)
    be = CopilotBackend.create({"tools": ["shell", "write"]}, "", "", 900)
    assert be.tools == "shell,write"


def test_available_tools_is_a_hard_limit_without_allow_all(monkeypatch):
    """`available_tools` → `--available-tools`, reads approved, built-in MCP off, never `--allow-all-tools`."""
    monkeypatch.setenv("FABRIKANT_COPILOT_TOOLS", "shell,write")  # builder approvals: not for a restricted run
    be = CopilotBackend.create({"available_tools": ["view", "glob", "grep"]}, "", "", 900)
    cmd = be._build_cmd()
    assert "--available-tools=view,glob,grep" in cmd
    assert "--allow-tool=read" in cmd
    assert "--disable-builtin-mcps" in cmd
    assert "--allow-all-tools" not in cmd and "--allow-all" not in cmd
    assert not any("shell" in c or "write" in c for c in cmd)


def test_available_tools_keeps_step_approvals(monkeypatch):
    """A restricted step may name its approvals itself; an empty limit means no tools, not the default."""
    be = CopilotBackend.create({"available_tools": "view", "tools": "read(src/*)"}, "", "", 900)
    assert "--allow-tool=read(src/*)" in be._build_cmd()
    empty = CopilotBackend.create({"available_tools": ""}, "", "", 900)._build_cmd()
    assert f"--available-tools={COPILOT_NO_TOOLS}" in empty and "--allow-all-tools" not in empty


def test_send_prompt_sets_auto_update_env(monkeypatch):
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    cap = _spawn(monkeypatch, be, sid)
    assert cap["proc"].kw.get("env", {}).get("COPILOT_AUTO_UPDATE") == "false"


def test_send_prompt_one_shot_only(monkeypatch):
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    _spawn(monkeypatch, be, sid)
    with pytest.raises(RuntimeError, match="One-Shot"):
        be.send_prompt(sid, "again", "/tmp/wd")


# ---------------------------------------------------------------- _extract_result
def test_extract_result_from_result_field():
    out = '{"type":"message","role":"assistant","content":"thinking"}\n{"type":"result","result":"final answer"}\n'
    assert CopilotBackend._extract_result(out) == ("final answer", True)


def test_extract_result_from_assistant_text():
    out = '{"type":"message","role":"assistant","content":"just text"}\n'
    assert CopilotBackend._extract_result(out) == ("just text", True)


def test_extract_result_from_content_blocks():
    out = '{"role":"assistant","content":[{"type":"text","text":"block "},{"type":"text","text":"text"}]}\n'
    assert CopilotBackend._extract_result(out) == ("block text", True)


def test_extract_result_falls_back_to_raw_stdout():
    assert CopilotBackend._extract_result("plain non-json output") == ("plain non-json output", True)
    assert CopilotBackend._extract_result("") == ("", False)


def test_extract_result_prefers_result_over_text():
    out = '{"role":"assistant","content":"early"}\n{"type":"result","result":"late"}\n'
    assert CopilotBackend._extract_result(out) == ("late", True)


def test_extract_result_from_copilot_assistant_message_data():
    """Real Copilot CLI schema (1.0.98): answer in `assistant.message` →
    `data.content`; the `result` line has only exitCode/usage (NO text)."""
    out = (
        '{"type":"assistant.message_delta","data":{"deltaContent":"all "}}\n'
        '{"type":"assistant.message","data":{"content":"all good","model":"claude-sonnet-5.5"}}\n'
        '{"type":"result","exitCode":0,"usage":{"premiumRequests":1}}\n'
    )
    assert CopilotBackend._extract_result(out) == ("all good", True)


def test_extract_result_from_deltas_when_no_final_message():
    """Only streaming deltas (no final assistant.message) → accumulated deltas."""
    out = (
        '{"type":"assistant.message_delta","data":{"deltaContent":"hel"}}\n'
        '{"type":"assistant.message_delta","data":{"deltaContent":"lo"}}\n'
    )
    assert CopilotBackend._extract_result(out) == ("hello", True)


def test_extract_result_skips_non_dict_json_lines():
    """Valid JSON that is NOT an object (array/number/string) is skipped,
    not crashed on — the actual answer is still extracted."""
    out = '[1, 2, 3]\n42\n"just a string"\n{"type":"assistant.message","data":{"content":"real answer"}}\n'
    assert CopilotBackend._extract_result(out) == ("real answer", True)


def test_extract_result_mixed_stream_uses_json_not_raw_fallback():
    """Mixed stream (some parseable, some broken lines):
    `parsed_json` is set as soon as ONE line parses as JSON →
    the raw-stdout fallback is NOT chosen. Without a final answer the
    result is `("", False)` — not the raw stream text."""
    out = 'no json, just text\n{"type":"assistant.turn_start","data":{"turnId":"0"}}\n{"broken": \n'
    assert CopilotBackend._extract_result(out) == ("", False)


def test_extract_result_no_final_answer_in_jsonl_is_not_found():
    """Regression (review-pr 2026-10-18): JSONL stream WITHOUT a final answer
    (only turn_start/model.call_start/empty deltas) → found=False, so
    `_parse` marks the run as failed instead of 'pass' with empty output."""
    out = (
        '{"type":"user.message","data":{"content":"prompt"}}\n'
        '{"type":"assistant.turn_start","data":{"turnId":"0"}}\n'
        '{"type":"model.call_start","data":{"turnId":"0","model":"gpt-5-mini"}}\n'
        '{"type":"assistant.reasoning_delta","data":{"deltaContent":""}}\n'
    )
    assert CopilotBackend._extract_result(out) == ("", False)


def test_extract_result_empty_deltas_only_is_not_found():
    """Only EMPTY deltas (model call started, answer never arrived) → found=False."""
    out = '{"type":"assistant.message_delta","data":{"deltaContent":""}}\n'
    assert CopilotBackend._extract_result(out) == ("", False)


def test_extract_result_truncated_stream_without_result_event_is_not_found():
    """Regression (review-pr 2026-10-18, case 2): JSONL stream is TRUNCATED on
    shutdown (CLI stdout-dispose timeout) — session events and an intermediate
    turn (plan text) are there, but the terminating `result` event is missing
    → found=False, so `_parse` marks the run as failed (retryable) instead of
    'pass' with the plan text as the 'answer'."""
    out = (
        '{"type":"session.start","data":{"sessionId":"x"}}\n'
        '{"type":"assistant.turn_start","data":{"turnId":"0"}}\n'
        '{"type":"assistant.message","data":{"content":"Plan: read state file and list PRs"}}\n'
        '{"type":"tool.execution_start","data":{"toolName":"bash"}}\n'
    )
    assert CopilotBackend._extract_result(out) == ("", False)


def test_extract_result_complete_stream_with_result_event():
    """Complete stream (result event present) → the final assistant.message
    is extracted, even if intermediate turns with text preceded it."""
    out = (
        '{"type":"session.start","data":{"sessionId":"x"}}\n'
        '{"type":"assistant.turn_start","data":{"turnId":"0"}}\n'
        '{"type":"assistant.message","data":{"content":"intermediate status"}}\n'
        '{"type":"assistant.message","data":{"content":"nothing to do — no open fabrikant PR"}}\n'
        '{"type":"result","exitCode":0,"usage":{}}\n'
    )
    assert CopilotBackend._extract_result(out) == ("nothing to do — no open fabrikant PR", True)


def test_poll_failed_when_stream_truncated_without_result_event():
    """exit 0 + truncated JSONL stream (intermediate-turn text, no
    result event) → 'failed' + retryable (instead of 'done' with plan text)."""
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p.returncode = 0
    p._out = (
        b'{"type":"session.start","data":{"sessionId":"x"}}\n'
        b'{"type":"assistant.turn_start","data":{"turnId":"0"}}\n'
        b'{"type":"assistant.message","data":{"content":"Plan: list PRs"}}\n'
    )
    be._sessions[sid]["proc"] = p
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "failed"
    assert "ohne finale Antwort" in r["text"]
    assert r["retryable"] is True


# ---------------------------------------------------------------- poll
def test_poll_running_when_proc_not_started():
    be = CopilotBackend()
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
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    be._sessions[sid]["proc"] = FakePopen([])  # rc=None → running
    assert be.poll(sid, "/tmp/wd")["status"] == "running"


def test_poll_stale_when_running_too_long(monkeypatch):
    be = CopilotBackend(stale_after=1)
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    be._sessions[sid]["proc"] = p
    be._sessions[sid]["started"] = 0  # far in the past
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "failed"
    assert "inaktiv" in r["text"]


def test_poll_done_with_jsonl_result():
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p.returncode = 0
    p._out = json.dumps({"type": "result", "result": "pong"}).encode()
    be._sessions[sid]["proc"] = p
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "done"
    assert r["text"] == "pong"
    assert r["tokens"] == {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    assert r["cost"] == 0.0
    assert r["tools"] == []


def test_poll_done_with_plain_text_fallback():
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p.returncode = 0
    p._out = b"plain answer"
    be._sessions[sid]["proc"] = p
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "done"
    assert r["text"] == "plain answer"


def test_poll_failed_when_rc_zero_but_no_final_answer():
    """Regression (review-pr 2026-10-18): exit 0 + JSONL without a final answer
    → 'failed' (not 'done'), so the run fails and alerts."""
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p.returncode = 0
    p._out = (
        b'{"type":"assistant.turn_start","data":{"turnId":"0"}}\n'
        b'{"type":"model.call_start","data":{"turnId":"0","model":"gpt-5-mini"}}\n'
        b'{"type":"assistant.reasoning_delta","data":{"deltaContent":""}}\n'
    )
    be._sessions[sid]["proc"] = p
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "failed"
    assert "ohne finale Antwort" in r["text"]
    # Transient (API outage) → the agent step may restart the session.
    assert r["retryable"] is True


def test_poll_failed_on_nonzero_rc():
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p.returncode = 1
    p._err = b"boom"
    be._sessions[sid]["proc"] = p
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "failed"
    assert "boom" in r["text"]


def test_poll_failed_on_nonzero_rc_uses_stdout_when_no_stderr():
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p.returncode = 1
    p._out = b"error detail"
    be._sessions[sid]["proc"] = p
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "failed"
    assert "error detail" in r["text"]


# ---------------------------------------------------------------- _session_error_reason
def test_session_error_reason_from_quota_event():
    """Quota error (HTTP 402): `type` + `message` from the `session.error` event."""
    out = (
        '{"type":"session.start","data":{"sessionId":"x"}}\n'
        '{"type":"session.error","data":{"type":"quota","message":"monthly quota exceeded (HTTP 402)"}}\n'
    )
    assert CopilotBackend._session_error_reason(out) == "session.error: quota — monthly quota exceeded (HTTP 402)"


def test_session_error_reason_from_code_and_error_field():
    """Error kind in `code`, description in `error` (other schema variant)."""
    out = '{"type":"session.error","data":{"code":"402","error":"payment required"}}\n'
    assert CopilotBackend._session_error_reason(out) == "session.error: 402 — payment required"


def test_session_error_reason_type_only():
    """Only the error kind, no description → only the kind."""
    out = '{"type":"session.error","data":{"type":"quota"}}\n'
    assert CopilotBackend._session_error_reason(out) == "session.error: quota"


def test_session_error_reason_message_only():
    """A payload with only the message → just the message after the prefix."""
    out = '{"type":"session.error","data":{"message":"rate limited"}}\n'
    assert CopilotBackend._session_error_reason(out) == "session.error: rate limited"


def test_session_error_reason_empty_without_event():
    """No `session.error` event → empty (the caller falls back to stderr/stdout)."""
    out = '{"type":"session.start","data":{"sessionId":"x"}}\n{"type":"result","exitCode":1}\n'
    assert CopilotBackend._session_error_reason(out) == ""
    assert CopilotBackend._session_error_reason("") == ""


def test_session_error_reason_ignores_broken_and_non_dict_lines():
    """Broken/non-object JSON lines are skipped, the event behind them is found."""
    out = 'no json\n[1, 2]\n42\n{"type":"session.error","data":{"type":"quota","message":"limit"}}\n'
    assert CopilotBackend._session_error_reason(out) == "session.error: quota — limit"


def test_session_error_reason_ignores_non_dict_data():
    """`data` without useful fields (e.g. a string) → no crash, only the event type."""
    out = '{"type":"session.error","data":"quota"}\n'
    assert CopilotBackend._session_error_reason(out) == "session.error"


# ---------------------------------------------------------------- _parse: session.error in the error
def test_poll_failed_includes_session_error_reason():
    """Exit ≠ 0 + `session.error` (quota) → the reason lands in the error message,
    ahead of the stderr/stdout context."""
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p.returncode = 1
    p._out = (
        b'{"type":"session.start","data":{"sessionId":"x"}}\n'
        b'{"type":"session.error","data":{"type":"quota","message":"monthly quota exceeded (HTTP 402)"}}\n'
    )
    p._err = b"copilot exited with code 1"
    be._sessions[sid]["proc"] = p
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "failed"
    assert "session.error: quota" in r["text"]
    assert "monthly quota exceeded (HTTP 402)" in r["text"]
    # The reason comes before the context.
    assert r["text"].index("session.error: quota") < r["text"].index("copilot exited with code 1")


def test_poll_failed_without_session_error_uses_stderr():
    """Exit ≠ 0 WITHOUT a `session.error` event → as before: stderr (or stdout) as text,
    no `session.error` prefix."""
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p.returncode = 1
    p._out = b'{"type":"session.start","data":{"sessionId":"x"}}\n'
    p._err = b"boom"
    be._sessions[sid]["proc"] = p
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "failed"
    assert "session.error" not in r["text"]
    assert r["text"] == "boom"


def test_poll_after_send_prompt_no_flush_of_closed_stdin(monkeypatch):
    """Regression (issue: review-pr 'flush of closed file').

    `send_prompt` writes the prompt, closes stdin and sets it to None.
    `poll()` then calls `communicate()` — that must NOT flush the (None) stream,
    otherwise `ValueError: flush of closed file`."""
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    cap = _spawn(monkeypatch, be, sid, prompt="review the PR")
    p = cap["proc"]
    p._out = json.dumps({"type": "result", "result": "review done"}).encode()  # output before exit (like real)
    p.returncode = 0
    r = be.poll(sid, "/tmp/wd")
    assert r["status"] == "done"
    assert r["text"] == "review done"


# ---------------------------------------------------------------- cancel
def test_cancel_kills_process_group(monkeypatch):
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    be._sessions[sid]["proc"] = p
    calls = []
    monkeypatch.setattr(os, "getpgid", lambda pid: (calls.append(("getpgid", pid)), pid)[1])
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: (calls.append(("killpg", pgid, sig)), p.kill())[1])
    be.cancel(sid, "/tmp/wd")
    assert p.killed
    assert ("killpg", 777, signal.SIGKILL) in calls


def test_cancel_unknown_session_is_noop():
    be = CopilotBackend()
    be.cancel("unknown", "/tmp/wd")  # no exception


def test_cancel_finished_proc_is_noop(monkeypatch):
    be = CopilotBackend()
    sid = be.create_task("/tmp/wd", "t")
    p = FakePopen([])
    p.returncode = 0
    be._sessions[sid]["proc"] = p
    be.cancel(sid, "/tmp/wd")  # no exception, no kill
    assert p.killed is False


# ---------------------------------------------------------------- agent.py-Dispatch
def test_agent_backend_copilot_is_known(monkeypatch):
    # copilot is registered → no ValueError, model is optional.
    import shutil

    monkeypatch.delenv("FABRIKANT_AGENT_MODEL", raising=False)
    monkeypatch.delenv("FABRIKANT_COPILOT_TOOLS", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: None)  # health() → False
    r = _step_agent_backend({}, {}, lambda m: None, "copilot", "p")
    assert r["ok"] is False
    assert "copilot" in r["summary"]


def test_agent_backend_unknown_still_raises():
    with pytest.raises(ValueError, match="copilot"):
        _step_agent_backend({}, {}, lambda m: None, "bogus", "p")


def test_parse_reports_premium_requests_from_result_event():
    out = (
        '{"type":"assistant.message","data":{"content":"ok"}}\n'
        '{"type":"result","exitCode":0,"usage":{"premiumRequests":3}}\n'
    )
    r = CopilotBackend()._parse(out, "", 0)
    assert r["status"] == "done" and r["premium_requests"] == 3
    assert r["tokens"] == {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}


def test_parse_without_usage_has_no_premium_requests_key():
    out = '{"type":"assistant.message","data":{"content":"ok"}}\n{"type":"result","exitCode":0,"usage":{}}\n'
    assert "premium_requests" not in CopilotBackend()._parse(out, "", 0)


def test_premium_requests_survive_failure_and_ignore_bad_values():
    assert CopilotBackend._premium_requests('{"type":"result","usage":{"premiumRequests":"x"}}\nnope\n') is None
    out = '{"type":"result","usage":{"premiumRequests":2}}\n'
    assert CopilotBackend()._parse(out, "boom", 1)["premium_requests"] == 2


class _Log:
    def __init__(self):
        self.events = []

    def event(self, kind, **data):
        self.events.append((kind, data))


def test_record_cost_event_carries_premium_requests_only_when_reported():
    from fabrikant.steps.agent import _record_cost

    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    lg = _Log()
    _record_cost(lg, "s", usage, {"premium_requests": 2})
    _record_cost(lg, "s", usage, {})
    assert lg.events[0][1]["premium_requests"] == 2
    assert "premium_requests" not in lg.events[1][1]


# ---------------------------------------------------------------- tool calls (trace)
# Trimmed from a real `copilot --output-format json` session (gpt-6.1-terra, 2026-12-04).
_TOOL_EVENTS = [
    {"type": "session.start", "data": {}},
    {
        "type": "tool.execution_start",
        "timestamp": "2026-12-04T15:14:08.990Z",
        "data": {
            "toolCallId": "call_1",
            "toolName": "bash",
            "arguments": {"command": "echo hello && ls", "description": "Run"},
        },
    },
    {
        "type": "tool.execution_complete",
        "data": {
            "toolCallId": "call_1",
            "success": True,
            "shellExecution": {"exitCode": 0},
            "result": {"content": "hello\n"},
        },
    },
    {
        "type": "tool.execution_start",
        "timestamp": "2026-12-04T15:14:11.370Z",
        "data": {
            "toolCallId": "custom_2",
            "toolName": "apply_patch",
            "arguments": "*** Begin Patch\n*** Add File: note.txt\n+hi\n*** End Patch\n",
        },
    },
    {
        "type": "tool.execution_complete",
        "data": {"toolCallId": "custom_2", "success": False, "result": {"content": "no"}},
    },
    {
        "type": "tool.execution_start",
        "data": {"toolCallId": "call_3", "toolName": "view", "arguments": {"path": "/work/note.txt"}},
    },
    {"type": "assistant.message", "data": {"content": "done", "toolRequests": []}},
    {"type": "result", "exitCode": 0, "usage": {"premiumRequests": 1}},
]


def _jsonl(events):
    return "\n".join(json.dumps(e) for e in events) + "\n"


def test_parse_traces_tool_calls_paired_by_call_id():
    r = CopilotBackend()._parse(_jsonl(_TOOL_EVENTS), "", 0)
    assert r["status"] == "done" and r["text"] == "done"
    assert r["tool_calls"] == [
        {
            "tool": "bash",
            "input": {"command": "echo hello && ls", "description": "Run"},
            "ts": "2026-12-04T15:14:08.990Z",
            "status": "completed",
            "output_chars": 6,
            "exit_code": 0,
        },
        {
            "tool": "apply_patch",
            "input": {"input": "*** Begin Patch\n*** Add File: note.txt\n+hi\n*** End Patch\n"},
            "ts": "2026-12-04T15:14:11.370Z",
            "status": "failed",
            "output_chars": 2,
        },
        {"tool": "view", "input": {"path": "/work/note.txt"}},  # no completion event: no status
    ]
    assert r["tools"] == ["bash", "apply_patch", "view"]


def test_parse_keeps_auth_output_evidence_on_tool_call():
    events = [
        {
            "type": "tool.execution_start",
            "data": {"toolCallId": "call_1", "toolName": "bash", "arguments": {"command": "gh pr comment 1"}},
        },
        {
            "type": "tool.execution_complete",
            "data": {
                "toolCallId": "call_1",
                "success": False,
                "result": {"content": "remote: token expired"},
            },
        },
        {"type": "assistant.message", "data": {"content": "done", "toolRequests": []}},
        {"type": "result", "exitCode": 0},
    ]
    r = CopilotBackend()._parse(_jsonl(events), "", 0)
    assert r["status"] == "done"
    assert r["tool_calls"][0]["status"] == "failed"
    assert r["tool_calls"][0]["output_chars"] == len("remote: token expired")
    assert r["tool_calls"][0]["output_tail"] == "remote: token expired"


def test_parse_failed_session_keeps_tool_calls():
    r = CopilotBackend()._parse(_jsonl(_TOOL_EVENTS[:3]), "boom", 1)
    assert r["status"] == "failed" and [c["tool"] for c in r["tool_calls"]] == ["bash"]


def test_parse_tool_calls_tolerates_malformed_events():
    from fabrikant.backends._oneshot import TOOL_ARG_MAX
    from fabrikant.backends.copilot import parse_tool_calls

    out = _jsonl(
        [
            {"type": "tool.execution_start", "data": {"toolName": "bash"}},  # no call id
            {"type": "tool.execution_start", "data": {"toolCallId": "a"}},  # no tool name
            {"type": "tool.execution_complete", "data": {"toolCallId": "unknown", "success": True}},
            {"type": "tool.execution_start", "data": {"toolCallId": "b", "toolName": "bash", "arguments": None}},
            {
                "type": "tool.execution_complete",
                "data": {"toolCallId": "b", "success": "yes", "shellExecution": {"exitCode": True}},
            },
            {
                "type": "tool.execution_start",
                "data": {"toolCallId": "c", "toolName": "bash", "arguments": {"command": "x" * (TOOL_ARG_MAX + 5)}},
            },
        ]
    )
    calls = parse_tool_calls("not json\n[1]\n" + out)
    assert calls[0] == {"tool": "bash", "input": {}}
    assert len(calls[1]["input"]["command"]) == TOOL_ARG_MAX + 1  # capped + "…"


def test_parse_partial_exposes_tools_and_deltas_while_running():
    """Live view (ADR 0088): started tool calls and streamed deltas are visible
    before the terminating `result` event (which the terminal parse requires)."""
    out = _jsonl(
        [
            {"type": "session.start", "data": {"sessionId": "x"}},
            {
                "type": "tool.execution_start",
                "data": {"toolCallId": "1", "toolName": "bash", "arguments": {"command": "ls"}},
            },
            {"type": "assistant.message_delta", "data": {"deltaContent": "hel"}},
            {"type": "assistant.message_delta", "data": {"deltaContent": "lo"}},
        ]
    )
    partial = CopilotBackend()._parse_partial(out, "")
    assert partial["text"] == "hello"
    assert partial["tools"] == ["bash"] and partial["tool_calls"][0]["tool"] == "bash"
    assert partial["tokens"] == {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    # The terminal parse still rejects the truncated stream (no result event).
    assert CopilotBackend._extract_result(out) == ("", False)


# ---------------------------------------------------------------- recorded-style 1.0.108 session.error events
# Schema-shaped fixtures from `schemas/session-events.schema.json` of Copilot CLI 1.0.108
# (no verbatim session.error from the original run was captured).
def _session_error_event(error_type=None, error_code=None, status_code=None, message="", **extra):
    data = {"message": message, **extra}
    if error_type is not None:
        data["errorType"] = error_type
    if error_code is not None:
        data["errorCode"] = error_code
    if status_code is not None:
        data["statusCode"] = status_code
    return json.dumps({"type": "session.error", "data": data})


def _event_stream(*events, exit_code=1):
    return (
        "\n".join(
            [
                json.dumps({"type": "session.start", "data": {"sessionId": "s1"}}),
                *events,
                json.dumps({"type": "result", "exitCode": exit_code, "usage": {}}),
            ]
        )
        + "\n"
    )


def test_session_error_reason_from_schema_fields():
    out = _event_stream(_session_error_event("quota", message="You have exceeded your monthly quota", status_code=402))
    assert CopilotBackend._session_error_reason(out) == ("session.error: quota — You have exceeded your monthly quota")


@pytest.mark.parametrize(
    ("error_type", "error_code", "kind"),
    [
        ("quota", None, "environment"),
        ("authentication", None, "auth"),
        ("authorization", None, "environment"),
        ("policy", None, "environment"),
        ("context_limit", None, "outcome"),
        ("rate_limit", None, "transient"),
        ("rate_limit", "user_weekly_rate_limited", "environment"),
    ],
)
def test_parse_classifies_structured_session_error(error_type, error_code, kind):
    out = _event_stream(_session_error_event(error_type, error_code, message="You have exceeded your monthly quota"))
    r = CopilotBackend()._parse(out, "copilot exited with code 1", 1)
    assert r["status"] == "failed"
    assert r["failure_kind"] == kind
    assert "You have exceeded your monthly quota" in r["text"]
    if kind == "transient":
        assert "retry_after" not in r  # structured fields carry no reset time


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (429, "transient"),
        (500, "transient"),
        (503, "transient"),
        (401, "auth"),
        (403, "environment"),
        (402, "environment"),
    ],
)
def test_parse_classifies_session_error_by_status_code(status, kind):
    out = _event_stream(_session_error_event("query", status_code=status, message="error"))
    r = CopilotBackend()._parse(out, "", 1)
    assert r["status"] == "failed" and r["failure_kind"] == kind


def test_parse_status_code_falls_through_to_text():
    out = _event_stream(_session_error_event("query", status_code=404, message="You have exceeded your monthly quota"))
    r = CopilotBackend()._parse(out, "", 1)
    assert r["failure_kind"] == "environment"


@pytest.mark.parametrize("status", ["429", True, {"code": 402}])
def test_parse_malformed_status_code_does_not_crash(status):
    out = _event_stream(_session_error_event("query", status_code=status, message="429 Too Many Requests"))
    r = CopilotBackend()._parse(out, "", 1)
    assert r["status"] == "failed" and r["failure_kind"] == "transient"


def test_parse_malformed_stream_falls_back_and_fails_readably():
    out = 'no json\n[1, 2]\n42\n{"type":"session.error"}\n{"type":"session.error","data":"quota"}\n'
    r = CopilotBackend()._parse(out, "copilot exited with code 1", 1)
    assert r["status"] == "failed"
    assert "session.error" in r["text"]
    assert r["failure_kind"] == "unknown"
    # Unknown errorType falls through to statusCode and then text.
    unknown = _event_stream(_session_error_event("mystery", status_code=429, message="x"))
    assert CopilotBackend()._parse(unknown, "", 1)["failure_kind"] == "transient"
    text_only = _event_stream(_session_error_event("mystery", message="You have exceeded your monthly quota"))
    assert CopilotBackend()._parse(text_only, "", 1)["failure_kind"] == "environment"


def test_parse_successful_recorded_stream_has_no_failure_class():
    out = (
        "\n".join(
            [
                json.dumps({"type": "session.start", "data": {"sessionId": "s1"}}),
                json.dumps({"type": "assistant.message", "data": {"content": "all good"}}),
                json.dumps({"type": "result", "exitCode": 0, "usage": {"premiumRequests": 1}}),
            ]
        )
        + "\n"
    )
    r = CopilotBackend()._parse(out, "", 0)
    assert r["status"] == "done" and r["text"] == "all good"
    assert "failure_kind" not in r
