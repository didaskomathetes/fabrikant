"""Steps: agent (backend dispatcher) — status paths + timeout diagnosis.

Regression (issue #50): an agent timeout must not just report "timeout after
1800s", but must show the last known text + the tools used, so you can see
what the session was waiting for.
"""

import json
import time

import pytest

from fabrikant import secrets
from fabrikant.runmodel import FailureKind
from fabrikant.steps import agent as agent_step
from fabrikant.steps import agent_session


@pytest.fixture(autouse=True)
def _egress_proxy_running(monkeypatch):
    """Agent mechanics tests mock the backend; the egress preflight is covered in test_egress_ensure.py."""
    monkeypatch.setattr("fabrikant.egress.ensure_running", lambda *a, **k: "running")


@pytest.fixture(autouse=True)
def _no_memory_exchange(monkeypatch):
    """These tests drive the backend mechanics (with a mocked clock); the memory exchange (ADR 0095) has its own
    tests in test_memory_run_access.py."""
    monkeypatch.setattr(agent_step, "_memory_offered", lambda ctx, step: False)


class _FakeBackend:
    """Fake AgentBackend: poll() returns a fixed status sequence (the last
    entry is repeated while the loop keeps polling). `transcript`
    returns a fixed message list (for the conversation-log test)."""

    name = "fake"

    def __init__(
        self,
        polls,
        transcript=None,
        *,
        healthy: bool = True,
        diagnosis: str | None = None,
        unhealthy: FailureKind = FailureKind.ENVIRONMENT,
    ):
        self._polls = list(polls)
        self._transcript = list(transcript or [])
        self.cancelled = False
        self._healthy, self._diagnosis, self._unhealthy = healthy, diagnosis, unhealthy

    def health(self) -> bool:
        return self._healthy

    def diagnose(self) -> str | None:
        return self._diagnosis

    def unhealthy_kind(self) -> FailureKind:
        return self._unhealthy

    def create_task(self, workdir, title, permissions=None):
        return "ses_fake"

    def send_prompt(self, sid, prompt, workdir):
        pass

    def poll(self, sid, workdir):
        if len(self._polls) > 1:
            return self._polls.pop(0)
        return self._polls[0]

    def transcript(self, sid, workdir):
        return self._transcript

    def cancel(self, sid, workdir):
        self.cancelled = True


def _run(monkeypatch, polls, timeout=1, transcript=None, emits=None):
    fake = _FakeBackend(polls, transcript=transcript)
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    # time.time() controls the loop duration: the first two calls (t0 + first
    # while check) return 0 → the loop starts; after that 1000 → immediate timeout.
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": timeout,
    }
    res = agent_step._step_agent(ctx, step, emits.append if emits is not None else lambda m: None)
    return res, fake


def test_agent_timeout_summary_includes_last_text_and_tools(monkeypatch):
    running = {
        "status": "running",
        "text": "I am working on the PR …",
        "tokens": {"input": 10, "output": 2},
        "cost": 0.0,
        "tools": ["shell", "read"],
    }
    res, fake = _run(monkeypatch, [running])
    assert res["ok"] is False
    assert "timeout" in res["summary"]
    assert "ses_fake" in res["summary"]
    # Diagnose: last text + tools are in the summary.
    assert "last text: I am working on the PR" in res["summary"]
    assert "Tools: shell, read" in res["summary"]
    assert fake.cancelled is True


def test_agent_timeout_without_text_or_tools_is_plain(monkeypatch):
    running = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}
    res, _ = _run(monkeypatch, [running])
    assert res["ok"] is False
    assert "timeout" in res["summary"]
    assert "last text" not in res["summary"]
    assert "Tools:" not in res["summary"]


def test_agent_timeout_flushes_partial_output_to_run_log(monkeypatch):
    """#427/ADR 0081: on timeout the partial buffer (stdout tail, idle/byte counts)
    is flushed into the run log instead of discarded; with 1000s idle past the
    900s window and no recent byte the timeout classifies `transient` (ADR 0035)."""
    emits: list[str] = []

    class _TimeoutCli(agent_step.OneShotCliBackend):
        name = "fakecli"

        def health(self):
            return True

        def diagnose(self):
            return None

        def send_prompt(self, sid, prompt, workdir):
            pass

        def poll(self, sid, workdir):
            return {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

        def partial_output(self, sid):
            return {
                "stdout_tail": "event before the hang",
                "stderr_tail": "",
                "idle_s": 1000.0,
                "output_bytes": 1234,
            }

    fake = _TimeoutCli()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",
        "prompt": "hello",
        "model": "m",
        "timeout": 900,
        "stale_after": 900,
    }
    res = agent_step._step_agent(ctx, step, emits.append)
    joined = "\n".join(emits)
    assert res["ok"] is False and res["failure_kind"] == "transient"
    assert "partial output 1234 bytes (idle 1000s)" in res["summary"]
    # The record (`output`) carries the partial tail *and* the liveness counts (#466);
    # no typed evidence fields (those stay with #472).
    assert res["output"].startswith("event before the hang")
    assert "partial output: 1234 bytes, idle 1000s" in res["output"]
    assert "pod_diagnostics" not in res and "idle_s" not in res and "output_bytes" not in res
    assert "agent stdout (end):" in joined and "event before the hang" in joined
    assert "agent partial output: 1234 bytes, idle 1000s at timeout" in joined


def _timeout_cli(monkeypatch, *, stale_opt_out=False):
    """Fake one-shot CLI that hangs silently; returns (emits, run-result) after forcing a timeout."""
    emits: list[str] = []

    class _SilentCli(agent_step.OneShotCliBackend):
        name = "fakecli"

        def health(self):
            return True

        def diagnose(self):
            return None

        def send_prompt(self, sid, prompt, workdir):
            pass

        def poll(self, sid, workdir):
            return {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

        def _stale_after(self):
            return None if stale_opt_out else super()._stale_after()

        def partial_output(self, sid):
            # The #427 signature: the CLI never printed a byte, then went idle.
            return {"stdout_tail": "", "stderr_tail": "", "idle_s": 1000.0, "output_bytes": 0}

    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: _SilentCli())
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",  # known name; create_backend is patched to the fake above
        "prompt": "hello",
        "model": "m",
        "timeout": 900,
        "stale_after": 900,
    }
    return agent_step._step_agent(ctx, step, emits.append), emits


def test_agent_silent_timeout_emits_zero_byte_liveness(monkeypatch):
    """A completely silent (0-byte) hang still leaves liveness evidence in log, summary
    and the record `output` — the absence of output is itself the evidence (#427) —
    and classifies `transient` (ADR 0035: no progress until the end); typed liveness
    fields stay with #472."""
    res, emits = _timeout_cli(monkeypatch)
    joined = "\n".join(emits)
    assert res["ok"] is False and res["failure_kind"] == "transient"
    assert "agent partial output: 0 bytes, idle 1000s at timeout" in joined
    assert "partial output 0 bytes (idle 1000s)" in res["summary"]
    assert "partial output: 0 bytes, idle 1000s" in res["output"]
    assert "idle_s" not in res and "output_bytes" not in res


def test_agent_claude_code_secret_that_does_not_fit_its_auth_mode_fails_before_any_session(monkeypatch):
    """It fails as environment before health or a session."""
    from fabrikant.backends.claude_code import ClaudeCodeBackend

    called = []
    monkeypatch.setattr(ClaudeCodeBackend, "health", lambda self: called.append("health") or True)
    monkeypatch.setattr(ClaudeCodeBackend, "create_task", lambda self, *a, **k: called.append("session") or "sid")
    secret = "sk-ant-oat01-direct-secret"
    emits = []
    res = agent_step._step_agent(
        {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"},
        {
            "name": "claude-direct",
            "backend": "claude_code",
            "prompt": "hello",
            "model": "sonnet",
            "password": secret,
            "auth_mode": "api_key",
            "timeout": 900,
        },
        emits.append,
    )
    assert called == []
    assert res["ok"] is False and res["failure_kind"] == FailureKind.ENVIRONMENT.value
    assert "claude-direct" in res["summary"] and "auth_mode" in res["summary"]
    assert secret not in res["summary"] and secret not in "\n".join(emits)


def test_agent_silent_timeout_respects_staleness_opt_out(monkeypatch):
    """A backend that opts out of staleness in `poll` (`_stale_after() is None`, step
    `stale_after: 0`) is not restarted early, but at the step timeout its byte evidence
    still classifies per ADR 0035 — silent the whole run is `transient`, and the
    liveness is flushed to the run log (ADR 0081)."""
    res, emits = _timeout_cli(monkeypatch, stale_opt_out=True)
    assert res["ok"] is False and res["failure_kind"] == "transient"
    assert "agent partial output: 0 bytes, idle 1000s at timeout" in "\n".join(emits)
    assert "partial output 0 bytes (idle 1000s)" in res["summary"]


def test_agent_step_stale_after_zero_reaches_backend(monkeypatch):
    """ADR 0081: a step's `stale_after: 0` is the explicit staleness opt-out and must
    reach the backend as 0 — not fall back to the env/default (900) as falsy."""
    seen: dict = {}
    fake = _FakeBackend([{"status": "done", "text": "ok", "tokens": {}, "cost": 0, "tools": []}])

    def _create(backend_name, step, endpoint, model, stale_after):
        seen["stale_after"] = stale_after
        return fake

    monkeypatch.setattr(agent_step, "create_backend", _create)
    monkeypatch.delenv("FABRIKANT_AGENT_STALE_AFTER", raising=False)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",
        "prompt": "hello",
        "model": "m",
        "timeout": 900,
        "stale_after": 0,
    }
    res = agent_step._step_agent(ctx, step, lambda m: None)
    assert seen["stale_after"] == 0
    assert res["ok"] is True


@pytest.mark.parametrize(("floor", "expected"), [(0, "transient"), (1800, "outcome")])
def test_agent_timeout_classification_uses_the_floored_window(monkeypatch, floor, expected):
    """A session that printed and then was silent for 1000 s hung by the step's 900 s window, but not
    for a backend whose silent-tool floor still allows that silence."""

    class _SilentCli(agent_step.OneShotCliBackend):
        name = "fakecli"
        _stale_after_min = floor

        def health(self):
            return True

        def diagnose(self):
            return None

        def send_prompt(self, sid, prompt, workdir):
            pass

        def poll(self, sid, workdir):
            return {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

        def partial_output(self, sid):
            return {"stdout_tail": "tick", "stderr_tail": "", "idle_s": 1000.0, "output_bytes": 4}

    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: _SilentCli())
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1200.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {"name": "agent", "backend": "claude_code", "prompt": "hello", "model": "m", "timeout": 1100}
    res = agent_step._step_agent(ctx, step, lambda m: None)
    assert res["failure_kind"] == expected


def test_agent_timeout_still_printing_is_outcome(monkeypatch):
    """ADR 0035/0081: bytes still flowing at the timeout means the agent was working —
    `outcome` (does not fit the time budget), not `transient`/`unknown`."""
    emits: list[str] = []

    class _WorkingCli(agent_step.OneShotCliBackend):
        name = "fakecli"

        def health(self):
            return True

        def diagnose(self):
            return None

        def send_prompt(self, sid, prompt, workdir):
            pass

        def poll(self, sid, workdir):
            return {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

        def partial_output(self, sid):
            return {"stdout_tail": "tick", "stderr_tail": "", "idle_s": 1.0, "output_bytes": 9999}

    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: _WorkingCli())
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",
        "prompt": "hello",
        "model": "m",
        "timeout": 900,
        "stale_after": 900,
    }
    res = agent_step._step_agent(ctx, step, emits.append)
    assert res["ok"] is False and res["failure_kind"] == "outcome"


def test_agent_timeout_stale_after_zero_observable_still_working_is_outcome(monkeypatch):
    """ADR 0035 no. 2: `stale_after: 0` (staleness opt-out) must not reach
    `_Progress.timeout_kind` verbatim for an observable backend — `min(0, elapsed) == 0`
    would classify every timeout `transient`, even one that progressed right up to it.
    The window falls back to the whole run instead."""
    running = {"status": "running", "text": "I am working", "tokens": {}, "cost": 0.0, "tools": ["shell"]}
    fake = _FakeBackend([running])  # observable: NOT a OneShotCliBackend
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": 900,
        "stale_after": 0,
    }
    res = agent_step._step_agent(ctx, step, lambda m: None)
    assert res["ok"] is False and res["failure_kind"] == "outcome"


def test_agent_timeout_flushes_execution_diagnostics(monkeypatch):
    """Pod diagnostics captured before the discard (OOMKilled/restart/log, ADR 0081)
    reach the run log *and* the record `output` on timeout (#466); no typed field (#472)."""
    emits: list[str] = []

    class _DiagCli(agent_step.OneShotCliBackend):
        name = "fakecli"

        def health(self):
            return True

        def diagnose(self):
            return None

        def send_prompt(self, sid, prompt, workdir):
            pass

        def poll(self, sid, workdir):
            return {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

        def partial_output(self, sid):
            return {
                "stdout_tail": "",
                "stderr_tail": "",
                "idle_s": 1000.0,
                "output_bytes": 0,
                "execution_diagnostics": "fab-exec-x:\nphase=Failed\nsandbox: restartCount=1; state.terminated reason=OOMKilled exitCode=137",
            }

    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: _DiagCli())
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",
        "prompt": "hello",
        "model": "m",
        "timeout": 900,
        "stale_after": 900,
    }
    res = agent_step._step_agent(ctx, step, emits.append)
    joined = "\n".join(emits)
    assert res["ok"] is False and res["failure_kind"] == "transient"
    assert "agent execution diagnostics:" in joined
    assert "OOMKilled" in joined and "restartCount=1" in joined
    # … and the record itself can say the pod was OOMKilled/restarted, without the log.
    assert "execution_diagnostics" not in res and "OOMKilled" in res["output"] and "restartCount=1" in res["output"]
    assert "partial output: 0 bytes, idle 1000s" in res["output"]


def test_agent_done_returns_output_and_usage(monkeypatch):
    done = {
        "status": "done",
        "text": "done",
        "tokens": {"input": 5, "output": 3},
        "cost": 0.01,
        "tools": ["bash"],
    }
    res, _ = _run(monkeypatch, [done])
    assert res["ok"] is True
    assert res["output"] == "done"
    assert res["agent_session"] == "ses_fake"
    assert res["usage"]["total_tokens"] == 8
    assert res["usage"]["cost_usd"] == 0.01


def test_agent_done_with_github_auth_failure_fails_as_environment(monkeypatch):
    """A clean session exit is not a pass when its final answer reports a GitHub auth failure (#534)."""
    done = {
        "status": "done",
        "text": (
            "Blocked — push and replies not posted: the sandbox GitHub token expired during the run "
            "(401 Bad credentials, exp passed; no refresh material in the sandbox)."
        ),
        "tokens": {"input": 5, "output": 3},
        "cost": 0,
        "tools": [],
    }
    res, _ = _run(monkeypatch, [done])
    assert res["ok"] is False
    assert res["failure_kind"] == FailureKind.ENVIRONMENT
    assert "authentication failure" in res["summary"]
    assert "401 Bad credentials" in res["output"]
    assert res["usage"]["total_tokens"] == 8


_GH_LOGIN_MESSAGE = "To get started with GitHub CLI, please run:  gh auth login"


@pytest.mark.parametrize(
    "call",
    [
        {
            "tool": "bash",
            "input": {"command": "timeout 15 gh issue view 1077 2>&1 | head -100"},
            "status": "completed",
            "exit_code": 0,
            "output_tail": _GH_LOGIN_MESSAGE,
        },
        {
            "tool": "bash",
            "input": {"command": "gh issue view 1077"},
            "status": "error",
            "exit_code": 1,
            "output_tail": _GH_LOGIN_MESSAGE,
        },
    ],
)
def test_agent_done_sandbox_without_identity_ignores_github_login_attempt(monkeypatch, call):
    """#1082: a sandbox without a GitHub credential notes an unimportant gh call and lets the run go on."""
    from fabrikant import sandbox

    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: True)
    done = {
        "status": "done",
        "text": "Completed the task.",
        "tokens": {},
        "cost": 0,
        "tools": ["bash"],
        "tool_calls": [call],
    }
    emits: list[str] = []
    res, _ = _run(monkeypatch, [done], emits=emits)
    assert res["ok"] is True
    from fabrikant.i18n import t

    prefix = t("steps.agent.agent_tried_github_without_login", sid="ses_fake", text="").rstrip()
    assert any(prefix in line and _GH_LOGIN_MESSAGE in line for line in emits)


@pytest.mark.parametrize("runtime", ["docker", "kubernetes"])
def test_agent_done_sandbox_without_identity_login_ignored_on_each_runtime(monkeypatch, runtime):
    """#1082: both sandbox runtimes use the same rule for a finished session without an identity."""
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", runtime)
    done = {
        "status": "done",
        "text": "Completed the task.",
        "tokens": {},
        "cost": 0,
        "tools": ["bash"],
        "tool_calls": [
            {
                "tool": "bash",
                "input": {"command": "gh issue view 1077"},
                "status": "error",
                "exit_code": 1,
                "output_tail": _GH_LOGIN_MESSAGE,
            }
        ],
    }
    emits: list[str] = []
    res, _ = _run(monkeypatch, [done], emits=emits)
    assert res["ok"] is True
    assert any("ses_fake" in line and _GH_LOGIN_MESSAGE in line for line in emits)


