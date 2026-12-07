"""CLI LLM providers with the agent sandbox off and on (``fabrikant.llm_cli``).

Real process handling and, in the ``docker`` runtime, a real agent container; only the ``claude``,
``copilot`` and ``opencode`` programs are stand-ins (see the ``agent_runtime`` fixture).
"""

from __future__ import annotations

import tempfile
from concurrent.futures import ThreadPoolExecutor

import pytest

from fabrikant import connections, llm, llm_cli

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


@pytest.mark.parametrize("cli", llm_cli.CLIS)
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


def test_builtin_opencode_connection_answers_through_the_cli(agent_runtime, temp_root, monkeypatch):
    """The built-in opencode connection (free models) is a provider for chat and `llm` steps: the shared
    `llm.complete` reaches the `opencode` program with the chat agent, deny-all permissions and the system prompt."""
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
    assert "model=opencode/deepseek-v4.1-flash-free agent=fabrikant-chat denied=all" in answer
    assert (CONTAINER_CWD in answer) is (agent_runtime != "host")
    assert res["usage"]["prompt_tokens"] == 7 and res["usage"]["completion_tokens"] == 3
    assert list(temp_root.iterdir()) == []
