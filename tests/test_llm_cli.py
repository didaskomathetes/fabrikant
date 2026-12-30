"""CLI LLM provider: registry parsing, argv without tools, poll loop, complete() dispatch."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path

import pytest

from fabrikant import llm, llm_cli, sandbox
from fabrikant.backends._oneshot import OneShotCliBackend
from fabrikant.runmodel import FailureKind


@pytest.fixture(autouse=True)
def _egress_proxy_running(monkeypatch):
    """The CLI provider mechanics are mocked here; the egress preflight is covered in test_egress_ensure.py."""
    monkeypatch.setattr("fabrikant.egress.ensure_running", lambda *a, **k: "running")


@pytest.fixture
def clean_llm_env(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith("FABRIKANT_LLM"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(llm, "_ACTIVE_FILE", tmp_path / "active_llm")
    monkeypatch.setattr(llm_cli, "_WORKDIR", tmp_path / "llm-cli")
    llm.reset_cache()
    yield
    llm.reset_cache()


# ---------------------------------------------------------------- Registry
def test_cli_provider_listed(clean_llm_env, monkeypatch):
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "claude,copilot")
    monkeypatch.setenv("FABRIKANT_LLM_CLAUDE_CLI", "claude")
    monkeypatch.setenv("FABRIKANT_LLM_CLAUDE_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("FABRIKANT_LLM_COPILOT_CLI", "copilot")
    monkeypatch.setenv("FABRIKANT_LLM_COPILOT_MODEL", "gpt-5.6-luna")
    provs = {p["name"]: p for p in llm.list_providers()}
    assert provs["claude"] == {
        "name": "claude",
        "url": "",
        "cli": "claude",
        "model": "claude-sonnet-5-5",
        "key": "",
    }
    assert provs["copilot"]["cli"] == "copilot"


def test_opencode_env_provider_listed(clean_llm_env, monkeypatch):
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "free")
    monkeypatch.setenv("FABRIKANT_LLM_FREE_CLI", "opencode")
    monkeypatch.setenv("FABRIKANT_LLM_FREE_MODEL", "opencode/deepseek-v4.1-flash-free")
    assert llm.get_provider("free") == {
        "name": "free",
        "url": "",
        "cli": "opencode",
        "model": "opencode/deepseek-v4.1-flash-free",
        "key": "",
    }


def test_cli_provider_unknown_cli_skipped(clean_llm_env, monkeypatch):
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "x")
    monkeypatch.setenv("FABRIKANT_LLM_X_CLI", "rm")
    monkeypatch.setenv("FABRIKANT_LLM_X_MODEL", "m")
    assert llm.list_providers() == []


# ---------------------------------------------------------------- argv
def test_claude_chat_cmd_has_no_tools():
    cmd = llm_cli._ClaudeChat("claude-sonnet-5-5", "/tmp/sys.md")._build_cmd()
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--system-prompt-file") + 1] == "/tmp/sys.md"
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5-5"
    assert "--allowedTools" not in cmd


def test_copilot_chat_cmd_has_no_tools():
    """A name that matches no tool leaves the model none in every version; an empty `--available-tools` does so in
    copilot 1.0.129, but offers every tool in 1.0.108."""
    cmd = llm_cli._CopilotChat(model="gpt-5.6-luna")._build_cmd()
    assert cmd[cmd.index("--available-tools") + 1] == llm_cli.COPILOT_NO_TOOLS != ""
    assert "--allow-all-tools" not in cmd
    assert "--disable-builtin-mcps" in cmd and "--no-custom-instructions" in cmd


_ACCESS = llm_cli.McpAccess("http://h.example:1/api/chat/mcp", "tok-" + "a" * 40, ("get_spec", "list_runs"))


def test_copilot_chat_with_tools_offers_only_the_fabrikant_tools():
    """M4: copilot's allowlist (`--available-tools`, in the filter form `mcp:<server>-<tool>`) names exactly the
    scope's tools; the deny rules stay as a second layer, and the token is in no argument."""
    cmd = llm_cli._CopilotChat(model="m", mcp=_ACCESS)._build_cmd()
    assert cmd[:2] == ["sh", "-c"]
    available = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--available-tools"]
    assert available == ["mcp:fabrikant-get_spec,mcp:fabrikant-list_runs"]
    assert cmd[cmd.index("--allow-tool") + 1] == llm_cli.MCP_SERVER_NAME
    assert {cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--deny-tool"} == {
        "shell",
        "write",
        "read",
        "url",
        "memory",
    }
    assert "--allow-all-tools" not in cmd and "--allow-all" not in cmd
    assert not any(_ACCESS.token in arg for arg in cmd)