def test_agent_done_sandbox_without_identity_ignores_github_login_in_final_answer(monkeypatch):
    """#1082: the same applies when the final answer itself mentions the blocked push or reply."""
    from fabrikant import sandbox

    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: True)
    done = {
        "status": "done",
        "text": "Blocked — push failed: 401 Unauthorized",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    emits: list[str] = []
    res, _ = _run(monkeypatch, [done], emits=emits)
    assert res["ok"] is True
    from fabrikant.i18n import t

    prefix = t("steps.agent.agent_tried_github_without_login", sid="ses_fake", text="").rstrip()
    assert any(prefix in line and done["text"] in line for line in emits)


def test_agent_done_mentions_auth_words_in_normal_prose_still_passes(monkeypatch):
    done = {
        "status": "done",
        "text": "Updated the expired-token refresh test; no GitHub errors remain.",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    res, _ = _run(monkeypatch, [done])
    assert res["ok"] is True


@pytest.mark.parametrize(
    "text",
    [
        "Fixed the 401 Unauthorized handler.",
        "handled the case where the token expired in the test fixture",
    ],
)
def test_agent_done_auth_words_in_normal_prose_variants_still_pass(monkeypatch, text):
    done = {"status": "done", "text": text, "tokens": {}, "cost": 0, "tools": []}
    res, _ = _run(monkeypatch, [done])
    assert res["ok"] is True


def test_agent_done_tool_call_auth_failure_with_neutral_summary_fails(monkeypatch):
    """A tool call rejected with 401 is not a pass even when the final summary looks clean (#534)."""
    done = {
        "status": "done",
        "text": "Completed the task.",
        "tokens": {"input": 5, "output": 3},
        "cost": 0,
        "tools": ["bash"],
        "tool_calls": [
            {
                "tool": "bash",
                "status": "completed",
                "exit_code": 0,
                "output_tail": "fatal: remote: 401 Unauthorized",
            }
        ],
    }
    res, _ = _run(monkeypatch, [done])
    assert res["ok"] is False
    assert res["failure_kind"] == FailureKind.ENVIRONMENT
    assert "authentication failure" in res["summary"]
    assert "401 Unauthorized" in res["output"]


_AUTH_ERROR_LINE = "remote: token expired"


@pytest.mark.parametrize(
    "call",
    [
        {"tool": "Read", "status": "completed", "output_tail": _AUTH_ERROR_LINE},
        {"tool": "Edit", "status": "error", "output_tail": _AUTH_ERROR_LINE},
        {
            "tool": "bash",
            "input": {"command": "grep -rn expired tests"},
            "exit_code": 0,
            "output_tail": _AUTH_ERROR_LINE,
        },
        {"tool": "bash", "input": {"command": "pytest -q"}, "exit_code": 1, "output_tail": "401 Unauthorized"},
        {
            "tool": "bash",
            "input": {"command": "gh pr diff 1"},
            "status": "completed",
            "output_tail": '+ "token expired"',
        },
        {"tool": "bash", "input": {"command": "git push"}, "status": "completed", "output": _AUTH_ERROR_LINE},
        {"tool": "bash", "state": {"status": "completed", "input": {"command": "cat f"}, "output": _AUTH_ERROR_LINE}},
    ],
)
def test_tool_output_that_only_quotes_an_auth_failure_is_no_evidence(call):
    """Reading, searching or testing auth code must not turn a clean session into an auth failure (#534)."""
    assert agent_step._tool_call_auth_evidence(call) == ""


@pytest.mark.parametrize(
    "call",
    [
        {
            "tool": "bash",
            "input": {"command": "git push | tail"},
            "status": "completed",
            "output_tail": _AUTH_ERROR_LINE,
        },
        {"tool": "bash", "input": {"command": "python -m fabrikant.push"}, "exit_code": 1, "error": _AUTH_ERROR_LINE},
        {"tool": "bash", "input": {"command": "cat <<EOF…"}, "status": "completed", "output_tail": _AUTH_ERROR_LINE},
        {"tool": "mcp__github__add_comment", "status": "error", "output_tail": "401 Bad credentials"},
        {"tool": "bash", "state": {"status": "error", "input": {"command": "gh pr view"}, "error": _AUTH_ERROR_LINE}},
    ],
)
def test_rejected_github_call_is_auth_evidence(call):
    assert agent_step._tool_call_auth_evidence(call)


def test_agent_done_reading_auth_code_still_passes(monkeypatch):
    """The transcript of a session that read `failures.py` carries the raw file content (#534)."""
    done = {"status": "done", "text": "Done.", "tokens": {}, "cost": 0, "tools": ["read"]}
    state = {"status": "completed", "input": {"filePath": "failures.py"}, "output": 'r"bad credentials|token expired"'}
    res, _ = _run(monkeypatch, [done], transcript=[{"parts": [{"type": "tool", "tool": "read", "state": state}]}])
    assert res["ok"] is True


def test_agent_done_auth_failure_redacts_the_final_text(monkeypatch):
    secret = "ghp_" + "a" * 36
    monkeypatch.setattr("fabrikant.secrets._runtime_secrets", [secret])
    done = {
        "status": "done",
        "text": f"Push failed: 401 Unauthorized for {secret}",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    res, _ = _run(monkeypatch, [done])
    assert res["ok"] is False
    assert secret not in res["output"] and secret not in res["summary"]


def test_agent_done_transcript_tool_auth_failure_fails(monkeypatch):
    done = {"status": "done", "text": "Done.", "tokens": {}, "cost": 0, "tools": []}
    transcript = [{"parts": [{"type": "tool", "state": {"status": "error", "output": "remote: token expired"}}]}]
    res, _ = _run(monkeypatch, [done], transcript=transcript)
    assert res["ok"] is False
    assert res["failure_kind"] == FailureKind.ENVIRONMENT
    assert "token expired" in res["output"]


def test_agent_done_stderr_auth_failure_fails(monkeypatch):
    done = {
        "status": "done",
        "text": "Done.",
        "stderr_tail": "fatal: remote: 401 Unauthorized",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    res, _ = _run(monkeypatch, [done])
    assert res["ok"] is False
    assert res["failure_kind"] == FailureKind.ENVIRONMENT
    assert "401 Unauthorized" in res["output"]


def test_agent_done_sandbox_with_identity_still_fails_on_github_login_attempt(monkeypatch):
    """#1082: a sandboxed step with `github_identity` still fails as transient when its token is rejected."""
    from fabrikant import sandbox

    _set_identity_token(monkeypatch)
    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: True)
    done = {
        "status": "done",
        "text": "Completed the task.",
        "tokens": {},
        "cost": 0,
        "tools": ["bash"],
        "tool_calls": [
            {
                "tool": "bash",
                "input": {"command": "gh issue view 1077"},
                "status": "error",
                "exit_code": 1,
                "output_tail": _GH_LOGIN_MESSAGE,
            }
        ],
    }
    res, fake, _ = _run_retry(monkeypatch, _OneShotRetryFake([[done]]), _identity_retry_step() | {"retries": 0})
    assert res["ok"] is False and res["failure_kind"] == FailureKind.TRANSIENT
    assert fake.attempt == 1


def test_agent_done_without_sandbox_still_fails_on_github_login_attempt(monkeypatch):
    """#1082: on the host the agent can use the host login, so the same transcript still fails."""
    from fabrikant import sandbox

    _set_identity_token(monkeypatch)
    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: False)
    done = {
        "status": "done",
        "text": "Completed the task.",
        "tokens": {},
        "cost": 0,
        "tools": ["bash"],
        "tool_calls": [
            {
                "tool": "bash",
                "input": {"command": "timeout 15 gh issue view 1077 2>&1 | head -100"},
                "status": "completed",
                "exit_code": 0,
                "output_tail": _GH_LOGIN_MESSAGE,
            }
        ],
    }
    res, _ = _run(monkeypatch, [done])
    assert res["ok"] is False
    assert res["failure_kind"] == FailureKind.ENVIRONMENT


def test_agent_failed_sandbox_without_identity_keeps_auth_classification(monkeypatch):
    """#1082: the sandbox relaxation covers finished sessions only; a failed session keeps its class."""
    from fabrikant import sandbox

    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: True)
    failed = {
        "status": "failed",
        "text": "LLM 500",
        "tokens": {},
        "cost": 0,
        "tools": ["bash"],
        "tool_calls": [
            {
                "tool": "bash",
                "input": {"command": "gh issue view 1077"},
                "status": "error",
                "exit_code": 1,
                "output_tail": _GH_LOGIN_MESSAGE,
            }
        ],
    }
    res, _ = _run(monkeypatch, [failed])
    assert res["ok"] is False
    assert res["failure_kind"] == FailureKind.ENVIRONMENT


def test_agent_failed_returns_error_text(monkeypatch):
    failed = {"status": "failed", "text": "LLM 500", "tokens": {}, "cost": 0, "tools": []}
    res, fake = _run(monkeypatch, [failed])
    assert res["ok"] is False
    assert "LLM 500" in res["summary"]
    assert fake.cancelled is True


def test_agent_summary_shows_model_calls_and_logs_step_finishes(monkeypatch):
    """Model calls next to the tokens (the summed prompt tokens double-count the cache), and per
    model call a `step_finish` event with its context tokens in the session log."""
    done = {
        "status": "done",
        "text": "done",
        "tokens": {"input": 900, "output": 3},
        "cost": 0.0,
        "tools": [],
        "model_calls": 2,
        "step_finishes": [{"tokens": {"input": 100, "output": 1}}, {"tokens": {"input": 800, "cache_read": 790}}],
    }
    fake = _FakeBackend([done])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    events: list[tuple] = []

    class _Log:
        def event(self, kind, **data):
            events.append((kind, data))

    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd", "log": _Log()}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 1,
    }
    res = agent_step._step_agent(ctx, step, lambda m: None)
    assert res["ok"] is True
    assert "2 model calls" in res["summary"]
    finishes = [d for k, d in events if k == "step_finish"]
    assert [f["call"] for f in finishes] == [1, 2]
    assert finishes[0]["tokens"] == {"input": 100, "output": 1}
    assert finishes[1]["tokens"] == {"input": 800, "cache_read": 790}


# ---------------------------------------------------------------- Health gate
def _run_unhealthy(monkeypatch, diagnose):
    fake = _FakeBackend(
        [{"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}],
        healthy=False,
        diagnosis=diagnose,
        unhealthy=FailureKind.TRANSIENT,
    )
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 10,
    }
    return agent_step._step_agent(ctx, step, lambda m: None)


def test_agent_health_gate_reports_backend_diagnose(monkeypatch):
    # Regression (port mismatch 2026-10-18): an unhealthy backend must name the cause
    # (diagnose()), not just "unhealthy: <endpoint>".
    res = _run_unhealthy(monkeypatch, "opencode serve unreachable: http://e (default port 4096)")
    assert res["ok"] is False
    assert res["summary"] == "opencode serve unreachable: http://e (default port 4096)"


def test_agent_health_gate_fallback_without_diagnose(monkeypatch):
    res = _run_unhealthy(monkeypatch, None)
    assert res["ok"] is False
    assert res["summary"] == "opencode unhealthy: http://e"


# ---------------------------------------------------------------- Retry (transient errors)
class _RetryFakeBackend:
    """Fake backend for retry tests: `create_task` counts the attempts, `poll`
    returns the next status sequence from `sequences` per attempt."""

    def __init__(self, sequences):
        self._sequences = [list(s) for s in sequences]
        self.attempt = 0
        self.cancelled = 0

    def health(self):
        return True

    def diagnose(self):
        return None

    def create_task(self, workdir, title, permissions=None):
        self.attempt += 1
        return f"ses_{self.attempt}"

    def send_prompt(self, sid, prompt, workdir):
        pass

    def poll(self, sid, workdir):
        seq = self._sequences[self.attempt - 1]
        if len(seq) > 1:
            return seq.pop(0)
        return seq[0]

    def transcript(self, sid, workdir):
        return []

    def cancel(self, sid, workdir):
        self.cancelled += 1


class _OneShotRetryFake(agent_step.OneShotCliBackend):
    """One-shot CLI fake with per-attempt poll sequences (for identity env refresh tests)."""

    name = "fakecli"

    def __init__(self, sequences, on_poll=None):
        super().__init__()
        self._sequences = [list(s) for s in sequences]
        self.attempt = 0
        self.cancelled = 0
        self.on_poll = on_poll
        self.env_at_prompt: list[dict[str, str]] = []
        self.prompts: list[str] = []

    def health(self):
        return True

    def diagnose(self):
        return None

    def create_task(self, workdir, title, permissions=None):
        self.attempt += 1
        return f"ses_{self.attempt}"

    def send_prompt(self, sid, prompt, workdir):
        self.env_at_prompt.append(dict(self.extra_env))
        self.prompts.append(prompt)

    def poll(self, sid, workdir):
        if self.on_poll:
            self.on_poll(self.attempt)
        seq = self._sequences[self.attempt - 1]
        if len(seq) > 1:
            return seq.pop(0)
        return seq[0]

    def transcript(self, sid, workdir):
        return []

    def cancel(self, sid, workdir):
        self.cancelled += 1

    def partial_output(self, sid):
        return {}


def _run_retry(monkeypatch, fake, step_extra=None, workdir="/tmp/wd"):
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent_step.time, "time", lambda: 0.0)  # no timeout
    ctx = {"project": "p", "run_id": "r1", "workdir": workdir}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 100,
    }
    step.update(step_extra or {})
    emits: list[str] = []
    res = agent_step._step_agent(ctx, step, emits.append)
    return res, fake, emits


def test_agent_retries_transient_failure_then_succeeds(monkeypatch):
    """Transient error (retryable) → the session is restarted, the 2nd attempt
    succeeds → the run passes (instead of killing the run at the first API outage)."""
    failed = {"status": "failed", "retryable": True, "text": "API outage", "tokens": {}, "cost": 0, "tools": []}
    done = {"status": "done", "text": "done", "tokens": {"input": 5, "output": 3}, "cost": 0.0, "tools": []}
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [done]]))
    assert res["ok"] is True
    assert res["output"] == "done"
    assert fake.attempt == 2  # 2 attempts
    assert "Retry" in "\n".join(emits)


def test_agent_deadline_spans_all_attempts(monkeypatch):
    """A stale first attempt and a hung retry share one step deadline: the step does not start
    another full timeout for the second attempt."""
    clock = {"t": 0.0}
    stale = {
        "status": "failed",
        "retryable": True,
        "stale": True,
        "text": "hang inactive",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    running = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

    class _StaleThenHung(_RetryFakeBackend):
        def __init__(self):
            super().__init__([[stale], [running]])

        def poll(self, sid, workdir):
            if self.attempt == 1:
                clock["t"] = 20.0
            return super().poll(sid, workdir)

    fake = _StaleThenHung()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "time", lambda: clock["t"])

    def _wait(delay, **_kwargs):
        clock["t"] += delay

    monkeypatch.setattr(agent_step.cancellation, "wait", _wait)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 100,
        "retries": 2,
    }
    res = agent_step._step_agent(ctx, step, lambda _m: None)
    assert res["ok"] is False and res["status"] == "timeout"
    assert fake.attempt == 2  # stale first attempt + one hung retry, no third attempt
    assert clock["t"] <= 100.0
    assert res["failure_kind"] == "transient"


def test_agent_hung_retry_with_early_progress_stays_transient(monkeypatch):
    """A retry whose budget is shorter than the stale window keeps the previous transient class when
    it only printed once at startup and then hung (#384)."""
    clock = {"t": 0.0}
    stale = {
        "status": "failed",
        "retryable": True,
        "stale": True,
        "text": "hang inactive",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    started = {"value": False}
    running = {"status": "running", "text": "startup line", "tokens": {}, "cost": 0, "tools": []}

    class _StaleThenEarlyPrint(_RetryFakeBackend):
        def __init__(self):
            super().__init__([[stale], [running]])

        def poll(self, sid, workdir):
            if self.attempt == 1:
                clock["t"] = 20.0
            elif not started["value"]:
                started["value"] = True
                clock["t"] += 10.0
            return super().poll(sid, workdir)

    fake = _StaleThenEarlyPrint()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "time", lambda: clock["t"])

    def _wait(delay, **_kwargs):
        clock["t"] += delay

    monkeypatch.setattr(agent_step.cancellation, "wait", _wait)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 100,
        "retries": 2,
    }
    res = agent_step._step_agent(ctx, step, lambda _m: None)
    assert res["ok"] is False and res["status"] == "timeout"
    assert fake.attempt == 2
    assert res["failure_kind"] == "transient"
    assert clock["t"] <= 100.0


def test_agent_deadline_expired_does_not_start_retry(monkeypatch):
    """Once the step deadline is used up by an attempt, no further session is created."""
    clock = {"t": 0.0}
    stale = {
        "status": "failed",
        "retryable": True,
        "stale": True,
        "text": "hang inactive",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    done = {"status": "done", "text": "unexpected retry", "tokens": {}, "cost": 0, "tools": []}

    class _StaleAtDeadline(_RetryFakeBackend):
        def __init__(self):
            super().__init__([[stale], [done]])

        def poll(self, sid, workdir):
            clock["t"] = 10.0
            return super().poll(sid, workdir)

    fake = _StaleAtDeadline()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "time", lambda: clock["t"])
    monkeypatch.setattr(agent_step.cancellation, "wait", lambda delay, **_kwargs: None)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 10,
        "retries": 2,
    }
    res = agent_step._step_agent(ctx, step, lambda _m: None)
    assert res["ok"] is False and "status" not in res
    assert res["failure_kind"] == "transient"
    assert "agent session failed" in res["summary"]
    assert fake.attempt == 1
    assert clock["t"] <= 10.0


