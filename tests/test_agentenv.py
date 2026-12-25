"""Agent env allowlist (ADR 0050): agent processes do not inherit `os.environ`."""

from __future__ import annotations

import pytest

from fabrikant.agentenv import (
    AGENT_ENV_ALLOWLIST,
    build_agent_env,
    claude_auth_env,
    is_claude_routing_var,
    passthrough,
)


@pytest.fixture
def secret_env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret")
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "ghs_reviewer")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-bearer-secret")
    monkeypatch.setenv("FABRIKANT_LLM_KEY", "sk-llm")
    monkeypatch.setenv("FABRIKANT_ENV_FILE", "/root/.config/fabrikant/fabrikant.env")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HOME", "/root")


def test_allowlist_keeps_only_safe_names(secret_env):
    env = build_agent_env()
    assert env["PATH"] == "/usr/bin"
    assert env["HOME"] == "/root"
    for name in (
        "GITHUB_TOKEN",
        "GITHUB_REVIEWER_TOKEN",
        "AWS_BEARER_TOKEN_BEDROCK",
        "FABRIKANT_LLM_KEY",
        "FABRIKANT_ENV_FILE",
    ):
        assert name not in env


def test_extra_env_overlays_allowlist(secret_env):
    """Per-step variables (e.g. gh identity) remain allowed (Issue #350)."""
    env = build_agent_env({"GH_TOKEN": "step-identity"})
    assert env["GH_TOKEN"] == "step-identity"
    assert "GITHUB_TOKEN" not in env


def test_extra_allowlist_env_var(secret_env, monkeypatch):
    monkeypatch.setenv("FABRIKANT_AGENT_ENV_EXTRA", "MY_CUSTOM_VAR,")
    monkeypatch.setenv("MY_CUSTOM_VAR", "value")
    env = build_agent_env()
    assert env["MY_CUSTOM_VAR"] == "value"


def test_allowlist_contains_no_secret_names():
    """The default allowlist must not carry secret names (defence-in-depth check)."""
    for name in AGENT_ENV_ALLOWLIST:
        assert not any(s in name for s in ("TOKEN", "KEY", "SECRET", "PASS", "CREDENTIAL")), name


def test_allowlist_has_no_command_or_stale_vars():
    """PAGER/EDITOR are command buttons, PWD/SHLVL are meaningless in the child."""
    for name in ("PWD", "SHLVL", "EDITOR", "PAGER", "GIT_PAGER"):
        assert name not in AGENT_ENV_ALLOWLIST


def test_passthrough_returns_only_set_nonempty_names(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    assert passthrough(("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")) == {
        "ANTHROPIC_API_KEY": "sk-ant"
    }


def test_backends_pass_only_their_own_auth(monkeypatch):
    """Each CLI gets its own auth — never fabrikant's GITHUB_TOKEN/GH_TOKEN."""
    from fabrikant.backends.claude_code import ClaudeCodeBackend
    from fabrikant.backends.codex import CodexBackend
    from fabrikant.backends.copilot import CopilotBackend

    for var, val in (
        ("ANTHROPIC_API_KEY", "a"),
        ("OPENAI_API_KEY", "o"),
        ("COPILOT_GITHUB_TOKEN", "c"),
        ("GITHUB_TOKEN", "fabrikant-api"),
        ("GH_TOKEN", "fabrikant-gh"),
    ):
        monkeypatch.setenv(var, val)
    assert ClaudeCodeBackend()._env() == {"ANTHROPIC_API_KEY": "a"}
    assert CodexBackend()._env() == {"OPENAI_API_KEY": "o"}
    assert CopilotBackend()._env() == {"COPILOT_AUTO_UPDATE": "false", "COPILOT_GITHUB_TOKEN": "c"}


def test_drop_filters_only_the_server_wide_part(secret_env, monkeypatch):
    """`drop` keeps names out even when FABRIKANT_AGENT_ENV_EXTRA lists them; `extra` is never filtered."""
    monkeypatch.setenv("FABRIKANT_AGENT_ENV_EXTRA", "CLAUDE_CODE_USE_BEDROCK,AWS_REGION")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("AWS_REGION", "eu-central-1")
    env = build_agent_env({"ANTHROPIC_API_KEY": "own"}, drop=is_claude_routing_var)
    assert "CLAUDE_CODE_USE_BEDROCK" not in env
    assert env["AWS_REGION"] == "eu-central-1"
    assert env["ANTHROPIC_API_KEY"] == "own"


@pytest.mark.parametrize(
    ("mode", "secret", "var"),
    [
        ("api_key", "sk-ant-api03-abc", "ANTHROPIC_API_KEY"),
        ("subscription", "sk-ant-oat01-abc", "CLAUDE_CODE_OAUTH_TOKEN"),
        ("subscription", "some-other-token", "CLAUDE_CODE_OAUTH_TOKEN"),
        # The explicit mode decides, never the secret's prefix (the connection validator checks the fit).
        ("subscription", "sk-ant-api03-abc", "CLAUDE_CODE_OAUTH_TOKEN"),
    ],
)
def test_claude_auth_env_uses_the_explicit_mode(mode, secret, var):
    assert claude_auth_env(mode, secret) == {var: secret}


@pytest.mark.parametrize("mode", ["", "nope", None])
def test_claude_auth_env_rejects_an_unknown_mode(mode):
    with pytest.raises(ValueError):
        claude_auth_env(mode, "secret")


@pytest.mark.parametrize(
    ("name", "routing"),
    [
        ("CLAUDE_CODE_USE_BEDROCK", True),
        ("CLAUDE_CODE_USE_VERTEX", True),
        ("CLAUDE_CODE_USE_FOUNDRY", True),
        ("AWS_BEARER_TOKEN_BEDROCK", True),
        ("ANTHROPIC_BASE_URL", True),
        ("ANTHROPIC_API_KEY", True),
        ("CLAUDE_CODE_OAUTH_TOKEN", True),
        ("CLAUDE_CODE_SUBAGENT_MODEL", True),
        ("AWS_REGION", False),
        ("CLAUDE_CODE_MAX_OUTPUT_TOKENS", False),
        ("PATH", False),
    ],
)
def test_claude_routing_vars(name, routing):
    assert is_claude_routing_var(name) is routing