def test_copilot_chat_with_an_empty_scope_offers_no_tool():
    access = llm_cli.McpAccess("http://h.example:1/api/chat/mcp", "t", ())
    cmd = llm_cli._CopilotChat(model="m", mcp=access)._build_cmd()
    assert cmd[cmd.index("--available-tools") + 1] == llm_cli.COPILOT_NO_TOOLS


@pytest.mark.parametrize("tool", ["get_spec,bash", "a b", "mcp:*", ""])
def test_mcp_access_refuses_tool_names_that_would_widen_a_filter(tool):
    with pytest.raises(llm_cli.LlmCliError):
        llm_cli.McpAccess("http://h.example:1/api/chat/mcp", "t", (tool,))


# ---------------------------------------------------------------- _run
class _FakeBackend(OneShotCliBackend):
    """Poll sequence from ``states``; the last state stays put."""

    def __init__(self, states):
        super().__init__()
        self.states = list(states)
        self.prompt = None
        self.cancelled = False
        self.cancel_calls = 0

    def create_task(self, workdir, title, permissions=None):
        return "sid"

    def send_prompt(self, sid, prompt, directory):
        self.prompt = prompt

    def poll(self, sid, directory):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def cancel(self, sid, directory):
        self.cancelled = True
        self.cancel_calls += 1


def test_run_returns_terminal_result(clean_llm_env, monkeypatch):
    monkeypatch.setattr(llm_cli, "_POLL_INTERVAL_S", 0)
    be = _FakeBackend([{"status": "running"}, {"status": "done", "text": "hi"}])
    assert llm_cli._run(be, "p", "wd", 5, None)["text"] == "hi"
    assert be.prompt == "p"


def test_run_cancel_kills_cli(clean_llm_env, monkeypatch):
    monkeypatch.setattr(llm_cli, "_POLL_INTERVAL_S", 0)
    ev = threading.Event()
    ev.set()
    be = _FakeBackend([{"status": "running"}])
    with pytest.raises(llm_cli.LlmCliError, match="abgebrochen"):
        llm_cli._run(be, "p", "wd", 5, ev)
    assert be.cancelled


def test_run_timeout_kills_cli(clean_llm_env, monkeypatch):
    monkeypatch.setattr(llm_cli, "_POLL_INTERVAL_S", 0)
    be = _FakeBackend([{"status": "running"}])
    with pytest.raises(llm_cli.LlmCliError, match="Timeout"):
        llm_cli._run(be, "p", "wd", 0, None)
    assert be.cancelled


def test_run_stale_result_cancels_cli(clean_llm_env, monkeypatch):
    monkeypatch.setattr(llm_cli, "_POLL_INTERVAL_S", 0)
    stale = {"status": "failed", "stale": True, "text": "inactive for 900s"}
    be = _FakeBackend([{"status": "running"}, stale])
    result = llm_cli._run(be, "p", "wd", 5, None)
    assert result == stale
    assert be.cancel_calls == 1


# ---------------------------------------------------------------- complete
def test_complete_claude_uses_temp_system_file(clean_llm_env, monkeypatch):
    seen = {}

    def fake_run(backend, prompt, workdir, timeout, cancel_event):
        seen["sys"] = Path(backend.system_file).read_text()
        seen["path"] = backend.system_file
        seen["prompt"] = prompt
        return {"status": "done", "text": "answer", "tokens": {"input": 3, "output": 2}}

    monkeypatch.setattr(llm_cli, "_run", fake_run)
    text, tokens = llm_cli.complete("claude", "m", "SYSTEM", "USER", 10)
    assert (text, tokens) == ("answer", {"input": 3, "output": 2})
    assert seen["sys"] == "SYSTEM" and seen["prompt"] == "USER"
    assert not Path(seen["path"]).exists()  # temp file cleaned up