def test_agent_await_attempt_keeps_required_step_deadline(monkeypatch):
    """The step deadline is set once by the run; polling past it does not replace it with a fresh budget."""
    running = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}
    fake = _RetryFakeBackend([[running]])
    fake.attempt = 1
    run = _agent_run({"workdir": "/tmp/wd"})
    run.be = fake  # pyright: ignore[reportAttributeAccessIssue]
    run.deadline = 10.0
    attempt = agent_step._AgentAttempt(
        0, "ses_1", 2.0, agent_step._ToolCallCounter("fake", "m"), agent_step._Progress(started=2.0)
    )
    monkeypatch.setattr(agent_step.time, "time", lambda: 11.0)
    assert agent_step._await_attempt(run, attempt) is False
    assert run.deadline == 10.0


def test_agent_run_attempt_after_deadline_does_not_create_a_session(monkeypatch):
    """A retry call past the shared deadline returns the previous attempt's own failure, not a timeout."""
    fake = _RetryFakeBackend([[{"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}]])
    fake.create_task = lambda *a, **k: pytest.fail("no session after the step deadline")
    run = _agent_run({"workdir": "/tmp/wd"})
    run.be = fake  # pyright: ignore[reportAttributeAccessIssue]
    run.deadline = 5.0
    run.last_attempt = _cancel_attempt()
    monkeypatch.setattr(agent_step.time, "time", lambda: 5.0)
    res = agent_step._run_agent_attempt(run, 1)
    assert res is not None and res["ok"] is False
    assert "status" not in res and res["failure_kind"] == "transient"
    assert "agent session failed" in res["summary"]


@pytest.mark.parametrize("at_deadline", [False, True])
def test_agent_done_auth_retry_stops_at_deadline(monkeypatch, at_deadline):
    """A done session with a blocked GitHub deliverable past the deadline ends as its own auth failure."""
    clock = {"t": 5.0 if at_deadline else 0.0}
    monkeypatch.setattr(agent_step.time, "time", lambda: clock["t"])
    waits: list[float] = []

    def _wait(delay):
        waits.append(delay)
        clock["t"] = 5.0

    last = {
        "status": "done",
        "text": "Blocked — push failed: 401 Unauthorized",
        "tokens": {"input": 3, "output": 1},
        "cost": 0.25,
        "tools": [],
    }
    result, carry = agent_step._finish_done_agent_session(
        "ses_1",
        lambda _m: None,
        None,
        "agent",
        last,
        [],
        0.0,
        "fake",
        "m",
        {"carry": 1},
        agent_step.Billing.UNKNOWN,
        "dev",
        0,
        2,
        _wait,
        deadline=5.0,
    )
    assert result is not None and result["ok"] is False
    assert result["failure_kind"] == "transient"
    assert result["summary"].startswith("agent session reported a GitHub authentication failure:")
    assert result["usage"]["model"] == "m"
    assert carry == {"carry": 1} and waits == []


def test_agent_done_auth_failure_past_deadline_ends_as_its_own_transient_failure(monkeypatch):
    """Point 1: a done session blocked on GitHub auth past the deadline is a transient auth failure,
    not a timeout with class outcome; its usage is kept."""
    _set_identity_token(monkeypatch)
    done = {
        "status": "done",
        "text": "Blocked — push failed: 401 Unauthorized",
        "tokens": {"input": 4, "output": 1},
        "cost": 0.4,
        "tools": [],
    }
    fake = _OneShotRetryFake([[done]])
    res, _, _ = _run_retry(monkeypatch, fake, _identity_retry_step() | {"timeout": 1, "retries": 2})
    assert res["ok"] is False and "status" not in res
    assert res["failure_kind"] == "transient"
    assert res["summary"].startswith("agent session reported a GitHub authentication failure:")
    assert res["usage"]["total_tokens"] == 5 and res["usage"]["cost_usd"] == pytest.approx(0.4)
    assert fake.attempt == 1


def test_agent_failed_auth_past_deadline_keeps_identity_transient_class(monkeypatch):
    """Point 2: a failed session's auth classification must include the identity (transient), not be
    reclassified without it as environment when the deadline leaves no retry."""
    _set_identity_token(monkeypatch)
    failed = {
        "status": "failed",
        "text": "401 Bad credentials",
        "tokens": {"input": 6, "output": 2},
        "cost": 0.1,
        "tools": [],
    }
    fake = _OneShotRetryFake([[failed]])
    res, _, _ = _run_retry(monkeypatch, fake, _identity_retry_step() | {"timeout": 1, "retries": 2})
    assert res["ok"] is False and "status" not in res
    assert res["failure_kind"] == "transient"
    assert "401 Bad credentials" in res["summary"]
    assert res["usage"]["total_tokens"] == 8 and res["usage"]["cost_usd"] == pytest.approx(0.1)
    assert fake.attempt == 1


@pytest.mark.parametrize(("deadline", "expected"), [(65.0, 5), (64.9, None)])
def test_agent_retry_backoff_requires_minimum_useful_budget(monkeypatch, deadline, expected):
    """A retry needs enough budget left after the backoff to be useful (#384)."""
    monkeypatch.setattr(agent_step.time, "time", lambda: 0.0)
    assert agent_step._retry_backoff_s(0, 2, deadline) == expected


def test_agent_stale_failure_near_deadline_salvages_instead_of_tiny_retry(monkeypatch):
    """A retry whose remaining budget is below the minimum is not started; the stale session is
    salvaged instead of cancelled and discarded for a useless short retry (#384)."""
    clock = {"t": 0.0}

    class _StaleNearDeadline(_RetryFakeBackend):
        def __init__(self):
            super().__init__(
                [
                    [
                        {
                            "status": "failed",
                            "retryable": True,
                            "stale": True,
                            "text": "hang inactive",
                            "tokens": {},
                            "cost": 0,
                            "tools": [],
                        }
                    ]
                ]
            )
            self.salvaged = 0

        def poll(self, sid, workdir):
            clock["t"] = 40.0  # backoff fits before deadline 100, but only 60s budget would remain
            return super().poll(sid, workdir)

        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            self.salvaged += 1
            return "sandbox: work exported"

    fake = _StaleNearDeadline()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "time", lambda: clock["t"])
    monkeypatch.setattr(agent_step.cancellation, "wait", lambda delay, **_k: clock.__setitem__("t", clock["t"] + delay))
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 100,
        "retries": 2,
    }
    res = agent_step._step_agent(ctx, step, lambda _m: None)
    assert res["ok"] is False and "status" not in res
    assert fake.attempt == 1 and fake.salvaged == 1 and fake.cancelled == 0


def test_agent_stale_failure_past_deadline_salvages_without_cancelling(monkeypatch):
    """Point 3: when no retry fits the deadline, a stale sandbox session is salvaged, not cancelled,
    and the step ends as its own failure with usage once."""

    class _StaleSalvage(_RetryFakeBackend):
        def __init__(self):
            super().__init__(
                [
                    [
                        {
                            "status": "failed",
                            "retryable": True,
                            "stale": True,
                            "text": "hang inactive",
                            "tokens": {"input": 4, "output": 2},
                            "cost": 0.1,
                            "tools": [],
                        }
                    ]
                ]
            )
            self.salvaged = 0

        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            self.salvaged += 1
            return "sandbox: work exported"

    fake = _StaleSalvage()
    res, _, emits = _run_retry(monkeypatch, fake, {"timeout": 1, "retries": 2})
    assert res["ok"] is False and "status" not in res
    assert res["failure_kind"] == "transient"
    assert "agent session failed: hang inactive" in res["summary"]
    assert res["usage"]["total_tokens"] == 6 and res["usage"]["cost_usd"] == pytest.approx(0.1)
    assert fake.salvaged == 1 and fake.cancelled == 0
    assert any("work exported" in line for line in emits)


def test_agent_await_attempt_polls_once_more_at_deadline(monkeypatch):
    """Point 4: a session that finished at the deadline is seen by the last poll, not reported as timeout."""
    clock = {"t": 0.0}
    running = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}
    done = {
        "status": "done",
        "text": "finished at deadline",
        "tokens": {"input": 5, "output": 2},
        "cost": 0.2,
        "tools": [],
    }
    fake = _RetryFakeBackend([[running, done]])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "time", lambda: clock["t"])
    monkeypatch.setattr(agent_step.cancellation, "wait", lambda delay, **_k: clock.__setitem__("t", 10.0))
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 10,
        "retries": 0,
    }
    res = agent_step._step_agent(ctx, step, lambda _m: None)
    assert res["ok"] is True and res["agent_session"] == "ses_1"
    assert res["output"] == "finished at deadline"
    assert res["usage"]["total_tokens"] == 7 and res["usage"]["cost_usd"] == pytest.approx(0.2)
    assert fake.attempt == 1


def test_agent_deadline_passes_before_retry_start_counts_usage_once(monkeypatch):
    """Point 5: when the deadline expires just before the retry session starts, the previous attempt's
    usage is counted once and its own failure result is returned."""
    clock = {"t": 0.0}
    failed = {
        "status": "failed",
        "retryable": True,
        "text": "API outage",
        "tokens": {"input": 10, "output": 2},
        "cost": 0.2,
        "tools": [],
    }
    done = {"status": "done", "text": "unexpected", "tokens": {}, "cost": 0, "tools": []}
    fake = _RetryFakeBackend([[failed], [done]])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "time", lambda: clock["t"])
    monkeypatch.setattr(agent_step.cancellation, "wait", lambda delay, **_k: clock.__setitem__("t", 10.0))
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 10,
        "retries": 2,
    }
    res = agent_step._step_agent(ctx, step, lambda _m: None)
    assert res["ok"] is False and "status" not in res
    assert res["failure_kind"] == "transient"
    assert "API outage" in res["summary"]
    assert res["usage"]["total_tokens"] == 12 and res["usage"]["cost_usd"] == pytest.approx(0.2)
    assert fake.attempt == 1


def test_agent_retry_token_check_uses_remaining_deadline(monkeypatch):
    """Point 6: the token preflight of a retry measures only the remaining step deadline."""
    _set_identity_token(monkeypatch)
    clock = {"t": 0.0}
    asked: list[int] = []

    def _token_check(role, timeout, emit):
        asked.append(timeout)
        return None

    monkeypatch.setattr(agent_session, "_sandbox_github_token_error", _token_check)
    failed = {
        "status": "failed",
        "retryable": True,
        "text": "API outage",
        "tokens": {"input": 2, "output": 1},
        "cost": 0.1,
    }
    done = {"status": "done", "text": "done", "tokens": {"input": 3, "output": 1}, "cost": 0.2, "tools": []}
    fake = _OneShotRetryFake([[failed], [done]])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "time", lambda: clock["t"])
    monkeypatch.setattr(agent_step.cancellation, "wait", lambda delay, **_k: clock.__setitem__("t", 40.0))
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = _identity_retry_step() | {"timeout": 100, "retries": 2}
    res = agent_step._step_agent(ctx, step, lambda _m: None)
    assert res["ok"] is True and res["output"] == "done"
    assert res["usage"]["total_tokens"] == 7 and res["usage"]["cost_usd"] == pytest.approx(0.3)
    assert asked == [100, 60]
    assert fake.attempt == 2


def test_agent_stale_retry_flushes_evidence_before_restart(monkeypatch):
    """#427: a stale session the retry heals still leaves its partial output and
    liveness line in the run log — the retry branch must not drop what `poll` collected."""
    failed = {
        "status": "failed",
        "retryable": True,
        "text": "hang inactive",
        "stdout_tail": "last event before the stall",
        "stderr_tail": "",
        "idle_s": 901.0,
        "output_bytes": 0,
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    done = {"status": "done", "text": "done", "tokens": {"input": 5, "output": 3}, "cost": 0.0, "tools": []}
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [done]]))
    assert res["ok"] is True and fake.attempt == 2
    joined = "\n".join(emits)
    assert "last event before the stall" in joined
    assert "agent partial output: 0 bytes, idle 901s" in joined
    # The evidence is flushed before the retry notice, not after the restart.
    evidence_line = next(i for i, line in enumerate(emits) if "last event before the stall" in line)
    retry_line = next(i for i, line in enumerate(emits) if "Retry" in line or "retry" in line.lower())
    assert evidence_line < retry_line


def test_agent_stale_not_restarted_salvages_and_logs_warning(monkeypatch):
    """A stale session whose step does not restart it is salvaged like a timeout (issue #1077):
    the salvage warning reaches the run log and no cancel() discards the work."""

    class _StaleSalvageBackend(_RetryFakeBackend):
        def __init__(self):
            super().__init__(
                [
                    [
                        {
                            "status": "failed",
                            "retryable": True,
                            "stale": True,
                            "text": "hang inactive",
                            "tokens": {},
                            "cost": 0,
                            "tools": [],
                        }
                    ]
                ]
            )
            self.salvaged = 0

        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            self.salvaged += 1
            return "sandbox: the result did not come back in time — its work was discarded"

    fake = _StaleSalvageBackend()
    res, _, emits = _run_retry(monkeypatch, fake, {"retries": 0})
    assert res["ok"] is False and fake.salvaged == 1 and fake.cancelled == 0
    assert any("its work was discarded" in line for line in emits)


def test_agent_stale_restarted_still_cancels_without_salvage(monkeypatch):
    """A stale session the step restarts is cancelled/discarded as before: the new session starts
    from the same base; salvage is not involved."""

    class _StaleRetryBackend(_RetryFakeBackend):
        def __init__(self):
            failed = {
                "status": "failed",
                "retryable": True,
                "stale": True,
                "text": "hang inactive",
                "tokens": {},
                "cost": 0,
                "tools": [],
            }
            done = {"status": "done", "text": "done", "tokens": {"input": 5, "output": 3}, "cost": 0.0, "tools": []}
            super().__init__([[failed], [done]])
            self.salvaged = 0

        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            self.salvaged += 1
            return None

    fake = _StaleRetryBackend()
    res, _, _ = _run_retry(monkeypatch, fake, {"retries": 1})
    assert res["ok"] is True and fake.cancelled == 1 and fake.salvaged == 0


def test_agent_retries_exhausted_returns_failure(monkeypatch):
    """All attempts failed transiently → error after max_retries (no
    endless retry loop)."""
    failed = {"status": "failed", "retryable": True, "text": "API outage", "tokens": {}, "cost": 0, "tools": []}
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed]] * 3), {"retries": 2})
    assert res["ok"] is False
    assert "API outage" in res["summary"]
    assert fake.attempt == 3  # 1 + 2 Retries


def test_agent_non_retryable_failure_does_not_retry(monkeypatch):
    """Non-transient error (no retryable flag) → immediate error, no
    retry (restarting a config error achieves nothing)."""
    failed = {"status": "failed", "text": "LLM 500", "tokens": {}, "cost": 0, "tools": []}
    done = {"status": "done", "text": "done", "tokens": {}, "cost": 0, "tools": []}
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [done]]))
    assert res["ok"] is False
    assert "LLM 500" in res["summary"]
    assert fake.attempt == 1  # no retry


def test_agent_context_exhausted_is_not_retried(monkeypatch):
    """Context window full: even a `retryable` session is not restarted — the same prompt fails again."""
    failed = {"status": "failed", "retryable": True, "text": "Prompt is too long", "tokens": {}, "cost": 0, "tools": []}
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[failed]] * 3), {"retries": 2})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert fake.attempt == 1
    assert any("Kontextfenster erschöpft" in line for line in emits)


def test_agent_lost_sandbox_with_context_like_text_still_restarts(monkeypatch):
    """#1092: a lost sandbox whose text mentions the context window is still a sandbox loss and
    restarts instead of being treated as context exhaustion."""
    lost = {
        "status": "failed",
        "text": "Prompt is too long",
        "exit_code": 75,
        "sandbox_lost": True,
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[lost], [_done_session()]]))
    assert res["ok"] is True and fake.attempt == 2
    assert not any("Kontextfenster" in line for line in emits)


def test_agent_retries_prose_failure_then_succeeds(monkeypatch):
    """A session that failed only because the model ended with prose restarts (the worktree keeps
    the work) — like the pr_review verdict retry (#287), but here for the builder changes step."""
    prose = {
        "status": "failed",
        "text": "Added tests and docs. Not implemented: nothing.",
        "exit_code": 1,
        "model_output": "Added tests and docs. Not implemented: nothing.",
        "prose_failure": True,
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    done = {"status": "done", "text": "done", "tokens": {}, "cost": 0.0, "tools": []}
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[prose], [done]]))
    assert res["ok"] is True
    assert res["output"] == "done"
    assert fake.attempt == 2
    assert any("Prosa statt Ergebnis" in line for line in emits)


def test_agent_retries_text_classified_transient_stream_error(monkeypatch):
    """A truncated stream (no `retryable` flag, only the error text) is transient: restart the
    session instead of killing a run that did its work (#289/#290)."""
    failed = {
        "status": "failed",
        "text": "OpenAI Chat stream ended without finish_reason",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    done = {"status": "done", "text": "done", "tokens": {}, "cost": 0.0, "tools": []}
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [done]]))
    assert res["ok"] is True
    assert fake.attempt == 2
    assert any("transienter Fehler" in line for line in emits)


