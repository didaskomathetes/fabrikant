"""CLI LLM providers with the agent sandbox off and on (``fabrikant.llm_cli``).

Real process handling and, in the ``docker`` runtime, a real agent container; only the ``claude``,
``copilot`` and ``opencode`` programs are stand-ins (see the ``agent_runtime`` fixture).
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fabrikant import connections, llm, llm_cli, sandbox

CONTAINER_CWD = "cwd=/work/repo"


@pytest.fixture
def temp_root(tmp_path, monkeypatch):
    """All temporary files of the calls land here; the neutral host workdir too."""
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    monkeypatch.setattr(llm_cli, "_WORKDIR", tmp_path / "llm-cli")
    return root


def _ask(cli: str, user: str) -> str:
    provider = {"name": cli, "url": "", "cli": cli, "model": "m", "key": ""}
    return llm.complete(provider, "be-brief", user, timeout=120)["text"]


@pytest.mark.parametrize("cli", sorted(c for c in llm_cli.CLIS if llm_cli.offers_tools(c)))
def test_cli_gets_system_and_user_prompt(agent_runtime, temp_root, cli):
    answer = _ask(cli, "hello")

    assert "be-brief" in answer and "hello" in answer
    assert (CONTAINER_CWD in answer) is (agent_runtime != "host")
    assert list(temp_root.iterdir()) == []  # system file, scratch repository and exchange are gone


def test_concurrent_calls_do_not_share_anything(agent_runtime, temp_root):
    users = [f"question-{i}" for i in range(4)]

    with ThreadPoolExecutor(max_workers=len(users)) as pool:
        answers = list(pool.map(lambda user: _ask("claude", user), users))

    for user, answer in zip(users, answers, strict=True):
        assert f"user={user} " in answer
    assert list(temp_root.iterdir()) == []


@pytest.mark.parametrize("cli", sorted(c for c in llm_cli.CLIS if llm_cli.offers_tools(c)))
def test_chat_tools_reach_the_cli_only_in_memory(agent_runtime, temp_root, monkeypatch, cli):
    """ADR 0078, "Chat copilot", 2: the token travels as an environment variable, a shell built-in writes the
    MCP configuration into the container's HOME (0600), the variable is gone before the CLI starts, and the token
    is in no argument."""
    if agent_runtime == "host":
        pytest.skip("the copilot's tools reach a CLI only in the sandbox (see the next test)")
    monkeypatch.setenv(sandbox.CHAT_NETWORK_VAR, "none")  # the stand-ins need no network
    token = "tok-" + "a" * 40
    provider = {"name": cli, "url": "", "cli": cli, "model": "m", "key": ""}
    access = llm_cli.McpAccess("http://host.docker.internal:8765/api/chat/mcp", token, ("get_spec",))

    if agent_runtime == "kubernetes":  # no chat proxy configured here: refused, never on the steps' egress proxy
        with pytest.raises(llm_cli.LlmCliError, match="FABRIKANT_K8S_CHAT_PROXY_URL"):
            llm.complete(provider, "be-brief", "hello", timeout=120, mcp=access)
        return
    answer = llm.complete(provider, "be-brief", "hello", timeout=120, mcp=access)["text"]

    fields = dict(part.split("=", 1) for part in answer.split())
    config = json.loads(base64.b64decode(fields["mcp"]))
    server = config["mcpServers"][llm_cli.MCP_SERVER_NAME]
    assert server == {**server, "type": "http", "url": access.url, "headers": {"Authorization": f"Bearer {token}"}}
    assert fields["env"] == "unset"
    if cli == "claude":
        assert fields["args"] == "no"
        assert fields["mode"] == "600"
    assert list(temp_root.iterdir()) == []


def test_chat_tools_never_reach_a_cli_on_the_host(monkeypatch, temp_root):
    monkeypatch.delenv(sandbox.ENABLE_VAR, raising=False)
    provider = {"name": "claude", "url": "", "cli": "claude", "model": "m", "key": ""}

    with pytest.raises(llm_cli.LlmCliError, match=sandbox.ENABLE_VAR):
        llm.complete(provider, "s", "u", timeout=5, mcp=llm_cli.McpAccess("http://h.example:1/api/chat/mcp", "t"))


def test_builtin_opencode_connection_answers_through_the_cli(agent_runtime, temp_root, monkeypatch, tmp_path):
    """The built-in opencode connection (free models) is a provider for chat and `llm` steps: the shared
    `llm.complete` reaches the `opencode` program with the chat agent, deny-all permissions and the system prompt.
    A skill in the user's HOME and config directory stays invisible to the call."""
    home = tmp_path / "userhome"
    skill = home / ".agents/skills/x/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("x", encoding="utf-8")
    config = tmp_path / "userconfig"
    config_skill = config / "skills/y/SKILL.md"
    config_skill.parent.mkdir(parents=True)
    config_skill.write_text("x", encoding="utf-8")
    if agent_runtime == "kubernetes":  # the cluster client finds its default kubeconfig through HOME
        monkeypatch.setenv("KUBECONFIG", os.environ.get("KUBECONFIG") or str(Path.home() / ".kube" / "config"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(config))
    builtin = connections.Connection(
        name="free",
        kind=connections.ConnectionKind.LLM,
        driver=connections.DRIVER_OPENCODE,
        model="deepseek-v4.1-flash-free",
    )
    monkeypatch.setattr(connections, "db_connections", lambda kind: [builtin])

    provider = llm.get_provider("free")
    assert provider is not None
    res = llm.complete(provider, "be-brief", "hello", timeout=120)

    answer = res["text"]
    assert "system=be-brief user=hello " in answer
    assert "model=opencode/deepseek-v4.1-flash-free agent=fabrikant-chat denied=all skills=none" in answer
    assert (CONTAINER_CWD in answer) is (agent_runtime != "host")
    assert res["usage"]["prompt_tokens"] == 7 and res["usage"]["completion_tokens"] == 3
    assert list(temp_root.iterdir()) == []


def test_opencode_chat_runs_in_the_chat_sandbox_without_tools(agent_runtime, temp_root, monkeypatch):
    """M2 (degraded): a chat call of the opencode CLI runs in the chat sandbox with every permission denied and no
    MCP configuration."""
    if agent_runtime != "docker":
        pytest.skip("the chat sandbox profile: docker")
    monkeypatch.setenv(sandbox.CHAT_NETWORK_VAR, "none")  # the stand-ins need no network
    provider = {"name": "oc", "url": "", "cli": llm_cli.OPENCODE, "model": "m", "key": ""}

    answer = llm.complete(provider, "be-brief", "hello", timeout=120, chat_sandbox=True)["text"]

    assert "system=be-brief user=hello " in answer and "denied=all skills=none" in answer
    assert CONTAINER_CWD in answer
    assert list(temp_root.iterdir()) == []