def test_complete_copilot_prepends_system(clean_llm_env, monkeypatch):
    seen = {}

    def fake_run(backend, prompt, workdir, timeout, cancel_event):
        seen["prompt"] = prompt
        return {"status": "done", "text": "ok"}

    monkeypatch.setattr(llm_cli, "_run", fake_run)
    assert llm_cli.complete("copilot", "m", "SYSTEM", "USER", 10) == ("ok", {})
    assert seen["prompt"].startswith("SYSTEM") and seen["prompt"].endswith("USER")


def test_complete_failed_raises(clean_llm_env, monkeypatch):
    monkeypatch.setattr(llm_cli, "_run", lambda *a: {"status": "failed", "text": "auth"})
    with pytest.raises(llm_cli.LlmCliError, match="copilot: auth"):
        llm_cli.complete("copilot", "m", "s", "u", 10)


def test_complete_keeps_the_class_the_adapter_reported(clean_llm_env, monkeypatch):
    """E.g. a CLI missing from the sandbox image: `environment`, although the text matches no pattern."""
    res = {"status": "failed", "text": "CLI 'claude' could not be started", "failure_kind": "environment"}
    monkeypatch.setattr(llm_cli, "_run", lambda *a: res)
    with pytest.raises(llm_cli.LlmCliError) as exc:
        llm_cli.complete("claude", "m", "s", "u", 10)
    assert exc.value.failure.kind is FailureKind.ENVIRONMENT


def test_complete_unknown_cli_raises():
    with pytest.raises(llm_cli.LlmCliError, match="unknown CLI"):
        llm_cli.complete("bash", "m", "s", "u", 10)


def test_registry_complete_dispatches_to_cli(monkeypatch):
    calls = {}

    def fake(cli, model, system, user, timeout, cancel_event):
        calls.update(cli=cli, model=model)
        return "txt", {"input": 4, "output": 1}

    monkeypatch.setattr(llm_cli, "complete", fake)
    prov = {"name": "claude", "url": "", "cli": "claude", "model": "default-m", "key": ""}
    res = llm.complete(prov, "s", "u", model="override-m")
    assert calls == {"cli": "claude", "model": "override-m"}
    assert res == {
        "text": "txt",
        "reasoning": None,
        "finish_reason": "stop",
        "usage": {
            "prompt_tokens": 4,
            "completion_tokens": 1,
            "total_tokens": 5,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
        },
    }


@pytest.mark.parametrize("raw", [None, {"prompt_tokens": "x"}, "broken"])
def test_usage_malformed_is_zero(raw):
    assert llm._usage(raw) == {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }


def test_complete_errors_carry_failure_kind(clean_llm_env, monkeypatch):
    """LlmCliError carries the class (ADR 0035): CLI text → fallback, unknown CLI → environment."""
    monkeypatch.setattr(llm_cli, "_run", lambda *a: {"status": "failed", "text": "429 Too Many Requests"})
    with pytest.raises(llm_cli.LlmCliError) as exc:
        llm_cli.complete("copilot", "m", "s", "u", 10)
    assert exc.value.failure.kind.value == "transient"
    with pytest.raises(llm_cli.LlmCliError) as exc:
        llm_cli.complete("bash", "m", "s", "u", 10)
    assert exc.value.failure.kind.value == "environment"


# ---------------------------------------------------------------- sandbox on (#100)
def test_sandboxed_call_gets_a_throwaway_repository(clean_llm_env, monkeypatch):
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    seen = {}

    def fake_run(backend, prompt, workdir, timeout, cancel_event):
        seen["workdir"] = Path(workdir)
        seen["head"] = subprocess.run(
            ["git", "rev-parse", "--show-toplevel", "HEAD"], cwd=workdir, check=True, capture_output=True, text=True
        ).stdout.split()
        # Relative to the repository root, which is the cwd of the CLI in the container.
        assert not os.path.isabs(backend.system_file)
        seen["system"] = (Path(workdir) / backend.system_file).read_text()
        return {"status": "done", "text": "ok"}

    monkeypatch.setattr(llm_cli, "_run", fake_run)

    assert llm_cli.complete("claude", "m", "SYSTEM", "USER", 10)[0] == "ok"

    assert seen["workdir"] != llm_cli._WORKDIR
    assert os.path.realpath(seen["head"][0]) == os.path.realpath(seen["workdir"])
    assert seen["system"] == "SYSTEM"
    assert not seen["workdir"].exists()