def test_agent_retry_keeps_the_failed_sessions_worktree_changes(monkeypatch, tmp_path):
    """The issue's core expectation: a restart continues the work instead of dropping it.
    The failed session's changes stay in the worktree, and the new session starts in the same one."""
    prose = {"status": "failed", "text": "Added tests and docs.", "prose_failure": True}
    done = {"status": "done", "text": "done", "tokens": {}, "cost": 0.0, "tools": []}
    partial = tmp_path / "partial.txt"

    class _WorktreeBackend(_RetryFakeBackend):
        def __init__(self):
            super().__init__([[prose], [done]])
            self.seen: list[tuple[str, bool]] = []

        def send_prompt(self, sid, prompt, workdir):
            self.seen.append((workdir, partial.exists()))

        def poll(self, sid, workdir):
            partial.write_text("work of the failed session")
            return super().poll(sid, workdir)

    fake = _WorktreeBackend()
    res, _, _ = _run_retry(monkeypatch, fake, workdir=str(tmp_path))
    assert res["ok"] is True
    assert fake.attempt == 2
    assert fake.seen == [(str(tmp_path), False), (str(tmp_path), True)]


def test_agent_prose_failure_retries_exhausted_reports_prose(monkeypatch):
    """Without retries the prose failure is reported as before: class `outcome`, prose in `output`."""
    prose = {"status": "failed", "text": "summary", "model_output": "summary", "prose_failure": True}
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[prose]]), {"retries": 0})
    assert res["ok"] is False
    assert res["failure_kind"] == "outcome"
    assert res["prose_failure"] is True
    assert res["output"] == "summary"
    assert fake.attempt == 1


def test_agent_prose_failure_with_exhausted_context_is_not_retried(monkeypatch):
    """Context exhaustion wins over a prose-only ending: the same prompt cannot heal it."""
    prose = {
        "status": "failed",
        "text": "I added the tests. Prompt is too long for the model.",
        "prose_failure": True,
    }
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[prose]] * 3), {"retries": 2})
    assert res["ok"] is False
    assert res["failure_kind"] == "outcome"
    assert fake.attempt == 1
    assert any("Kontextfenster erschöpft" in line for line in emits)


def test_agent_transient_stream_error_retries_exhausted_stays_transient(monkeypatch):
    """A truncated stream keeps its class `transient` after all restarts (run retry can pick it up)."""
    failed = {"status": "failed", "text": "OpenAI Chat stream ended without finish_reason"}
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed]] * 3), {"retries": 2})
    assert res["ok"] is False
    assert res["failure_kind"] == "transient"
    assert fake.attempt == 3


_LOST_SANDBOX = {"status": "failed", "text": "fabrikant k8s: exec session ended", "exit_code": 75}


def test_agent_lost_sandbox_exit_code_restarts_the_session(monkeypatch):
    """#1012: exit 75 without another statement is transient and uses the step's session restarts."""
    done = {"status": "done", "text": "done", "tokens": {}, "cost": 0.0, "tools": []}
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[_LOST_SANDBOX], [done]]))
    assert res["ok"] is True and fake.attempt == 2

    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[_LOST_SANDBOX]] * 2), {"retries": 1})
    assert res["ok"] is False and res["failure_kind"] == "transient" and res["exit_code"] == 75
    assert fake.attempt == 2


_NOT_STARTED_SANDBOX = {
    "status": "failed",
    "text": "fabrikant k8s: runtime unavailable",
    "exit_code": 75,
    "sandbox_not_started": True,
}


def _done_session() -> dict:
    return {"status": "done", "text": "done", "tokens": {}, "cost": 0.0, "tools": []}


def test_agent_lost_sandbox_with_github_identity_is_not_restarted(monkeypatch):
    """#595/#1012: the agent may have pushed or replied; the failure keeps its transient class but
    blocks retries (`retry_blocked`), so neither a session restart nor a run retry repeats that."""
    _set_identity_token(monkeypatch)
    fake = _OneShotRetryFake([[_LOST_SANDBOX]] * 3)
    res, _, _ = _run_retry(monkeypatch, fake, _identity_retry_step())
    assert res["ok"] is False and res["failure_kind"] == "transient" and res["retry_blocked"] is True
    assert fake.attempt == 1


@pytest.mark.parametrize(
    "extra",
    [
        {"text": "I will fix the rate limit handling."},
        {"text": "API overloaded, retrying"},
        {"retryable": True, "text": "API overloaded, retrying"},
        {"failure_kind": "transient", "text": "rate limit"},
    ],
)
def test_agent_lost_sandbox_transient_output_with_github_identity_is_not_restarted(monkeypatch, extra):
    """#1098: output or a backend retryable flag of the lost session never bypasses `retry_blocked`."""
    _set_identity_token(monkeypatch)
    lost = {**_LOST_SANDBOX, "sandbox_lost": True, **extra}
    fake = _OneShotRetryFake([[lost]] * 3)
    res, _, _ = _run_retry(monkeypatch, fake, _identity_retry_step())
    assert res["ok"] is False and res["failure_kind"] == "transient" and res["retry_blocked"] is True
    assert fake.attempt == 1


def test_agent_lost_sandbox_transient_output_without_identity_still_restarts(monkeypatch):
    """#1098: without a GitHub identity a lost sandbox with transient text restarts as before."""
    lost = {**_LOST_SANDBOX, "sandbox_lost": True, "text": "API overloaded, retrying"}
    res, fake, _ = _run_retry(monkeypatch, _OneShotRetryFake([[lost], [_done_session()]]))
    assert res["ok"] is True and fake.attempt == 2


def test_agent_lost_sandbox_backend_outcome_with_identity_is_not_restarted(monkeypatch):
    """#1098: a copilot-style backend `outcome` on a lost sandbox is not `outcome` and not restarted."""
    _set_identity_token(monkeypatch)
    lost = {
        **_LOST_SANDBOX,
        "sandbox_lost": True,
        "text": "Prompt is too long",
        "failure_kind": "outcome",
    }
    fake = _OneShotRetryFake([[lost]] * 3)
    res, _, _ = _run_retry(monkeypatch, fake, _identity_retry_step())
    assert res["ok"] is False and res["failure_kind"] == "transient" and res["retry_blocked"] is True
    assert fake.attempt == 1


def test_agent_lost_sandbox_prose_failure_restarts_as_transient(monkeypatch):
    """A lost sandbox is the cause even when the model already streamed prose: classify by exit
    code instead of `outcome`, restart the session and do not forward `prose_failure`."""
    lost_prose = {
        "status": "failed",
        "text": "all done",
        "prose_failure": True,
        "exit_code": 75,
        "sandbox_lost": True,
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[lost_prose], [_done_session()]]))
    assert res["ok"] is True and fake.attempt == 2

    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[lost_prose]] * 3), {"retries": 0})
    assert res["ok"] is False and res["failure_kind"] == "transient"
    assert "prose_failure" not in res


def test_agent_lost_sandbox_prose_failure_with_github_identity_is_not_restarted(monkeypatch):
    """A lost sandbox with a GitHub identity keeps `transient` but sets `retry_blocked`, so the
    prose streamed before the loss does not restart the session."""
    _set_identity_token(monkeypatch)
    lost_prose = {
        "status": "failed",
        "text": "all done",
        "prose_failure": True,
        "exit_code": 75,
        "sandbox_lost": True,
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    fake = _OneShotRetryFake([[lost_prose]] * 3)
    res, _, _ = _run_retry(monkeypatch, fake, _identity_retry_step())
    assert res["ok"] is False
    assert res["failure_kind"] == "transient" and res["retry_blocked"] is True
    assert "prose_failure" not in res
    assert fake.attempt == 1


def test_agent_never_started_sandbox_restarts_with_github_identity_and_unchanged_prompt(monkeypatch):
    """#1016: a runtime-proven never-started sandbox restarts within retries even with a github_identity;
    no GitHub action was possible, so the prompt needs no interrupted-session warning."""
    _set_identity_token(monkeypatch)
    fake = _OneShotRetryFake([[_NOT_STARTED_SANDBOX], [_done_session()]])
    res, _, _ = _run_retry(monkeypatch, fake, _identity_retry_step())
    assert res["ok"] is True and fake.attempt == 2
    assert fake.prompts == ["hello", "hello"]
    assert agent_session.EARLIER_SESSION_INTERRUPTED not in fake.prompts[1]


def test_agent_lost_sandbox_with_identity_restarts_with_setting_and_warns(monkeypatch):
    """#1016: `restart_on_lost_sandbox: true` opts in to restarting a lost-midway sandbox with an identity;
    the fresh prompt warns about the earlier session and the first prompt stays unchanged."""
    _set_identity_token(monkeypatch)
    fake = _OneShotRetryFake([[_LOST_SANDBOX], [_done_session()]])
    step = _identity_retry_step() | {"restart_on_lost_sandbox": True}
    res, _, _ = _run_retry(monkeypatch, fake, step)
    assert res["ok"] is True and fake.attempt == 2
    note = agent_session.EARLIER_SESSION_INTERRUPTED
    assert fake.prompts[0] == "hello" and note not in fake.prompts[0]
    assert fake.prompts[1] == "hello" + note
    assert "interrupted" in note.lower()
    assert "pushed" in note.lower()
    assert "comments" in note.lower() and "replies" in note.lower()


def test_restarted_prompt_omits_warning_without_identity(monkeypatch):
    fake = _OneShotRetryFake([[_LOST_SANDBOX], [_done_session()]])
    res, _, _ = _run_retry(monkeypatch, fake)
    assert res["ok"] is True and fake.attempt == 2
    assert fake.prompts == ["hello", "hello"]


def test_restarted_prompt_warns_only_after_an_attempt_that_may_have_acted(monkeypatch):
    """A never-started first attempt leaves no warning on the retry; once a later attempt ran, the next
    retry gets the warning."""
    _set_identity_token(monkeypatch)
    fake = _OneShotRetryFake([[_NOT_STARTED_SANDBOX], [_LOST_SANDBOX], [_done_session()]])
    step = _identity_retry_step() | {"restart_on_lost_sandbox": True}
    res, _, _ = _run_retry(monkeypatch, fake, step)
    assert res["ok"] is True and fake.attempt == 3
    note = agent_session.EARLIER_SESSION_INTERRUPTED
    assert fake.prompts[0] == "hello"
    assert fake.prompts[1] == "hello"
    assert fake.prompts[2] == "hello" + note


def test_session_failure_never_started_overrides_github_identity():
    for last in (
        {"text": "x", "exit_code": 75, "sandbox_not_started": True},
        {"text": "x", "sandbox_not_started": True, "result_rejected": True, "failure_kind": "outcome"},
    ):
        assert agent_step._session_failure(last, acts_on_github=True).kind == "transient"


def test_session_failure_lost_sandbox_setting_allows_transient_with_github_identity():
    last = {"text": "x", "exit_code": 75}
    blocked = agent_step._session_failure(last, acts_on_github=True)
    assert blocked.kind == "transient" and blocked.retry_blocked is True
    assert agent_step._restart_reason(last, blocked) is None
    unblocked = agent_step._session_failure(last, acts_on_github=True, restart_on_lost_sandbox=True)
    assert unblocked.kind == "transient" and unblocked.retry_blocked is False
    assert agent_step._restart_reason(last, unblocked) == "transient"
    env = agent_step._session_failure(
        {"text": "x", "exit_code": 126}, acts_on_github=True, restart_on_lost_sandbox=True
    )
    assert env.kind == "environment" and env.retry_blocked is False


def test_session_failed_puts_a_lost_sandbox_and_its_reason_before_agent_output(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    last = {
        "status": "failed",
        "text": '[claude-code:unrecognized_model] {"model":"claude-opus-5-6"}',
        "exit_code": 75,
        "sandbox_lost": True,
        "execution_diagnostics": (
            'fab-exec-x:\nphase=Failed reason=Evicted message=Usage of EmptyDir volume "tmp" exceeds the limit "4Gi"'
        ),
    }
    lines: list[str] = []
    res = agent_step._session_failed(last, "s1", {}, lines.append)
    summary = res["summary"]
    assert summary.startswith("agent session failed (exit 75): sandbox lost: Evicted: Usage of EmptyDir")
    assert summary.index("sandbox lost") < summary.index("agent output: [claude-code:unrecognized_model]")
    assert res["failure_kind"] == "transient"


@pytest.mark.parametrize(
    "diagnostics",
    [
        "fab-exec-x:\nphase=Running",
        "fab-exec-x: pod not found",
        "",
    ],
)
def test_session_failed_lost_sandbox_without_reason_is_unknown_reason_not_unknown_kind(monkeypatch, diagnostics):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    last = {
        "status": "failed",
        "text": "agent failed first",
        "exit_code": 75,
        "sandbox_lost": True,
        "execution_diagnostics": diagnostics,
    }
    res = agent_step._session_failed(last, "s1", {}, lambda _line: None)
    assert res["summary"].startswith(
        "agent session failed (exit 75): sandbox lost for an unknown reason — agent output: agent failed first"
    )
    assert res["failure_kind"] == "transient"


def test_session_failed_lost_sandbox_ignores_init_container_termination(monkeypatch):
    """Only the execution container's terminated state names the loss; an init container's
    `isolation-gate ... reason=Completed` is not the sandbox's reason."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    last = {
        "status": "failed",
        "text": "",
        "exit_code": 75,
        "sandbox_lost": True,
        "execution_diagnostics": (
            "fab-exec-x:\n"
            "phase=Failed\n"
            "isolation-gate: restartCount=0; state.terminated reason=Completed exitCode=0\n"
            "sandbox: restartCount=0; state.running"
        ),
    }
    res = agent_step._session_failed(last, "s1", {}, lambda _line: None)
    assert res["summary"] == "agent session failed (exit 75): sandbox lost for an unknown reason (session s1)"


def test_session_failed_lost_sandbox_does_not_warn_about_context(monkeypatch):
    """The context-exhaustion guard must ignore a lost sandbox's text."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    lines: list[str] = []
    last = {"status": "failed", "text": "Prompt is too long", "exit_code": 75, "sandbox_lost": True}
    res = agent_step._session_failed(last, "s1", {}, lines.append)
    assert not any("Kontextfenster" in line for line in lines)
    assert "sandbox lost" in res["summary"]
    assert res["failure_kind"] == "transient"


def test_session_failed_lost_sandbox_uses_terminated_container_reason(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    last = {
        "status": "failed",
        "text": "",
        "exit_code": 75,
        "sandbox_lost": True,
        "execution_diagnostics": (
            "fab-exec-x:\nphase=Failed\nsandbox: restartCount=0; state.terminated reason=OOMKilled exitCode=137"
        ),
    }
    res = agent_step._session_failed(last, "s1", {}, lambda _line: None)
    assert res["summary"] == "agent session failed (exit 75): sandbox lost: OOMKilled (session s1)"


def test_session_failed_lost_sandbox_is_not_classified_by_agent_text(monkeypatch):
    """#1098: a lost sandbox ignores the agent's text and backend text classification; the exit
    code decides, and a GitHub identity blocks the resulting transient retry."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    for text in ("model not found", "Prompt is too long", "invalid api key", "rate limit exceeded"):
        last = {"status": "failed", "text": text, "exit_code": 75, "sandbox_lost": True}
        blocked = agent_step._session_failure(last, acts_on_github=True)
        assert blocked.kind == "transient" and blocked.retry_blocked is True
        unblocked = agent_step._session_failure(last, acts_on_github=True, restart_on_lost_sandbox=True)
        assert unblocked.kind == "transient" and unblocked.retry_blocked is False
        plain = agent_step._session_failure(last)
        assert plain.kind == "transient" and plain.retry_blocked is False
    last = {
        "status": "failed",
        "text": "Prompt is too long",
        "failure_kind": "outcome",
        "exit_code": 75,
        "sandbox_lost": True,
    }
    assert agent_step._session_failure(last, acts_on_github=True).kind == "transient"
    res = agent_step._session_failed(last, "s1", {}, lambda _line: None, acts_on_github=True)
    assert res["failure_kind"] == "transient" and res["retry_blocked"] is True
    assert "sandbox lost" in res["summary"]


def test_session_failure_lost_sandbox_keeps_backend_transient_signals():
    """#1098: without an exit code, a backend's retryable/transient statement still yields transient
    (and is blocked for a GitHub identity), while other backend text classes are ignored."""
    retryable = {"status": "failed", "text": "API overloaded", "retryable": True, "sandbox_lost": True}
    blocked = agent_step._session_failure(retryable, acts_on_github=True)
    assert blocked.kind == "transient" and blocked.retry_blocked is True
    transient = {"status": "failed", "text": "x", "failure_kind": "transient", "sandbox_lost": True}
    assert agent_step._session_failure(transient, acts_on_github=True).retry_blocked is True
    outcome = {"status": "failed", "text": "x", "failure_kind": "outcome", "sandbox_lost": True}
    assert agent_step._session_failure(outcome, acts_on_github=True).kind == "unknown"
    rejected = {
        "status": "failed",
        "text": "x",
        "result_rejected": True,
        "failure_kind": "transient",
        "sandbox_lost": True,
    }
    failure = agent_step._session_failure(rejected, acts_on_github=True)
    assert failure.kind == "unknown" and failure.retry_blocked is False


def test_session_failed_passes_never_started_and_lost_sandbox_settings():
    last = {"status": "failed", "text": "x", "exit_code": 75}
    never_started = {**last, "sandbox_not_started": True}
    assert (
        agent_step._session_failed(never_started, "s1", {}, lambda _line: None, acts_on_github=True)["failure_kind"]
        == "transient"
    )
    opted_in = agent_step._session_failed(
        last, "s1", {}, lambda _line: None, acts_on_github=True, restart_on_lost_sandbox=True
    )
    assert opted_in["failure_kind"] == "transient" and "retry_blocked" not in opted_in
    lost = agent_step._session_failed(last, "s1", {}, lambda _line: None, acts_on_github=True)
    assert lost["failure_kind"] == "transient" and lost["retry_blocked"] is True


@pytest.mark.parametrize(
    ("last", "kind", "restart"),
    [
        ({"text": "", "exit_code": 75}, "transient", "transient"),
        ({"text": "boom", "exit_code": 127}, "environment", None),
        ({"text": "boom", "exit_code": 1}, "unknown", None),
        ({"text": "boom", "exit_code": 125}, "unknown", None),
        ({"text": "boom", "exit_code": 137}, "unknown", None),  # signals are not restarted
        ({"text": "boom", "exit_code": -9}, "unknown", None),
        ({"text": "boom"}, "unknown", None),  # backend without exit code
        # A more specific statement wins over the exit code.
        ({"text": "invalid api key", "exit_code": 75}, "auth", None),
        ({"text": "boom", "failure_kind": "outcome", "exit_code": 75}, "outcome", None),
        ({"text": "all done", "prose_failure": True, "exit_code": 75}, "outcome", "prose"),
        (
            {"text": "all done", "prose_failure": True, "exit_code": 75, "sandbox_lost": True},
            "transient",
            "transient",
        ),
        ({"text": "Sandbox: path touches .git", "result_rejected": True, "exit_code": 75}, "unknown", None),
    ],
)
def test_session_failure_uses_the_exit_code_last(last, kind, restart):
    failure = agent_step._session_failure(last)
    assert failure.kind == kind
    assert agent_step._restart_reason(last, failure) == restart


def test_session_failure_exit_code_for_an_agent_acting_on_github():
    """An exit-code-derived transient keeps its class but blocks retries; a text-classified
    transient error restarts as before, while a lost sandbox ignores its text (#1098)."""
    blocked = agent_step._session_failure({"text": "x", "exit_code": 75}, acts_on_github=True)
    assert blocked.kind == "transient" and blocked.retry_blocked is True
    env = agent_step._session_failure({"text": "x", "exit_code": 126}, acts_on_github=True)
    assert env.kind == "environment" and env.retry_blocked is False
    text_transient = {"text": "API overloaded, retrying", "exit_code": 1}
    transient = agent_step._session_failure(text_transient, acts_on_github=True)
    assert transient.kind == "transient" and transient.retry_blocked is False
    assert agent_step._restart_reason(text_transient, transient) == "transient"
    lost = {"text": "connection reset", "exit_code": 75, "sandbox_lost": True}
    lost_failure = agent_step._session_failure(lost, acts_on_github=True)
    assert lost_failure.kind == "transient" and lost_failure.retry_blocked is True
    assert agent_step._restart_reason(lost, lost_failure) is None


def _identity_retry_step(role="reviewer"):
    return {
        "name": "agent",
        "backend": "claude_code",
        "prompt": "hello",
        "model": "m",
        "timeout": 100,
        "github_identity": role,
    }


def _set_identity_token(monkeypatch, value="qa-token"):
    monkeypatch.delenv("FABRIKANT_ENV_FILE", raising=False)
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", value)
    monkeypatch.delenv("GITHUB_REVIEWER_TOKEN_EXPIRES_AT", raising=False)


def test_agent_failed_identity_auth_error_retries_with_fresh_token(monkeypatch):
    """A sandbox token expiry/auth rejection with an identity is transient and retries with the current token (#534)."""
    _set_identity_token(monkeypatch, "tok-old")
    failed = {"status": "failed", "text": "remote: token expired", "tokens": {"input": 2, "output": 1}, "cost": 0}
    done = {"status": "done", "text": "done", "tokens": {"input": 3, "output": 1}, "cost": 0.0, "tools": []}

    def on_poll(attempt):
        if attempt == 1:
            monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "tok-new")

    fake = _OneShotRetryFake([[failed], [done]], on_poll=on_poll)
    res, _, emits = _run_retry(monkeypatch, fake, _identity_retry_step())
    assert res["ok"] is True and fake.attempt == 2
    assert fake.env_at_prompt[1]["GH_TOKEN"] == "tok-new"
    assert fake.env_at_prompt[1]["GITHUB_TOKEN"] == "tok-new"
    assert fake.env_at_prompt[1]["FABRIKANT_RUN_ID"] == "r1"
    assert res["usage"]["total_tokens"] == 7
    assert any("retry" in line.lower() for line in emits)


def test_agent_failed_identity_auth_error_exhausted_stays_transient(monkeypatch):
    _set_identity_token(monkeypatch)
    failed = {"status": "failed", "text": "remote: token expired", "tokens": {}, "cost": 0}
    res, fake, _ = _run_retry(monkeypatch, _OneShotRetryFake([[failed]]), _identity_retry_step() | {"retries": 0})
    assert res["ok"] is False and res["failure_kind"] == FailureKind.TRANSIENT
    assert fake.attempt == 1


def test_agent_done_identity_tool_auth_failure_retries_with_fresh_token(monkeypatch):
    """A clean-looking done session whose tool call hit 401 retries with a refreshed identity token (#534)."""
    _set_identity_token(monkeypatch, "tok-old")
    done_auth = {
        "status": "done",
        "text": "Completed the task.",
        "tokens": {"input": 2, "output": 1},
        "cost": 0.0,
        "tools": ["bash"],
        "tool_calls": [
            {
                "tool": "bash",
                "status": "error",
                "output_tail": "fatal: remote: 401 Unauthorized",
            }
        ],
    }
    done = {
        "status": "done",
        "text": "Pushed and replied.",
        "tokens": {"input": 3, "output": 1},
        "cost": 0.0,
        "tools": [],
    }

    def on_poll(attempt):
        if attempt == 1:
            monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "tok-new")

    fake = _OneShotRetryFake([[done_auth], [done]], on_poll=on_poll)
    res, _, emits = _run_retry(monkeypatch, fake, _identity_retry_step())
    assert res["ok"] is True and fake.attempt == 2
    assert res["output"] == "Pushed and replied."
    assert fake.env_at_prompt[1]["GH_TOKEN"] == "tok-new"
    assert res["usage"]["total_tokens"] == 7
    assert any("retry" in line.lower() for line in emits)
    note = agent_session.EARLIER_SESSION_INTERRUPTED
    assert fake.prompts[0] == "hello" and note not in fake.prompts[0]
    assert fake.prompts[1] == "hello" + note


def test_agent_done_identity_auth_failure_exhausted_is_transient(monkeypatch):
    _set_identity_token(monkeypatch)
    done = {
        "status": "done",
        "text": "Blocked — push failed: 401 Unauthorized",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    res, fake, _ = _run_retry(monkeypatch, _OneShotRetryFake([[done]]), _identity_retry_step() | {"retries": 0})
    assert res["ok"] is False and res["failure_kind"] == FailureKind.TRANSIENT
    assert fake.attempt == 1


def test_agent_sandbox_expiring_token_fails_fast_as_transient(monkeypatch):
    """A sandboxed identity whose token is about to expire fails before the session starts (#534)."""
    from fabrikant import sandbox

    _set_identity_token(monkeypatch)
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN_EXPIRES_AT", "2000-01-01T00:00:00Z")
    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: True)
    fake = _OneShotRetryFake([])
    created: list[tuple] = []
    fake.create_task = lambda *a, **k: created.append(a) or "ses"
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    emits: list[str] = []
    res = agent_step._step_agent(ctx, _identity_retry_step(), emits.append)
    assert res["ok"] is False
    assert res["failure_kind"] == FailureKind.TRANSIENT
    assert res["reason"] == "github-token-expiry"
    assert not created
    from fabrikant.i18n import t

    expected = t("gitops.github_token_expiring", role="reviewer", seconds=0)
    assert expected in res["summary"]
    assert any(expected in line for line in emits)


def test_agent_sandbox_token_must_outlive_the_step_timeout(monkeypatch, tmp_path):
    """The preflight measures the token against the step's own timeout (#534)."""
    _set_identity_token(monkeypatch)
    monkeypatch.setenv("FABRIKANT_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN_EXPIRES_AT", str(agent_step.time.time() + 3000))
    monkeypatch.setattr(agent_step.sandbox, "sandbox_enabled", lambda env=None: True)
    assert agent_step._sandbox_github_token_error("reviewer", 5400, lambda _line: None)
    assert agent_step._sandbox_github_token_error("reviewer", 600, lambda _line: None) is None


@pytest.mark.parametrize(("spec", "refused"), [({"hosting": "gitlab"}, False), ({"hosting": "github"}, True)])
def test_agent_sandbox_token_expiry_applies_only_to_github(monkeypatch, spec, refused):
    """An expired GitHub token present in the server env must not stop a GitLab sandboxed agent step."""
    from fabrikant import sandbox
    from fabrikant.hosting import spec_context

    _set_identity_token(monkeypatch, "github-token-1234")
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN_EXPIRES_AT", "2000-01-01T00:00:00Z")
    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: True)
    monkeypatch.setattr(agent_step, "identity_env", lambda role: {"FABRIKANT_GITLAB_TOKEN": "gitlab-token-1234"})
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    done = {"status": "done", "text": "done", "tokens": {}, "cost": 0, "tools": []}
    fake = _OneShotRetryFake([[done]])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    with spec_context(spec):
        res = agent_step._step_agent(ctx, _identity_retry_step(), print)
    if refused:
        assert res["ok"] is False
        assert res["reason"] == "github-token-expiry"
        assert fake.attempt == 0
    else:
        assert res["ok"] is True
        assert fake.attempt == 1


def test_agent_sandbox_fresh_token_passes_preflight(monkeypatch):
    from fabrikant import sandbox

    _set_identity_token(monkeypatch)
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN_EXPIRES_AT", "2999-01-01T00:00:00Z")
    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: True)
    fake = _FakeCli()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    res = agent_step._step_agent(ctx, _identity_retry_step(), print)
    assert res["summary"] == "stop"  # reached the health gate, no expiry refusal
    assert fake.extra_env["GH_TOKEN"] == "qa-token"