@pytest.mark.parametrize("error", [sandbox.SandboxError("no image"), FileNotFoundError("docker")])
def test_a_call_that_cannot_start_is_an_environment_failure(clean_llm_env, monkeypatch, error):
    def fail(*_args):
        raise error

    monkeypatch.setattr(llm_cli, "_run", fail)

    with pytest.raises(llm_cli.LlmCliError, match=f"copilot: {error}") as exc:
        llm_cli.complete("copilot", "m", "s", "u", 10)

    assert exc.value.failure.kind.value == "environment"


# ---------------------------------------------------------------- opencode
# JSONL of `opencode run --format json` (2.x, packages/cli/src/run/noninteractive.ts: `emit` writes
# `{type, timestamp, sessionID, ...data}`; run.ts `reportRunError` writes the `error` line and exits 1).
OC_SUCCESS = "\n".join(
    json.dumps(e)
    for e in [
        {"type": "step_start", "timestamp": 1, "sessionID": "ses_1", "part": {"type": "step-start"}},
        {"type": "text", "timestamp": 2, "sessionID": "ses_1", "part": {"type": "text", "text": "Hello"}},
        {"type": "text", "timestamp": 3, "sessionID": "ses_1", "part": {"type": "text", "text": "world."}},
        {
            "type": "step_finish",
            "timestamp": 4,
            "sessionID": "ses_1",
            "part": {
                "type": "step-finish",
                "reason": "stop",
                "cost": 0,
                "tokens": {"input": 10, "output": 4, "reasoning": 1, "cache": {"read": 2, "write": 0}},
            },
        },
    ]
)
# Recorded 2026-12-07: fabrikant's command (`_OpenCodeChat`) in fabrikant/agent-sandbox (opencode 2.2.5) against
# opencode.ai, `opencode/deepseek-v4.1-flash-free`, exit 1. Every free model answered so for this IP that day; the
# `error` line comes before the `step_start` line.
OC_FREE_LIMIT = "\n".join(
    [
        '{"type":"error","timestamp":1796670550945,"sessionID":"ses_dae170e65ffe91qbs9RTWDv9Py","error":{"type":"provider.free-limit","message":"Free usage limit reached. Connect a provider or subscribe to OpenCode Go to keep going, or switch models.","status":429,"response":{"body":"{\\"type\\":\\"error\\",\\"error\\":{\\"type\\":\\"FreeUsageLimitError\\",\\"message\\":\\"Free usage limit reached. Free models work in OpenCode (https://opencode.ai); subscribe to OpenCode Go to keep going: https://opencode.ai/go\\"}}"},"retryAfterMs":17450000}}',
        '{"type":"step_start","timestamp":1796670550760,"sessionID":"ses_dae170e65ffe91qbs9RTWDv9Py","part":{"id":"prt_251e8f2e5001XzoQ85MB9N40ck_step-start","sessionID":"ses_dae170e65ffe91qbs9RTWDv9Py","messageID":"msg_251e8f2e5001XzoQ85MB9N40ck","type":"step-start"}}',
    ]
)
OC_NO_TEXT = json.dumps(
    {"type": "step_finish", "timestamp": 4, "sessionID": "ses_1", "part": {"type": "step-finish", "tokens": {}}}
)


def _oc(model="deepseek-v4.1-flash-free", system_ref="/tmp/sys.md", config_dir=None, home_dir=None):
    return llm_cli._OpenCodeChat(model, system_ref, config_dir, home_dir)