def test_restart_reason_prefers_prose_then_transient():
    """The restart-cause helper keeps the message choice deterministic (prose before transient)."""
    trans = agent_step.Failure(agent_step.FailureKind.TRANSIENT)
    outcome = agent_step.Failure(agent_step.FailureKind.OUTCOME)
    blocked = agent_step.Failure(agent_step.FailureKind.TRANSIENT, retry_blocked=True)
    assert agent_step._restart_reason({"prose_failure": True, "retryable": True}, trans) == "prose"
    assert agent_step._restart_reason({"retryable": True}, outcome) == "transient"
    assert agent_step._restart_reason({}, trans) == "transient"
    assert agent_step._restart_reason({}, outcome) is None
    assert agent_step._restart_reason({"prose_failure": True, "retryable": True}, blocked) is None


# ---------------------------------------------------------------- Transport errors (ADR 0012)
class _FlakyBackend:
    """Fake backend for transport-error tests: `poll()` returns the next entry
    from `outcomes` per call — a `dict` (status) OR an `Exception`
    (which will be raised, e.g. connection refused). The last entry is repeated.
    Counts poll and cancel calls."""

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.polls = 0
        self.cancelled = 0

    def health(self):
        return True

    def diagnose(self):
        return None

    def create_task(self, workdir, title, permissions=None):
        return "ses_flaky"

    def send_prompt(self, sid, prompt, workdir):
        pass

    def poll(self, sid, workdir):
        self.polls += 1
        out = self._outcomes[0] if len(self._outcomes) > 1 else self._outcomes[-1]
        if len(self._outcomes) > 1:
            self._outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    def transcript(self, sid, workdir):
        return []

    def cancel(self, sid, workdir):
        self.cancelled += 1


def _run_flaky(monkeypatch, fake, timeout=100, timed_out=False):
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    if timed_out:
        # Like in _run: the first two time.time() calls return 0.0 (loop starts),
        # then 1000.0 → immediate timeout.
        calls = {"n": 0}

        def _fake_time():
            calls["n"] += 1
            return 0.0 if calls["n"] <= 2 else 1000.0

        monkeypatch.setattr(agent_step.time, "time", _fake_time)
    else:
        monkeypatch.setattr(agent_step.time, "time", lambda: 0.0)  # no timeout
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": timeout,
    }
    emits: list[str] = []
    res = agent_step._step_agent(ctx, step, emits.append)
    return res, fake, emits


def test_agent_transient_transport_error_then_success(monkeypatch):
    """Transport error (poll() raises) → the step keeps polling (no run kill);
    the next poll succeeds → the step passes (ADR 0012)."""
    done = {"status": "done", "text": "done", "tokens": {"input": 5, "output": 3}, "cost": 0.0, "tools": []}
    res, fake, emits = _run_flaky(monkeypatch, _FlakyBackend([ConnectionRefusedError("conn refused"), done]))
    assert res["ok"] is True
    assert res["output"] == "done"
    assert fake.polls >= 2  # error poll + success poll
    assert "Backend-Fehler" in "\n".join(emits)
    assert fake.cancelled == 0  # no cancel on a transient error


def test_agent_persistent_transport_error_times_out(monkeypatch):
    """Persistent transport error until the step timeout → error with
    the backend cause in the summary (instead of just 'timeout after Xs')."""
    res, fake, _ = _run_flaky(
        monkeypatch,
        _FlakyBackend([ConnectionRefusedError("conn refused")]),
        timeout=1,
        timed_out=True,
    )
    assert res["ok"] is False
    assert "timeout" in res["summary"]
    assert "Backend-Fehler" in res["summary"]
    assert "conn refused" in res["summary"]
    assert fake.cancelled == 1  # cancel only at the timeout


def test_agent_transport_error_does_not_cancel_prematurely(monkeypatch):
    """Several transport errors in a row → the session is NOT cancelled prematurely
    (only at the timeout); the step recovers when the backend comes back."""
    done = {"status": "done", "text": "ok", "tokens": {}, "cost": 0, "tools": []}
    res, fake, _ = _run_flaky(
        monkeypatch,
        _FlakyBackend([ConnectionRefusedError("a"), ConnectionRefusedError("b"), done]),
    )
    assert res["ok"] is True
    assert fake.cancelled == 0
    assert fake.polls == 3


# ---------------------------------------------------------------- Conversation log
def _msg(finish, *parts):
    return {"info": {"role": "assistant", "finish": finish}, "parts": list(parts)}


@pytest.mark.parametrize(("lang", "label"), [("en", "agent says"), ("de", "agent sagt")])
def test_agent_conversation_written_to_log(monkeypatch, lang, label):
    """Prompt (input) + assistant text + tool calls (conversation) land in the run log.

    The last message, which is still in progress (finish=tool-calls), is only
    emitted at the flush (session end) — not emitted half-finished too early."""
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    transcript = [
        _msg("stop", {"type": "text", "text": "I am looking at the code."}),
        _msg(
            "tool-calls",
            {"type": "tool", "text": json.dumps({"name": "bash"}), "state": {"status": "completed"}},
        ),
        # last message: in progress → emitted only at the flush
        _msg("tool-calls", {"type": "text", "text": "Done, I fixed the bug."}),
    ]
    done = {
        "status": "done",
        "text": "Done, I fixed the bug.",
        "tokens": {"input": 5, "output": 3},
        "cost": 0.0,
        "tools": ["bash"],
    }
    emits: list[str] = []
    fake = _FakeBackend([done], transcript=transcript)
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent_step.time, "time", lambda: 0.0)  # no timeout
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "Fix the bug in foo.py",
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": 100,
    }
    res = agent_step._step_agent(ctx, step, emits.append)
    assert res["ok"] is True
    joined = "\n".join(emits)
    # Input: prompt in the log
    assert "agent prompt" in joined
    assert "Fix the bug in foo.py" in joined
    # Conversation: assistant text + tool call
    assert f"{label}: I am looking at the code." in joined
    assert "agent tool: bash [completed]" in joined
    # Output: final text (was the in-progress message, comes via the flush)
    assert f"{label}: Done, I fixed the bug." in joined


def test_agent_prompt_is_capped_in_log(monkeypatch):
    """Very long prompts are capped in the log (no log explosion)."""
    long_prompt = "x" * 5000
    done = {"status": "done", "text": "ok", "tokens": {}, "cost": 0, "tools": []}
    emits: list[str] = []
    fake = _FakeBackend([done])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent_step.time, "time", lambda: 0.0)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": long_prompt,
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": 100,
    }
    agent_step._step_agent(ctx, step, emits.append)
    joined = "\n".join(emits)
    assert "agent prompt (" in joined and "characters):" in joined
    assert "truncated" in joined
    # The full prompt (5000 x) must not appear completely in the log.
    assert "x" * 2500 not in joined


@pytest.mark.parametrize(("lang", "label"), [("en", "agent says"), ("de", "agent sagt")])
def test_agent_in_progress_last_message_held_back_until_flush(monkeypatch, lang, label):
    """An in-progress last message (finish=tool-calls) is NOT emitted
    in the live tick, but only at the flush — otherwise it would be half-finished."""
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    # Only ONE message, in progress. poll() reports "running" (no done),
    # then timeout → the flush emits the message.
    transcript = [_msg("tool-calls", {"type": "text", "text": "working …"})]
    running = {"status": "running", "text": "working …", "tokens": {}, "cost": 0, "tools": []}
    emits: list[str] = []
    fake = _FakeBackend([running], transcript=transcript)
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    # Like in _run: the first two time.time() calls return 0.0 (loop starts), then 1000 → timeout.
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": 1,
    }
    res = agent_step._step_agent(ctx, step, emits.append)
    assert res["ok"] is False  # timeout
    joined = "\n".join(emits)
    # The in-progress message was emitted (via the flush) …
    assert f"{label}: working …" in joined
    # … but exactly ONCE (not in the live tick AND at the flush).
    assert joined.count(f"{label}: working …") == 1


# ---------------------------------------------------------------- github_identity (ADR 0010)
class _FakeCli(agent_step.OneShotCliBackend):
    name = "fakecli"

    def health(self):
        return False  # the step ends at the health gate after the identity setup

    def diagnose(self):
        return "stop"


def _identity_step(role):
    return {"name": "a", "backend": "claude_code", "model": "m", "prompt": "p", "github_identity": role}


def test_github_identity_sets_role_token_on_cli_backend(monkeypatch):
    fake = _FakeCli()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "qa-token")
    res = agent_step._step_agent({"project": "p", "run_id": "r", "workdir": "/tmp"}, _identity_step("reviewer"), print)
    assert res["summary"] == "stop"
    assert fake.extra_env["GH_TOKEN"] == fake.extra_env["GITHUB_TOKEN"] == "qa-token"


def test_github_identity_missing_token_fails_step(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: _FakeCli())
    monkeypatch.delenv("GITHUB_REVIEWER_TOKEN", raising=False)
    monkeypatch.setenv("FABRIKANT_ENV_FILE", str(tmp_path / "none.env"))
    res = agent_step._step_agent({"project": "p", "run_id": "r", "workdir": "/tmp"}, _identity_step("reviewer"), print)
    assert res["ok"] is False and "GITHUB_REVIEWER_TOKEN" in res["summary"]


def test_github_identity_rejected_for_server_backend(monkeypatch):
    fake = _FakeBackend([{"status": "done"}])
    fake.name = "opencode"
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    step = {**_identity_step("dev"), "backend": "opencode", "endpoint": "http://e", "model": "o/m"}
    res = agent_step._step_agent({"project": "p", "run_id": "r", "workdir": "/tmp"}, step, print)
    assert res["ok"] is False and "nur für CLI-Backends" in res["summary"]


@pytest.mark.parametrize("role", ["", "reviewer"])
def test_agent_env_carries_run_id(monkeypatch, role):
    """Every agent step carries FABRIKANT_RUN_ID (ADR 0094) so helpers the agent calls
    (`pr-status.py post-review`) stamp this run's id — with and without a GitHub identity."""
    from fabrikant.steps.shell import RUN_ID_ENV

    fake = _FakeCli()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "qa-token")
    step = {"name": "a", "backend": "claude_code", "model": "m", "prompt": "p"}
    if role:
        step["github_identity"] = role
    res = agent_step._step_agent({"project": "p", "run_id": "r-623", "workdir": "/tmp"}, step, print)
    assert res["summary"] == "stop"
    assert fake.extra_env[RUN_ID_ENV] == "r-623"


def test_agent_env_omits_run_id_when_unknown(monkeypatch):
    from fabrikant.steps.shell import RUN_ID_ENV

    fake = _FakeCli()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    step = {"name": "a", "backend": "claude_code", "model": "m", "prompt": "p"}
    res = agent_step._step_agent({"project": "p", "workdir": "/tmp"}, step, print)
    assert res["summary"] == "stop"
    assert RUN_ID_ENV not in fake.extra_env


def test_agent_env_carries_run_id_in_sandbox_without_identity(monkeypatch):
    """The sandbox path clears host tokens but keeps this run's id (#623)."""
    from fabrikant import sandbox
    from fabrikant.steps.shell import RUN_ID_ENV

    fake = _FakeCli()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: True)
    monkeypatch.setenv("GH_TOKEN", "host-secret")
    step = {"name": "a", "backend": "claude_code", "model": "m", "prompt": "p"}
    res = agent_step._step_agent({"project": "p", "run_id": "r-623-sandbox", "workdir": "/tmp"}, step, print)
    assert res["summary"] == "stop"
    assert fake.extra_env[RUN_ID_ENV] == "r-623-sandbox"
    assert fake.extra_env["GH_TOKEN"] == ""


def test_agent_env_carries_run_id_in_sandbox_with_identity(monkeypatch):
    """A sandboxed agent with `github_identity` keeps this run's id next to the role token (#623)."""
    from fabrikant import sandbox
    from fabrikant.steps.shell import RUN_ID_ENV

    fake = _FakeCli()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: True)
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "qa-token")
    step = {"name": "a", "backend": "claude_code", "model": "m", "prompt": "p", "github_identity": "reviewer"}
    res = agent_step._step_agent({"project": "p", "run_id": "r-623-sandbox-id", "workdir": "/tmp"}, step, print)
    assert res["summary"] == "stop"
    assert fake.extra_env[RUN_ID_ENV] == "r-623-sandbox-id"
    assert fake.extra_env["GH_TOKEN"] == fake.extra_env["GITHUB_TOKEN"] == "qa-token"


def test_agent_prompt_carries_run_id_for_server_backend(monkeypatch):
    """The shared `opencode serve` process cannot set per-step env: the prompt names the run id
    and tells the agent to pass `--run <id>` to helpers (#623)."""
    done = {"status": "done", "text": "ok", "tokens": {}, "cost": 0, "tools": []}
    prompts = []
    fake = _FakeBackend([done])
    fake.send_prompt = lambda sid, prompt, workdir: prompts.append(prompt)
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent_step.time, "time", lambda: 0.0)
    step = {"name": "a", "backend": "opencode", "prompt": "do it", "endpoint": "http://e", "model": "m"}
    res = agent_step._step_agent({"project": "p", "run_id": "r-623", "workdir": "/tmp"}, step, print)
    assert res["ok"] is True
    assert "do it" in prompts[0]
    assert "r-623" in prompts[0] and "--run r-623" in prompts[0]


def test_agent_prompt_omits_run_id_note_when_unknown(monkeypatch):
    done = {"status": "done", "text": "ok", "tokens": {}, "cost": 0, "tools": []}
    prompts = []
    fake = _FakeBackend([done])
    fake.send_prompt = lambda sid, prompt, workdir: prompts.append(prompt)
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent_step.time, "time", lambda: 0.0)
    step = {"name": "a", "backend": "opencode", "prompt": "do it", "endpoint": "http://e", "model": "m"}
    agent_step._step_agent({"project": "p", "run_id": "", "workdir": "/tmp"}, step, print)
    assert prompts[0] == "do it"


# ---------------------------------------------------------------- Failure class (ADR 0035)
def test_agent_timeout_while_working_is_outcome(monkeypatch):
    """Timeout while the agent was still showing progress → outcome (does not fit the time budget)."""
    working = {"status": "running", "text": "working …", "tokens": {}, "cost": 0, "tools": ["bash"]}
    res, _ = _run(monkeypatch, [working])
    assert res["failure_kind"] == "outcome"


def test_agent_timeout_without_progress_is_transient(monkeypatch):
    """Session without progress until the end (hanging session) → transient, status timeout (#384)."""
    idle = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}
    res, _ = _run(monkeypatch, [idle])
    assert res["failure_kind"] == "transient"
    assert res["status"] == "timeout"


def test_agent_timeout_with_backend_error_is_transient(monkeypatch):
    res, _, _ = _run_flaky(monkeypatch, _FlakyBackend([ConnectionRefusedError("x")]), timeout=1, timed_out=True)
    assert res["failure_kind"] == "transient"


def test_agent_failed_session_without_hint_uses_text_fallback(monkeypatch):
    failed = {"status": "failed", "text": "Error: 429 Too Many Requests", "tokens": {}, "cost": 0, "tools": []}
    res, _ = _run(monkeypatch, [failed])
    assert res["failure_kind"] == "transient"
    unknown = {"status": "failed", "text": "LLM delivered nonsense", "tokens": {}, "cost": 0, "tools": []}
    res, _ = _run(monkeypatch, [unknown])
    assert res["failure_kind"] == "unknown"


def test_agent_retries_exhausted_is_transient(monkeypatch):
    failed = {"status": "failed", "retryable": True, "text": "API outage", "tokens": {}, "cost": 0, "tools": []}
    res, _, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed]] * 3), {"retries": 2})
    assert res["failure_kind"] == "transient"


def test_agent_backend_reported_kind_wins(monkeypatch):
    reset = "2026-10-26T14:00:00+00:00"
    failed = {
        "status": "failed",
        "text": "Limit",
        "failure_kind": "transient",
        "retry_after": reset,
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    res, _ = _run(monkeypatch, [failed])
    assert (res["failure_kind"], res["retry_after"]) == ("transient", reset)


@pytest.mark.parametrize("kind", [FailureKind.TRANSIENT, FailureKind.ENVIRONMENT])
def test_agent_health_gate_uses_backend_kind(monkeypatch, kind):
    fake = _FakeBackend(
        [{"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}],
        healthy=False,
        diagnosis="gone",
        unhealthy=kind,
    )
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    step = {"name": "a", "backend": "opencode", "prompt": "p", "endpoint": "http://e", "model": "m"}
    res = agent_step._step_agent({"project": "p", "run_id": "r", "workdir": "/tmp"}, step, lambda m: None)
    assert res["failure_kind"] == kind.value


def test_agent_config_errors_are_environment(monkeypatch):
    ctx = {"project": "p", "run_id": "r", "workdir": "/tmp"}
    assert agent_step._step_agent(ctx, {"backend": "opencode"}, lambda m: None)["failure_kind"] == "environment"
    res = agent_step._step_agent(ctx, {"backend": "opencode", "prompt": "p"}, lambda m: None)
    assert res["failure_kind"] == "environment"  # endpoint/model missing
    with pytest.raises(ValueError):  # ConfigError stays a ValueError
        agent_step._step_agent(ctx, {"backend": "nonexistent", "prompt": "p"}, lambda m: None)


def test_opencode_sandbox_mode_needs_no_endpoint(monkeypatch):
    """Sandbox (ADR 0054): config from the LLM connection — opencode needs only the model,
    no endpoint (it is ignored). Without the sandbox the endpoint remains required."""
    fake = _FakeBackend([{"status": "done", "text": "ok", "tokens": {}, "cost": 0, "tools": []}])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    ctx = {"project": "p", "run_id": "r", "workdir": "/tmp"}
    step = {"name": "a", "backend": "opencode", "prompt": "p", "model": "lan/qwen"}
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    assert agent_step._step_agent(ctx, step, lambda m: None)["ok"] is True
    monkeypatch.setenv("FABRIKANT_SANDBOX", "0")
    res = agent_step._step_agent(ctx, step, lambda m: None)
    assert res["ok"] is False and "endpoint/model fehlen" in res["summary"]


def test_progress_one_shot_without_signal_is_unknown():
    p = agent_step._Progress(started=0.0)
    p.observe([], {"text": "", "tools": []})
    assert p.timeout_kind(now=5000.0, window=900, observable=False) is FailureKind.UNKNOWN
    assert p.timeout_kind(now=5000.0, window=900, observable=True) is FailureKind.TRANSIENT


def test_progress_no_signal_with_short_timeout_is_transient():
    """timeout < window: a session that never delivered anything is hanging — not "still working"."""
    p = agent_step._Progress(started=0.0)
    p.observe([], {"text": "", "tools": []})
    assert p.timeout_kind(now=600.0, window=900, observable=True) is FailureKind.TRANSIENT


def test_progress_first_snapshot_is_baseline_not_progress():
    """The transcript already contains the sent prompt at the first poll: that is not progress."""
    prompt = [{"info": {"role": "user"}, "parts": [{"type": "text", "text": "p"}]}]
    p = agent_step._Progress(started=0.0)
    for _ in range(3):  # the session never answers
        p.observe(prompt, {"text": "", "tools": []})
    assert not p.seen_any
    assert p.timeout_kind(now=600.0, window=900, observable=True) is FailureKind.TRANSIENT
    p.observe([*prompt, {"info": {"role": "assistant"}, "parts": []}], {"text": "working", "tools": []})
    assert p.seen_any


def test_progress_window_capped_by_runtime():
    p = agent_step._Progress(started=0.0)
    p.seen_any = True
    p.last_change = 0.0  # progress only right at the start, then 600 s of silence with timeout 600 < window
    assert p.timeout_kind(now=600.0, window=900, observable=True) is FailureKind.TRANSIENT
    p.last_change = 550.0  # still worked shortly before the timeout
    assert p.timeout_kind(now=600.0, window=900, observable=True) is FailureKind.OUTCOME


def test_progress_retry_with_short_budget_only_outcome_when_still_working():
    """A retry after a transient failure with a budget below the window stays transient after early
    progress, and outcome only when it was still working near the deadline (#384)."""
    p = agent_step._Progress(started=0.0)
    p.seen_any = True
    p.last_change = 10.0  # printed once at startup, then hung
    assert p.timeout_kind(now=80.0, window=900, observable=True, prior_transient=True) is FailureKind.TRANSIENT
    assert p.timeout_kind(now=80.0, window=80, observable=True, prior_transient=True) is FailureKind.TRANSIENT
    p.last_change = 77.0  # progress in the last 10% of the budget
    assert p.timeout_kind(now=80.0, window=900, observable=True, prior_transient=True) is FailureKind.OUTCOME
    # No progress at all in a retry of a transient failure is transient even without an observable signal.
    idle = agent_step._Progress(started=0.0)
    idle.observe([], {"text": "", "tools": []})
    assert idle.timeout_kind(now=80.0, window=900, observable=False, prior_transient=True) is FailureKind.TRANSIENT


def test_agent_one_shot_hung_retry_with_early_progress_stays_transient(monkeypatch):
    """One-shot CLI retry with a budget below the stale window: bytes at startup and then silence
    classify the timeout transient (#384)."""
    clock = {"t": 0.0}
    stale = {
        "status": "failed",
        "retryable": True,
        "stale": True,
        "text": "hang inactive",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    running = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

    class _OneShotStaleThenHung(_OneShotRetryFake):
        def __init__(self):
            super().__init__([[stale], [running]])

        def poll(self, sid, workdir):
            if self.attempt == 1:
                clock["t"] = 20.0
            return super().poll(sid, workdir)

        def partial_output(self, sid):
            if self.attempt == 1:
                return {}
            return {"stdout_tail": "startup line", "stderr_tail": "", "idle_s": 75.0, "output_bytes": 13}

    fake = _OneShotStaleThenHung()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "time", lambda: clock["t"])
    monkeypatch.setattr(agent_step.cancellation, "wait", lambda delay, **_k: clock.__setitem__("t", clock["t"] + delay))
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",
        "prompt": "hello",
        "model": "m",
        "timeout": 100,
        "retries": 2,
    }
    res = agent_step._step_agent(ctx, step, lambda _m: None)
    assert res["ok"] is False and res["status"] == "timeout"
    assert fake.attempt == 2 and res["failure_kind"] == "transient"
    assert clock["t"] <= 100.0


def test_agent_one_shot_hung_retry_ignores_bytes_written_by_salvage(monkeypatch):
    """A one-shot retry that hung after early progress is classified from the live snapshot before
    the stop/salvage: bytes the takeover writes to the pipe (e.g. Kubernetes pod diagnostics)
    do not turn it into `outcome` (#384)."""
    clock = {"t": 0.0}
    stale = {
        "status": "failed",
        "retryable": True,
        "stale": True,
        "text": "hang inactive",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    running = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}
    salvaged = {"value": False}

    class _OneShotHungSalvage(_OneShotRetryFake):
        def __init__(self):
            super().__init__([[stale], [running]])

        def poll(self, sid, workdir):
            if self.attempt == 1:
                clock["t"] = 20.0
            return super().poll(sid, workdir)

        def partial_output(self, sid):
            if self.attempt == 1:
                return {}
            if salvaged["value"]:
                return {
                    "stdout_tail": "startup line",
                    "stderr_tail": "pod diagnostics",
                    "idle_s": 2.0,
                    "output_bytes": 200,
                }
            return {"stdout_tail": "startup line", "stderr_tail": "", "idle_s": 75.0, "output_bytes": 13}

        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            salvaged["value"] = True
            return None

    fake = _OneShotHungSalvage()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "time", lambda: clock["t"])
    monkeypatch.setattr(agent_step.cancellation, "wait", lambda delay, **_k: clock.__setitem__("t", clock["t"] + delay))
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",
        "prompt": "hello",
        "model": "m",
        "timeout": 100,
        "retries": 2,
    }
    res = agent_step._step_agent(ctx, step, lambda _m: None)
    assert salvaged["value"] is True
    assert res["ok"] is False and res["status"] == "timeout"
    assert fake.attempt == 2 and res["failure_kind"] == "transient"


def test_agent_one_shot_healthy_retry_ignores_salvage_duration(monkeypatch):
    """Salvage time after the deadline is not silence: a retry still printing right up to the
    deadline stays `outcome`, even when the takeover runs longer than the recent-progress window
    (#384)."""
    clock = {"t": 0.0}
    stale = {
        "status": "failed",
        "retryable": True,
        "stale": True,
        "text": "hang inactive",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    running = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}
    salvaged = {"value": False}

    class _OneShotWorkingSalvage(_OneShotRetryFake):
        def __init__(self):
            super().__init__([[stale], [running]])

        def poll(self, sid, workdir):
            if self.attempt == 1:
                clock["t"] = 20.0
            return super().poll(sid, workdir)

        def partial_output(self, sid):
            if self.attempt == 1:
                return {}
            if salvaged["value"]:
                return {"stdout_tail": "still working", "stderr_tail": "", "idle_s": 60.0, "output_bytes": 1200}
            return {"stdout_tail": "still working", "stderr_tail": "", "idle_s": 0.5, "output_bytes": 1000}

        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            salvaged["value"] = True
            clock["t"] += 60.0
            return None

    fake = _OneShotWorkingSalvage()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "time", lambda: clock["t"])
    monkeypatch.setattr(agent_step.cancellation, "wait", lambda delay, **_k: clock.__setitem__("t", clock["t"] + delay))
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",
        "prompt": "hello",
        "model": "m",
        "timeout": 100,
        "retries": 2,
    }
    res = agent_step._step_agent(ctx, step, lambda _m: None)
    assert salvaged["value"] is True
    assert res["ok"] is False and res["status"] == "timeout"
    assert fake.attempt == 2 and res["failure_kind"] == "outcome"