def test_opencode_gets_no_copilot_tools(monkeypatch):
    """M2: opencode 2.2.5 lists its tools before its MCP servers are connected, so its chat degrades to no tools;
    a call with MCP access is refused before anything starts (the chat never makes one)."""
    assert not llm_cli.offers_tools(llm_cli.OPENCODE)
    assert llm_cli.offers_tools("claude") and llm_cli.offers_tools("copilot")
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setattr(llm_cli, "_run", lambda *a: pytest.fail("must not start"))
    with pytest.raises(llm_cli.LlmCliError, match="opencode") as e:
        llm_cli.complete(llm_cli.OPENCODE, "m", "s", "u", 5, mcp=_ACCESS)
    assert e.value.failure.kind is FailureKind.ENVIRONMENT


def test_opencode_chat_runs_in_the_chat_sandbox_without_tools(clean_llm_env, monkeypatch):
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setattr(sandbox, "init_scratch_repo", lambda path: None)
    seen = {}

    def fake_run(backend, prompt, workdir, timeout, cancel_event):
        seen.update(backend=backend)
        return {"status": "done", "text": "ok", "tokens": {}}

    monkeypatch.setattr(llm_cli, "_run", fake_run)
    assert llm_cli.complete(llm_cli.OPENCODE, "m", "s", "u", 5, chat=True)[0] == "ok"
    backend = seen["backend"]
    assert backend.egress == sandbox.EGRESS_CHAT and llm_cli.MCP_TOKEN_ENV not in backend.extra_env
    assert json.loads(backend._env()["OPENCODE_CONFIG_CONTENT"])["permissions"] == list(llm_cli.OPENCODE_DENY_ALL)


@pytest.mark.parametrize(
    ("model", "ref"),
    [
        ("deepseek-v4.1-flash-free", "opencode/deepseek-v4.1-flash-free"),  # built-in provider
        ("opencode/kimi-k3.1-pro-free", "opencode/kimi-k3.1-pro-free"),
        (" anthropic/claude-sonnet-5-5 ", "anthropic/claude-sonnet-5-5"),  # another provider of the opencode login
    ],
)
def test_opencode_model_ref(model, ref):
    assert llm_cli.opencode_model_ref(model) == ref


def test_opencode_chat_cmd_runs_a_private_server_with_the_chat_agent():
    cmd = _oc()._build_cmd()
    assert cmd[:2] == ["opencode", "run"] and "--standalone" in cmd
    assert cmd[cmd.index("--format") + 1] == "json"
    assert cmd[cmd.index("--model") + 1] == "opencode/deepseek-v4.1-flash-free"
    assert cmd[cmd.index("--agent") + 1] == llm_cli.OPENCODE_CHAT_AGENT
    assert not any(flag in cmd for flag in ("--auto", "--dangerously-skip-permissions", "--yolo"))


def test_opencode_chat_config_denies_everything_and_takes_the_system_prompt_from_the_file():
    env = _oc(system_ref="fabrikant-sys-1.md", config_dir="/tmp/cfg")._env()
    config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    agent = config["agents"][llm_cli.OPENCODE_CHAT_AGENT]
    deny_all = [{"action": "*", "resource": "*", "effect": "deny"}]
    assert agent["system"] == "{file:fabrikant-sys-1.md}"
    assert agent["permissions"] == deny_all and config["permissions"] == deny_all
    assert config["model"] == "opencode/deepseek-v4.1-flash-free"
    assert config["default_agent"] == llm_cli.OPENCODE_CHAT_AGENT
    assert config["snapshots"] is False
    assert config["update"] == "disable"  # no self-update of the binary from a chat call
    assert config["share"] == "disabled"  # no session link on opencode.ai
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1" and env["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"
    assert env["OPENCODE_DISABLE_CLAUDE_CODE_SKILLS"] == "1"
    assert env["OPENCODE_CONFIG_DIR"] == "/tmp/cfg"
    assert "OPENCODE_CONFIG_DIR" not in _oc(config_dir=None)._env()  # sandbox: the container has no user config


def test_opencode_chat_closes_the_skill_search_paths(monkeypatch, tmp_path):
    """opencode 2.2.5 always offers its built-in `skill` tool, even with deny-all permissions and policies; the
    config cannot remove it. Close the filesystem search paths: empty HOME (~/.agents/skills) and empty config
    directory, while the user's data/state/cache directories stay so the login and sessions keep working."""
    monkeypatch.setenv("HOME", "/home/user")
    for var in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(var, raising=False)
    env = _oc(config_dir=str(tmp_path / "cfg"), home_dir=str(tmp_path / "home"))._env()
    assert env["HOME"] == str(tmp_path / "home") and env["OPENCODE_CONFIG_DIR"] == str(tmp_path / "cfg")
    assert env["XDG_DATA_HOME"] == "/home/user/.local/share"
    assert env["XDG_STATE_HOME"] == "/home/user/.local/state"
    assert env["XDG_CACHE_HOME"] == "/home/user/.cache"
    monkeypatch.setenv("XDG_DATA_HOME", "/data")
    assert "XDG_DATA_HOME" not in _oc(home_dir=str(tmp_path / "home"))._env()  # inherited, not overridden
    monkeypatch.setenv("XDG_DATA_HOME", "")  # XDG spec: empty counts as unset, so fall back to the real HOME
    assert _oc(home_dir=str(tmp_path / "home"))._env()["XDG_DATA_HOME"] == "/home/user/.local/share"


def test_opencode_chat_config_disables_the_title_agent():
    """The title agent would send the prompt a second time (session/title.ts); `disabled` removes it."""
    config = json.loads(_oc()._env()["OPENCODE_CONFIG_CONTENT"])
    assert config["agents"][llm_cli.OPENCODE_TITLE_AGENT] == {"disabled": True}
    assert llm_cli.OPENCODE_TITLE_AGENT == "title"


def test_opencode_chat_config_writes_a_non_ascii_path_unescaped():
    """opencode substitutes `{file:…}` in the raw text, before JSON parsing: a `\\u00fc` escape would name a
    missing file, which opencode replaces with "" (and so falls back to its coding prompt)."""
    raw = _oc(system_ref="/tmp/fabrikant-opencode-über/system.md")._env()["OPENCODE_CONFIG_CONTENT"]
    assert "{file:/tmp/fabrikant-opencode-über/system.md}" in raw


@pytest.mark.parametrize("sandboxed", [False, True])
@pytest.mark.parametrize("system", ["", "  \n"])
def test_opencode_blank_system_prompt_gets_the_default(clean_llm_env, monkeypatch, sandboxed, system):
    if sandboxed:
        monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    seen = {}

    def fake_run(backend, prompt, workdir, timeout, cancel_event):
        seen["system"] = (Path(workdir) / backend.system_ref).read_text()
        return {"status": "done", "text": "ok"}

    monkeypatch.setattr(llm_cli, "_run", fake_run)
    llm_cli.complete("opencode", "m", system, "USER", 10)
    assert seen["system"] == llm_cli.OPENCODE_DEFAULT_SYSTEM


def test_opencode_chat_needs_no_connection(monkeypatch):
    """The agent backend resolves `<connection>/<model>`; the chat gets an already resolved provider."""
    from fabrikant import connections

    monkeypatch.setattr(connections, "resolve_connection", lambda *a: pytest.fail("no connection lookup"))
    assert _oc().create_task("wd", "chat").startswith("opencode-")


def test_opencode_parse_success_joins_text_and_counts_tokens():
    res = _oc()._parse(OC_SUCCESS, "", 0)
    assert res["status"] == "done"
    assert res["text"] == "Hello\nworld."
    assert (
        res["tokens"]["input"] == 12 and res["tokens"]["output"] == 5
    )  # cache read counts as input, reasoning as output


def test_opencode_parse_error_event_fails_with_its_message():
    res = _oc()._parse(OC_FREE_LIMIT, "", 1)
    assert res["status"] == "failed"
    assert res["text"] == (
        "Free usage limit reached. Connect a provider or subscribe to OpenCode Go to keep going, or switch models."
    )