def test_agent_timeout_reports_usage(monkeypatch):
    """A timeout also consumed tokens/costs — they land in the step result."""
    running = {"status": "running", "text": "x", "tokens": {"input": 100, "output": 20}, "cost": 0.5, "tools": []}
    res, _ = _run(monkeypatch, [running])
    assert res["ok"] is False
    assert res["usage"]["prompt_tokens"] == 100
    assert res["usage"]["completion_tokens"] == 20
    assert res["usage"]["total_tokens"] == 120
    assert res["usage"]["cost_usd"] == 0.5


def test_agent_failed_reports_usage(monkeypatch):
    failed = {"status": "failed", "text": "LLM 500", "tokens": {"input": 7, "output": 1}, "cost": 0.1, "tools": []}
    res, _, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed]]))
    assert res["ok"] is False
    assert res["usage"]["total_tokens"] == 8


def test_agent_retry_accumulates_usage_of_discarded_attempts(monkeypatch):
    """Consumption of a failed, restarted attempt is not lost."""
    failed = {"status": "failed", "retryable": True, "text": "x", "tokens": {"input": 10, "output": 2}, "cost": 0.2}
    done = {"status": "done", "text": "ok", "tokens": {"input": 5, "output": 3}, "cost": 0.3, "tools": []}
    res, _, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [done]]))
    assert res["ok"] is True
    assert res["usage"]["prompt_tokens"] == 15
    assert res["usage"]["completion_tokens"] == 5
    assert res["usage"]["cost_usd"] == pytest.approx(0.5)


def test_session_failed_reports_exit_and_stderr_tail(monkeypatch):
    """Crashed one-shot CLI: exit code with signal name in the summary, the stderr tail redacted,
    as `output` and in the run log — that is where the cause is, not in the cropped `text`."""
    planted = "super-secret-value-123"
    monkeypatch.setattr(secrets, "_env_secrets", [planted])
    lines: list[str] = []
    last = {
        "status": "failed",
        "text": "=" * 60 + "\nBun v1.4.4",
        "exit_code": 134,
        "stderr_tail": f"token {planted}\npanic(main thread): Segmentation fault at address 0x10",
    }
    res = agent_step._session_failed(last, "claude_code-abc", {"model": "m"}, lines.append)
    assert res["ok"] is False
    assert "(exit 134 (SIGABRT))" in res["summary"]
    assert res["exit_code"] == 134
    assert res["output"].endswith("Segmentation fault at address 0x10")
    assert planted not in res["output"] and "[REDACTED]" in res["output"]
    assert "    panic(main thread): Segmentation fault at address 0x10" in lines
    assert not any(planted in line for line in lines)


def test_session_failed_without_exit_info_keeps_old_shape():
    """Backends without exit info (opencode serve): summary as before, no output/exit_code."""
    lines: list[str] = []
    res = agent_step._session_failed({"status": "failed", "text": "boom"}, "s1", {}, lines.append)
    assert res["summary"] == "agent session failed: boom (session s1)"
    assert "exit_code" not in res and "output" not in res
    assert lines == []


def test_session_failed_emits_stdout_tail():
    """#427/ADR 0081/#466: a stale/failed one-shot session's partial stdout/stderr and
    liveness reach the run log; stderr stays the preferred base of the record `output`,
    with the liveness counts and pod diagnostics appended (no typed fields, #472)."""
    lines: list[str] = []
    last = {
        "status": "failed",
        "retryable": True,
        "text": "hang inactive",
        "stdout_tail": "last JSONL event before the hang",
        "stderr_tail": "panic at the end",
        "idle_s": 901.0,
        "output_bytes": 42,
        "execution_diagnostics": "fab-exec-x:\nphase=Failed\nsandbox: restartCount=0; state.terminated reason=OOMKilled exitCode=137",
    }
    res = agent_step._session_failed(last, "opencode-abc", {"model": "m"}, lines.append)
    joined = "\n".join(lines)
    assert "agent stdout (end):" in joined and "last JSONL event before the hang" in joined
    assert "agent stderr (end):" in joined and "panic at the end" in joined
    assert "agent partial output: 42 bytes, idle 901s" in joined
    assert "agent execution diagnostics:" in joined and "OOMKilled" in joined and "restartCount=0" in joined
    assert res["output"].startswith("panic at the end")  # stderr preferred base of `output`
    assert "partial output: 42 bytes, idle 901s" in res["output"]
    assert "execution_diagnostics:" in res["output"] and "OOMKilled" in res["output"]
    assert res["failure_kind"] == "transient"  # retryable stale session
    # Evidence rides the record `output` text; no typed evidence fields (#472).
    assert "pod_diagnostics" not in res and "execution_diagnostics" not in res
    assert "idle_s" not in res and "output_bytes" not in res


def test_session_failed_stdout_only_becomes_output_without_stderr():
    """No stderr: the flushed stdout tail is the evidence that lands in `output`."""
    lines: list[str] = []
    last = {"status": "failed", "text": "boom", "stdout_tail": "only-stdout-evidence"}
    res = agent_step._session_failed(last, "s1", {}, lines.append)
    assert res["output"] == "only-stdout-evidence"
    assert any("only-stdout-evidence" in line for line in lines)


def test_session_failed_prose_failure_prefers_model_output_over_stdout_tail():
    """A real opencode_cli prose failure carries `stdout_tail` (raw JSONL events,
    attached by `poll`). The record `output` must still start with the extracted
    model prose — pr_review's verdict salvage parses it from there and cannot parse
    concatenated JSONL — while the JSONL tail still reaches the run log."""
    from fabrikant.steps.review import _parse_verdict

    lines: list[str] = []
    prose = '{"verdict": "approved", "findings": [], "summary": "looks good"}'
    jsonl_tail = json.dumps({"type": "text", "part": {"type": "text", "text": prose}})
    last = {
        "status": "failed",
        "text": prose,
        "exit_code": 1,
        "stderr_tail": "",
        "stdout_tail": jsonl_tail,
        "idle_s": 1.0,
        "output_bytes": 123,
        "model_output": prose,
        "prose_failure": True,
    }
    res = agent_step._session_failed(last, "opencode-abc", {}, lines.append)
    assert res["prose_failure"] is True
    assert res["output"].startswith(prose)
    assert _parse_verdict(res["output"]) is not None  # verdict salvage survives the stdout tail
    assert any(jsonl_tail in line for line in lines)  # … but the JSONL still reaches the run log


def test_session_failed_truncated_text_is_marked_and_starts_at_a_word():
    """A text longer than the failure budget is cut with a leading ellipsis that
    starts at a word boundary — the summary must not begin mid-word (observed:
    '…rs, message keys, and a changelog entry')."""
    text = "x" * 20 + " " + "word " * 100 + "final tail sentence"
    res = agent_step._session_failed({"status": "failed", "text": text}, "s1", {}, lambda _lines: None)
    assert res["summary"].startswith("agent session failed: …")
    frag = res["summary"].split(": ", 1)[1].removesuffix(" (session s1)")
    first_word = frag[1:].split(" ")[0]
    assert first_word == "word"  # snapped to a word boundary, no mid-word fragment
    assert frag.endswith("final tail sentence")
    assert len(frag) <= agent_step._FAILURE_TEXT_CHARS


def test_failure_tail_keeps_a_text_within_the_budget_whole():
    text = "a" * agent_step._FAILURE_TEXT_CHARS
    assert agent_step._failure_tail(text) == text  # no ellipsis, no lost character


def test_failure_tail_without_a_nearby_space_cuts_mid_word():
    """A word boundary that would drop most of the budget is ignored; the cut stays marked."""
    tail = agent_step._failure_tail("x" * 500 + " end", budget=50)
    assert tail.startswith("…x") and tail.endswith(" end") and len(tail) == 50


def test_session_failed_context_exhausted_warns_as_outcome():
    """Context window full: warning in the log, class `outcome` (no retry)."""
    lines: list[str] = []
    last = {"status": "failed", "text": "API Error: 400 Prompt is too long", "stderr_tail": ""}
    res = agent_step._session_failed(last, "s1", {}, lines.append)
    assert res["failure_kind"] == "outcome"
    assert any("Kontextfenster erschöpft (session s1)" in line for line in lines)


def test_session_failed_context_phrase_in_echoed_prompt_is_not_exhaustion():
    """Regression: codex echoes the prompt to stderr — a prompt mentioning the context window must not
    turn an auth error into `outcome`; the stderr tail stays in the log/record."""
    lines: list[str] = []
    tail = "user\nKeep the change small, the context window is full of old notes.\nERROR: 401 Unauthorized"
    last = {"status": "failed", "text": "401 Unauthorized", "exit_code": 1, "stderr_tail": tail}
    res = agent_step._session_failed(last, "s1", {}, lines.append)
    assert res["failure_kind"] != "outcome"
    assert not any("Kontextfenster" in line for line in lines)
    assert "context window is full" in res["output"]


def test_session_failed_other_errors_do_not_warn_about_context():
    lines: list[str] = []
    res = agent_step._session_failed({"status": "failed", "text": "boom"}, "s1", {}, lines.append)
    assert res["failure_kind"] == "unknown"
    assert not any("Kontextfenster" in line for line in lines)


def test_session_failed_prose_failure_is_outcome_with_end_of_output():
    """Exit ≠ 0 without an error event, but the model delivered prose: class `outcome` (not
    `unknown` — the agent step restarts it, pr_review can retry the verdict), the prose end goes
    into `output`, and the failure text is cut ONCE, at the end (no mid-word fragment from a
    double cut)."""
    lines: list[str] = []
    prose = "A" * 400 + "\nthe review concludes the PR looks good"
    last = {
        "status": "failed",
        "text": prose,
        "exit_code": 1,
        "stderr_tail": "",
        "model_output": prose,
        "prose_failure": True,
    }
    res = agent_step._session_failed(last, "opencode-abc", {}, lines.append)
    assert res["failure_kind"] == "outcome"
    assert res["prose_failure"] is True
    assert res["output"].endswith("the review concludes the PR looks good")
    assert "the review concludes the PR looks good" in res["summary"]
    body = res["summary"].split(": ", 1)[1].rsplit(" (session", 1)[0]
    assert len(body) <= 300 and body.endswith("the review concludes the PR looks good")


@pytest.mark.parametrize("running_polls", [1, 7])
def test_agent_poll_interval_backs_off_to_the_maximum(monkeypatch, running_polls):
    """A quick session ends the step after one short pause; a long one doubles up to the maximum."""
    running = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}
    done = {**running, "status": "done", "text": "ok"}
    fake = _FakeBackend([running] * running_polls + [done])
    sleeps: list[float] = []
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", sleeps.append)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {"name": "agent", "backend": "claude_code", "prompt": "hello", "model": "m"}
    assert agent_step._step_agent(ctx, step, lambda m: None)["ok"] is True
    low, high = agent_step._POLL_INTERVAL_MIN_S, agent_step._POLL_INTERVAL_MAX_S
    assert sleeps == [min(high, low * 2**n) for n in range(running_polls)]
    assert running_polls == 1 or sleeps[-1] == high


@pytest.mark.parametrize(("first_status", "observed"), [("running", 1), ("done", 0)])
def test_agent_ttft_only_from_a_running_poll(monkeypatch, first_status, observed):
    """Output first seen on the terminal poll would time the whole session, not the first token."""
    seen: list[float] = []
    monkeypatch.setattr(agent_step.metrics, "observe_agent_time_to_first_token", lambda *a: seen.append(a[-1]))
    monkeypatch.setattr(agent_step.time, "sleep", lambda _s: None)
    done = {"status": "done", "text": "hi", "tokens": {"input": 1, "output": 1}, "cost": 0.0, "tools": []}
    fake = _FakeBackend([{**done, "status": first_status}, done])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    step = {"name": "agent", "backend": "opencode", "prompt": "hi", "endpoint": "http://e", "model": "ollama/m"}
    res = agent_step._step_agent({"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}, step, lambda m: None)
    assert res["ok"] is True
    assert len(seen) == observed


class _StepLog:
    """Minimal run-log double: the agent step only calls `event`."""

    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def event(self, kind, **fields):
        self.events.append((kind, fields))


class _ScriptedBackend:
    """Per attempt a list of `(poll, transcript)` frames; the last frame repeats."""

    def __init__(self, attempts):
        self._attempts = [list(a) for a in attempts]
        self.attempt = 0
        self._frame: tuple = ({}, [])

    def health(self):
        return True

    def diagnose(self):
        return None

    def create_task(self, workdir, title, permissions=None):
        self.attempt += 1
        return f"ses_{self.attempt}"

    def send_prompt(self, sid, prompt, workdir):
        pass

    def poll(self, sid, workdir):
        seq = self._attempts[self.attempt - 1]
        self._frame = seq.pop(0) if len(seq) > 1 else seq[0]
        return self._frame[0]

    def transcript(self, sid, workdir):
        return self._frame[1]

    def cancel(self, sid, workdir):
        pass


def _tool_calls_for(monkeypatch, model, attempts, tool):
    """Runs the agent step against scripted frames and returns the `tool` call count for `model`."""
    from fabrikant import metrics

    fake = _ScriptedBackend(attempts)
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent_step.time, "time", lambda: 0.0)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd", "log": _StepLog()}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": model,
        "timeout": 100,
        "retries": 2,
    }
    res = agent_step._step_agent(ctx, step, lambda m: None)
    count = metrics.AGENT_TOOL_CALLS_TOTAL.value(backend="opencode", model=model, tool=tool)
    return res, count


def _tool_part(name):
    return {"type": "tool", "text": json.dumps({"name": name}), "state": {"status": "completed"}}


def test_agent_tool_calls_counted_once_across_running_polls_and_terminal_flush(monkeypatch):
    """Transcript path: a message seen on several polls (running, then the terminal flush) counts once."""
    running = {"status": "running", "text": "", "tokens": {}, "tools": []}
    done = {"status": "done", "text": "ok", "tokens": {"input": 1, "output": 1}, "tools": ["bash-once"]}
    first = [_msg("tool-calls", _tool_part("bash-once")), _msg("tool-calls", {"type": "text", "text": "x"})]
    res, n = _tool_calls_for(monkeypatch, "m-once", [[(running, first), (running, first), (done, first)]], "bash-once")
    assert res["ok"] is True
    assert n == 1


def test_agent_tool_calls_fallback_then_transcript_does_not_double_count(monkeypatch):
    """Fallback counting (backend without transcript) must not count again once a transcript shows the same call."""
    tools = ["bash-fb"]
    calls = [{"tool": "bash-fb"}]
    p1 = {"status": "running", "text": "", "tokens": {}, "tools": tools, "tool_calls": calls}
    transcript = [_msg("stop", _tool_part("bash-fb"))]
    p2 = dict(p1)
    done = {**p1, "status": "done", "text": "ok"}
    res, n = _tool_calls_for(monkeypatch, "m-fb", [[(p1, []), (p2, transcript), (done, transcript)]], "bash-fb")
    assert res["ok"] is True
    assert n == 1


def test_agent_tool_calls_counted_per_attempt_across_retries(monkeypatch):
    """Each attempt is a new session: its tool calls count again (they were really executed)."""
    failed = {"status": "failed", "retryable": True, "text": "boom", "tokens": {}, "tools": ["bash-rt"]}
    done = {"status": "done", "text": "ok", "tokens": {"input": 1, "output": 1}, "tools": ["bash-rt"]}
    t1 = [_msg("stop", _tool_part("bash-rt"))]
    res, n = _tool_calls_for(monkeypatch, "m-rt", [[(failed, t1)], [(done, t1)]], "bash-rt")
    assert res["ok"] is True
    assert n == 2


def test_agent_exception_aborts_session_and_ignores_cancel_failure(monkeypatch):
    """An exception mid-run aborts the session; a failing cancel must not mask the original exception."""
    failed = {"status": "failed", "text": "boom", "tokens": {}, "tools": []}
    fake = _FakeBackend([failed])
    cancels: list[str] = []

    def broken_cancel(sid, workdir):
        cancels.append(sid)
        raise RuntimeError("cancel failed")

    fake.cancel = broken_cancel
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": 1,
    }
    with pytest.raises(RuntimeError, match="cancel failed"):
        agent_step._step_agent(ctx, step, lambda m: None)
    assert cancels == ["ses_fake", "ses_fake"]