@pytest.mark.parametrize(("out", "rc"), [("", 0), (OC_NO_TEXT, 0)])
def test_opencode_parse_without_text_is_no_answer(out, rc):
    res = _oc()._parse(out, "", rc)
    assert res["status"] == "failed" and "no answer" in res["text"]


def test_opencode_parse_crash_keeps_stderr():
    res = _oc()._parse("", "panic: bun crashed", 134)
    assert res["status"] == "failed" and "bun crashed" in res["text"]


@pytest.mark.parametrize(
    ("out", "kind"),
    # The free-usage limit lasts hours (retryAfterMs ≈ 4.8 h): a human has to act, not a quick retry.
    [(OC_FREE_LIMIT, FailureKind.ENVIRONMENT), ("", FailureKind.UNKNOWN)],
)
def test_opencode_failures_are_classified(clean_llm_env, monkeypatch, out, kind):
    monkeypatch.setattr(llm_cli, "_run", lambda backend, *a: backend._parse(out, "", 1))
    with pytest.raises(llm_cli.LlmCliError, match="^opencode: ") as exc:
        llm_cli.complete("opencode", "m", "s", "u", 10)
    assert exc.value.failure.kind is kind


def test_opencode_missing_binary_is_an_environment_failure(clean_llm_env, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))  # no opencode anywhere
    with pytest.raises(llm_cli.LlmCliError, match="opencode") as exc:
        llm_cli.complete("opencode", "m", "s", "u", 10)
    assert exc.value.failure.kind is FailureKind.ENVIRONMENT


def test_opencode_on_the_host_gets_a_fresh_empty_workdir_and_config_dir(clean_llm_env, monkeypatch):
    seen = {}

    def fake_run(backend, prompt, workdir, timeout, cancel_event):
        seen.update(
            workdir=Path(workdir),
            config_dir=Path(backend.config_dir),
            home_dir=Path(backend.home_dir),
            system=Path(backend.system_ref),
        )
        seen["work_listing"] = list(Path(workdir).iterdir())
        seen["config_listing"] = list(Path(backend.config_dir).iterdir())
        seen["home_listing"] = list(Path(backend.home_dir).iterdir())
        seen["system_text"] = seen["system"].read_text()
        seen["prompt"] = prompt
        return {"status": "done", "text": "ok", "tokens": {"input": 1, "output": 1}}

    monkeypatch.setattr(llm_cli, "_run", fake_run)
    assert llm_cli.complete("opencode", "m", "SYSTEM", "USER", 10) == ("ok", {"input": 1, "output": 1})

    assert seen["work_listing"] == [] and seen["config_listing"] == [] and seen["home_listing"] == []
    assert seen["system"].is_absolute() and seen["workdir"] not in seen["system"].parents  # prompt outside the workdir
    assert seen["system_text"] == "SYSTEM" and seen["prompt"] == "USER"
    assert seen["workdir"] != llm_cli._WORKDIR
    assert not seen["workdir"].parent.exists()  # all removed


def test_opencode_in_the_sandbox_uses_the_throwaway_repository(clean_llm_env, monkeypatch):
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    seen = {}

    def fake_run(backend, prompt, workdir, timeout, cancel_event):
        assert not os.path.isabs(backend.system_ref) and backend.config_dir is None and backend.home_dir is None
        seen["system"] = (Path(workdir) / backend.system_ref).read_text()
        seen["toplevel"] = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=workdir, check=True, capture_output=True, text=True
        ).stdout.strip()
        seen["workdir"] = workdir
        return {"status": "done", "text": "ok"}

    monkeypatch.setattr(llm_cli, "_run", fake_run)
    assert llm_cli.complete("opencode", "m", "SYSTEM", "USER", 10)[0] == "ok"
    assert seen["system"] == "SYSTEM"
    assert os.path.realpath(seen["toplevel"]) == os.path.realpath(seen["workdir"])
    assert not Path(seen["workdir"]).exists()