@pytest.mark.parametrize("connection_auth", [False, True])
def test_auth_failure_is_logged_and_not_retried(monkeypatch, connection_auth):
    """Issue #543: an auth failure names the fix and is never restarted; a connection secret
    failure points to the connection instead of the server's Claude variables."""
    from fabrikant.runmodel import FailureKind

    events = []
    calls = []
    hint = (
        "Claude Code authentication failed with the connection's secret; update the agent connection's secret"
        if connection_auth
        else "Claude Code authentication failed; re-login Claude Code or set ANTHROPIC_API_KEY"
    )

    class AuthBackend:
        name = "claude_code"
        extra_env = {}
        result_refs = ()
        retry_rejected_result = True

        def health(self):
            return True

        def create_task(self, *a):
            calls.append(a)
            return "s1"

        def send_prompt(self, *a):
            pass

        def poll(self, *a):
            return {
                "status": "failed",
                "text": hint,
                "failure_kind": "auth",
                **({"connection_auth": True} if connection_auth else {}),
            }

        def transcript(self, *a):
            return []

        def cancel(self, *a):
            pass

    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.setattr(agent_step, "known_backends", lambda: ["claude_code"])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a: AuthBackend())
    step = {"name": "agent", "type": "agent", "backend": "claude_code", "model": "opus", "prompt": "hi", "retries": 2}
    res = agent_step._step_agent_backend(
        {"project": "p", "run_id": "r", "spec_path": "/tmp"}, step, events.append, "claude_code", "hi"
    )
    assert res["ok"] is False and res["failure_kind"] == FailureKind.AUTH.value
    assert len(calls) == 1  # no retry
    log = "\n".join(events)
    if connection_auth:
        assert "agent authentication failed with the connection's secret" in log
        assert "ANTHROPIC_API_KEY" not in log
    else:
        assert "re-login Claude Code or set ANTHROPIC_API_KEY" in log


def _agent_run(ctx: dict) -> agent_step._AgentRun:
    """An `_AgentRun` for the helper tests; its backend is never called."""
    return agent_step._AgentRun(
        be=None,  # pyright: ignore[reportArgumentType]
        backend_name="fake",
        model="m",
        ctx=ctx,
        sname="agent",
        permissions=None,
        emit=lambda _line: None,
        prompt="p",
        billing=agent_step.Billing.UNKNOWN,
        identity_role="",
        stale_after=0,
        workdir=".",
        timeout=1,
        max_retries=0,
        deadline=float("inf"),
    )


@pytest.mark.parametrize(
    ("ctx", "cancelable", "waited_for"),
    [
        ({"project": "p", "run_id": "r"}, True, ("p", "r")),
        ({"run_id": "r"}, False, (None, "r")),
        ({}, False, (None, None)),
    ],
)
def test_agent_run_cancel_needs_project_and_run(monkeypatch, ctx, cancelable, waited_for):
    waits = []
    monkeypatch.setattr(agent_step.cancellation, "requested", lambda project, run_id: True)
    monkeypatch.setattr(
        agent_step.cancellation, "wait", lambda delay, *, project, run_id: waits.append((delay, project, run_id))
    )
    run = _agent_run(ctx)
    assert run.cancelable is cancelable
    assert run.cancel_requested() is cancelable
    run.wait(3)
    assert waits == [(3, *waited_for)]


def test_cancel_while_waiting_flushes_the_session(monkeypatch):
    """A cancel request between two polls stops the backend session before RunCanceled leaves the step."""

    def canceled(_delay, **_kwargs):
        raise agent_step.cancellation.RunCanceled()

    flushed = []
    monkeypatch.setattr(agent_step.cancellation, "wait", canceled)
    monkeypatch.setattr(agent_step, "_cancel_and_flush_agent", lambda _be, sid, *_args: flushed.append(sid))
    attempt = agent_step._AgentAttempt(
        0, "ses_1", 0.0, agent_step._ToolCallCounter("fake", "m"), agent_step._Progress(started=0.0)
    )
    with pytest.raises(agent_step.cancellation.RunCanceled):
        agent_step._wait_in_attempt(_agent_run({"project": "p", "run_id": "r"}), attempt, 1)
    assert flushed == ["ses_1"]


# ---------------------------------------------------------------- Copilot structured session.error events
def _copilot_event(error_type=None, error_code=None, status_code=None, message="failed"):
    data = {"message": message}
    if error_type is not None:
        data["errorType"] = error_type
    if error_code is not None:
        data["errorCode"] = error_code
    if status_code is not None:
        data["statusCode"] = status_code
    stream = (
        json.dumps({"type": "session.start", "data": {"sessionId": "s1"}})
        + "\n"
        + json.dumps({"type": "session.error", "data": data})
        + "\n"
        + json.dumps({"type": "result", "exitCode": 1, "usage": {}})
        + "\n"
    )
    from fabrikant.backends.copilot import CopilotBackend

    return CopilotBackend()._parse(stream, "", 1)


@pytest.mark.parametrize(
    ("error_type", "kind"),
    [
        ("quota", "environment"),
        ("authentication", "auth"),
        ("authorization", "environment"),
        ("policy", "environment"),
        ("context_limit", "outcome"),
    ],
)
def test_agent_copilot_structured_error_kind_no_restart(monkeypatch, error_type, kind):
    failed = _copilot_event(error_type, message="provider rejected the request")
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [failed]]))
    assert res["ok"] is False
    assert res["failure_kind"] == kind
    assert fake.attempt == 1  # environment/auth/outcome never restart


def test_agent_copilot_quota_message_stays_visible(monkeypatch):
    failed = _copilot_event("quota", message="You have exceeded your monthly quota")
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed]]))
    assert res["failure_kind"] == "environment"
    assert "You have exceeded your monthly quota" in res["summary"]
    assert fake.attempt == 1


def test_agent_copilot_short_rate_limit_restarts(monkeypatch):
    failed = _copilot_event("rate_limit", message="You have exceeded your monthly quota")
    done = {"status": "done", "text": "ok", "tokens": {}, "cost": 0, "tools": []}
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [done]]))
    assert res["ok"] is True and fake.attempt == 2
    assert "Retry" in "\n".join(emits)


def test_agent_copilot_long_window_rate_limit_does_not_restart(monkeypatch):
    failed = _copilot_event("rate_limit", "user_weekly_rate_limited", message="Weekly limit reached")
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [failed]]))
    assert res["failure_kind"] == "environment"
    assert fake.attempt == 1


def test_agent_copilot_status_401_is_auth_without_restart(monkeypatch):
    failed = _copilot_event("query", status_code=401, message="bad token")
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [failed]]))
    assert res["failure_kind"] == "auth"
    assert fake.attempt == 1


def test_agent_timeout_cancel_during_salvage_raises_run_canceled(monkeypatch):
    """A cancel request that arrives during the timeout takeover ends the run as canceled."""
    canceled = {"value": False}

    class _SalvageBackend(_FakeBackend):
        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            canceled["value"] = True
            return None

    fake = _SalvageBackend([{"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent_step.cancellation, "requested", lambda project, run_id, **_kw: canceled["value"])
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": 1,
    }
    with pytest.raises(agent_step.cancellation.RunCanceled):
        agent_step._step_agent(ctx, step, lambda m: None)


class _CancelStore:
    """Mutable run-store record for a real CancelToken (only what check() reads)."""

    def __init__(self):
        self.cancel_at: str | None = None

    def get_record(self, run_id: str, project: str) -> dict:
        record = {"id": run_id, "status": "running"}
        if self.cancel_at is not None:
            record["cancel_requested_at"] = self.cancel_at
        return record


def _cancel_attempt() -> agent_step._AgentAttempt:
    attempt = agent_step._AgentAttempt(
        0, "ses_1", 0.0, agent_step._ToolCallCounter("fake", "m"), agent_step._Progress(started=0.0)
    )
    attempt.state.last = {
        "status": "failed",
        "retryable": True,
        "stale": True,
        "text": "hang inactive",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    return attempt


def test_takeover_cancel_check_before_host_apply_is_not_throttled(monkeypatch):
    """A cancel requested 0.1 s after a previous (throttled) check is seen before the host apply."""
    store = _CancelStore()
    monkeypatch.setattr(agent_step.cancellation, "STORE", store)

    class _Backend(_FakeBackend):
        checked_before_apply = False
        host_applied = False

        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            assert cancel_requested is not None
            self.checked_before_apply = cancel_requested()
            if not self.checked_before_apply:
                self.host_applied = True
            return None

    fake = _Backend([{"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}])
    run = _agent_run({"project": "p", "run_id": "r1", "workdir": "/tmp/wd"})
    run.be = fake  # pyright: ignore[reportAttributeAccessIssue]
    attempt = _cancel_attempt()
    attempt.state.last = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}
    with agent_step.cancellation.active("p", "r1") as token:
        assert token.check() is False  # unfiltered previous check: records the poll timestamp
        time.sleep(0.1)
        store.cancel_at = "2026-12-25T00:00:00Z"
        with pytest.raises(agent_step.cancellation.RunCanceled):
            agent_step._attempt_timeout(run, attempt)
    assert fake.checked_before_apply is True and fake.host_applied is False


def test_takeover_cancel_check_after_host_apply_is_not_throttled(monkeypatch):
    """A cancel requested 0.1 s after the pre-apply check is seen after the host apply."""
    store = _CancelStore()
    monkeypatch.setattr(agent_step.cancellation, "STORE", store)

    class _Backend(_FakeBackend):
        checked_before_apply: bool | None = None
        host_applied = False

        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            assert cancel_requested is not None
            self.checked_before_apply = cancel_requested()
            self.host_applied = True
            time.sleep(0.1)
            store.cancel_at = "2026-12-25T00:00:00Z"
            return None

    fake = _Backend([])
    run = _agent_run({"project": "p", "run_id": "r1", "workdir": "/tmp/wd"})
    run.be = fake  # pyright: ignore[reportAttributeAccessIssue]
    with agent_step.cancellation.active("p", "r1"), pytest.raises(agent_step.cancellation.RunCanceled):
        agent_step._attempt_failed(run, _cancel_attempt())
    assert fake.checked_before_apply is False and fake.host_applied is True


def test_agent_stale_salvage_cancel_during_takeover_raises_run_canceled(monkeypatch):
    """The stale-session salvage path honours a cancel that arrives during the takeover too."""
    canceled = {"value": False}

    class _StaleSalvageBackend(_RetryFakeBackend):
        def __init__(self):
            super().__init__(
                [
                    [
                        {
                            "status": "failed",
                            "retryable": True,
                            "stale": True,
                            "text": "hang inactive",
                            "tokens": {},
                            "cost": 0,
                            "tools": [],
                        }
                    ]
                ]
            )
            self.salvaged = 0

        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            self.salvaged += 1
            canceled["value"] = True
            return None

    fake = _StaleSalvageBackend()
    monkeypatch.setattr(agent_step.cancellation, "requested", lambda project, run_id, **_kw: canceled["value"])
    with pytest.raises(agent_step.cancellation.RunCanceled):
        _run_retry(monkeypatch, fake, {"retries": 0})
    assert fake.salvaged == 1


def test_agent_timeout_cancel_during_salvage_flushes_transcript_and_records_usage(monkeypatch):
    """Before RunCanceled, the timeout takeover flushes the transcript and logs usage/cost."""
    canceled = {"value": False}
    transcript = [{"info": {"finish": None}, "parts": [{"type": "text", "text": "partial timeout output"}]}]

    class _SalvageBackend(_FakeBackend):
        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            canceled["value"] = True
            return None

    running = {
        "status": "running",
        "text": "still working",
        "tokens": {"input": 11, "output": 7},
        "cost": 0.4,
        "tools": [],
    }
    fake = _SalvageBackend([running], transcript=transcript)
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent_step.cancellation, "requested", lambda project, run_id, **_kw: canceled["value"])
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    log = _StepLog()
    emits: list[str] = []
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd", "log": log}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": 1,
    }
    with pytest.raises(agent_step.cancellation.RunCanceled):
        agent_step._step_agent(ctx, step, emits.append)
    assert any("partial timeout output" in line for line in emits)
    assert any(kind == "message" and "partial timeout output" in fields.get("text", "") for kind, fields in log.events)
    costs = [fields for kind, fields in log.events if kind == "cost"]
    assert costs and costs[-1]["tokens_in"] == 11 and costs[-1]["tokens_out"] == 7
    assert costs[-1]["cost_usd"] == pytest.approx(0.4)


def test_agent_stale_salvage_cancel_records_cost_and_evidence_before_raising(monkeypatch):
    """The stale takeover records usage and emits partial evidence before RunCanceled."""
    canceled = {"value": False}

    class _Backend(_FakeBackend):
        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            canceled["value"] = True
            return None

    fake = _Backend([])
    monkeypatch.setattr(agent_step.cancellation, "requested", lambda project, run_id, **_kw: canceled["value"])
    log = _StepLog()
    run = _agent_run({"project": "p", "run_id": "r1", "workdir": "/tmp/wd", "log": log})
    run.be = fake  # pyright: ignore[reportAttributeAccessIssue]
    emits: list[str] = []
    run.emit = emits.append
    attempt = _cancel_attempt()
    attempt.state.last = {
        "status": "failed",
        "retryable": True,
        "stale": True,
        "text": "hang inactive",
        "tokens": {"input": 9, "output": 4},
        "cost": 0.2,
        "stdout_tail": "partial stale work",
        "tools": [],
    }
    with pytest.raises(agent_step.cancellation.RunCanceled):
        agent_step._attempt_failed(run, attempt)
    costs = [fields for kind, fields in log.events if kind == "cost"]
    assert costs and costs[-1]["tokens_in"] == 9 and costs[-1]["tokens_out"] == 4
    assert costs[-1]["cost_usd"] == pytest.approx(0.2)
    assert any("partial stale work" in line for line in emits)


def test_agent_timeout_salvages_sandbox_work_and_logs_failure_warning(monkeypatch):
    """The timeout path asks a one-shot backend to salvage its sandbox work; a salvage warning is
    logged while the failure class and timeout message stay as before (issue #1077)."""
    emits: list[str] = []

    class _SalvageBackend(_FakeBackend):
        salvaged = 0

        def salvage_timeout(self, sid, workdir, cancel_requested=None):
            self.salvaged += 1
            return "sandbox: the result did not come back in time — its work was discarded"

    fake = _SalvageBackend([{"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": 1,
    }
    res = agent_step._step_agent(ctx, step, emits.append)
    assert fake.salvaged == 1 and not fake.cancelled
    assert any("the result did not come back in time" in line for line in emits)
    assert res["ok"] is False and res["summary"].startswith("agent timeout after 1s (session ses_fake)")


def test_agent_timeout_stubborn_process_is_stopped_within_grace_and_sandbox_removed(monkeypatch):
    """A fake agent ignoring SIGTERM cannot keep the step running: after the step timeout the
    salvage grace stays bounded, the process is killed, and the execution is discarded."""
    import contextlib
    import os
    import signal
    import subprocess
    import sys

    from fabrikant import procs
    from fabrikant.backends import _oneshot
    from fabrikant.backends._oneshot import _PipeDrain

    monkeypatch.setattr(_oneshot, "SALVAGE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(_oneshot, "STOP_AGENT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(_oneshot, "_SALVAGE_STOP_SETTLE_S", 0.05)
    monkeypatch.setattr(_oneshot, "_CANCEL_DRAIN_JOIN_S", 0.05)
    monkeypatch.setattr(_oneshot, "_WAIT_POLL_S", 0.01)
    monkeypatch.setattr(agent_session, "_POLL_INTERVAL_MIN_S", 0.05)
    monkeypatch.setattr(agent_session, "_POLL_INTERVAL_MAX_S", 0.05)

    class _StubbornExecution:
        def __init__(self, proc):
            self.proc = proc
            self.calls: list[str] = []
            self.alive = True

        def stop_agent(self, timeout):
            self.calls.append("stop_agent")
            # The entrypoint signals TERM; the fake agent ignores it and stays alive.
            with contextlib.suppress(OSError):
                os.killpg(self.proc.pid, signal.SIGTERM)

        def finish_sandbox(self):
            self.calls.append("finish_sandbox")
            self.alive = False
            return False

        def finish_host(self):
            self.calls.append("finish_host")

        def discard(self):
            self.calls.append("discard")
            if self.alive:
                with contextlib.suppress(OSError):
                    os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait(timeout=5)
            self.alive = False

        def diagnostics(self):
            return ""

    class _StubbornCli(agent_step.OneShotCliBackend):
        name = "stubborn"

        def __init__(self):
            super().__init__()
            self.execution: _StubbornExecution | None = None

        def health(self):
            return True

        def diagnose(self):
            return None

        def create_task(self, workdir, title, permissions=None):
            sid = "stubborn-1"
            self._sessions[sid] = {"proc": None, "workdir": workdir, "started": time.time()}
            return sid

        def send_prompt(self, session_id, prompt, workdir):
            s = self._sessions[session_id]
            script = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
            proc = subprocess.Popen(
                [sys.executable, "-c", script],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            procs.track(proc)
            self.execution = _StubbornExecution(proc)
            s.update(proc=proc, drain=_PipeDrain(proc), execution=self.execution, isolated=True)

        def _parse(self, out, err, returncode):
            return {"status": "done", "text": "", "tokens": {}, "cost": 0, "tools": []}

    fake = _StubbornCli()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    timeout = 1
    grace = 0.2 + 0.05 + 0.05
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": timeout,
    }
    started = time.monotonic()
    try:
        res = agent_step._step_agent({"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}, step, lambda _m: None)
        elapsed = time.monotonic() - started
        assert res["ok"] is False and res["status"] == "timeout"
        assert elapsed <= timeout + grace + 2.0
        assert fake.execution is not None
        assert "stop_agent" in fake.execution.calls and "discard" in fake.execution.calls
        assert fake.execution.alive is False
        proc = fake._sessions["stubborn-1"]["proc"]
        assert proc.poll() is not None
    finally:
        proc = fake._sessions.get("stubborn-1", {}).get("proc")
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        if fake.execution is not None and fake.execution.alive:
            fake.execution.discard()