def test_chat_calls_run_behind_the_chat_egress_profile():
    """ADR 0078 + ADR 0051 amendment 2026-12-10: a chat call (tools or `chat=True`) runs with the chat egress profile — the
    refusal hint the session's poll appends then names the chat allowlist setting, not the agent's."""
    assert llm_cli._with_mcp(OneShotCliBackend(), None, chat=False).egress == sandbox.EGRESS_AGENT
    assert llm_cli._with_mcp(OneShotCliBackend(), None, chat=True).egress == sandbox.EGRESS_CHAT
    assert llm_cli._with_mcp(OneShotCliBackend(), _ACCESS, chat=False).egress == sandbox.EGRESS_CHAT


def test_complete_passes_the_annotated_refusal_through(clean_llm_env, monkeypatch):
    """Issue: a `403 Filtered` of a sandboxed chat session names the setting that controls the allowlist —
    appended once, in the session's poll (`_oneshot._annotate_refusal`), never again in `complete`."""
    from fabrikant import egress

    hint = egress.proxy_refusal_hint(profile=egress.CHAT_PROFILE)
    monkeypatch.setattr(
        llm_cli,
        "_run",
        lambda *a: {"status": "failed", "text": f"TypeError: ERR_PROXY_TUNNEL: 403 Filtered\n{hint}"},
    )
    with pytest.raises(llm_cli.LlmCliError) as exc:
        llm_cli.complete("copilot", "m", "s", "u", 10)
    assert str(exc.value).count(egress.CHAT_ALLOWLIST_VAR) == 1  # the hint, exactly once


def test_opencode_chat_refusal_names_the_builtin_host_only_where_it_can_be_refused():
    """The chat backend knows the built-in provider's host (opencode.ai). It is on the chat profile's built-in
    allowlist, so a chat refusal never names it; in the agent profile it is not, so the hint names it."""
    from fabrikant import egress

    refused = {"status": "failed", "text": "TypeError: ERR_PROXY_TUNNEL: 403 Filtered"}
    be = _oc()  # a bare model: the built-in provider (`opencode/<model>`)
    be.egress = sandbox.EGRESS_CHAT
    res = be._annotate_refusal(refused)
    assert "opencode.ai" not in res["text"] and egress.CHAT_ALLOWLIST_VAR in res["text"]
    be.egress = sandbox.EGRESS_AGENT
    assert "opencode.ai" in be._annotate_refusal(refused)["text"]
    # Another provider of the opencode login has no host we know: the hint then names only the setting.
    other = _oc("anthropic/claude-sonnet-5-5")
    other.egress = sandbox.EGRESS_AGENT
    res = other._annotate_refusal(refused)
    assert "opencode.ai" not in res["text"] and egress.ALLOWLIST_VAR in res["text"]


# ---------------------------------------------------------------- Copilot structured session.error events
def _copilot_session_error_stream(error_type=None, error_code=None, status_code=None, message="failed"):
    data = {"message": message}
    if error_type is not None:
        data["errorType"] = error_type
    if error_code is not None:
        data["errorCode"] = error_code
    if status_code is not None:
        data["statusCode"] = status_code
    return (
        "\n".join(
            [
                json.dumps({"type": "session.start", "data": {"sessionId": "s1"}}),
                json.dumps({"type": "session.error", "data": data}),
                json.dumps({"type": "result", "exitCode": 1, "usage": {}}),
            ]
        )
        + "\n"
    )


@pytest.mark.parametrize(
    ("error_type", "error_code", "kind"),
    [
        ("quota", None, FailureKind.ENVIRONMENT),
        ("rate_limit", None, FailureKind.TRANSIENT),
        ("rate_limit", "user_weekly_rate_limited", FailureKind.ENVIRONMENT),
    ],
)
def test_complete_copilot_session_error_class(clean_llm_env, monkeypatch, error_type, error_code, kind):
    stream = _copilot_session_error_stream(error_type, error_code, message="You have exceeded your monthly quota")

    def fake_run(backend, prompt, workdir, timeout, cancel_event):
        return backend._parse(stream, "copilot exited with code 1", 1)

    monkeypatch.setattr(llm_cli, "_run", fake_run)
    with pytest.raises(llm_cli.LlmCliError) as exc:
        llm_cli.complete("copilot", "m", "s", "u", 10)
    assert exc.value.failure.kind is kind
    assert "You have exceeded your monthly quota" in str(exc.value)
