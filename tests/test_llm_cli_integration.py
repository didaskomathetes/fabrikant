"""CLI LLM providers with the agent sandbox off and on (``fabrikant.llm_cli``).

Real process handling and, in the ``docker`` runtime, a real agent container; only the ``claude`` and
``copilot`` programs are stand-ins (see the ``agent_runtime`` fixture).
"""

from __future__ import annotations

import tempfile
from concurrent.futures import ThreadPoolExecutor

import pytest

from fabrikant import llm, llm_cli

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
    assert (CONTAINER_CWD in answer) is (agent_runtime == "docker")
    assert list(temp_root.iterdir()) == []  # system file, scratch repository and exchange are gone


def test_concurrent_calls_do_not_share_anything(agent_runtime, temp_root):
    users = [f"question-{i}" for i in range(4)]

    with ThreadPoolExecutor(max_workers=len(users)) as pool:
        answers = list(pool.map(lambda user: _ask("claude", user), users))

    for user, answer in zip(users, answers, strict=True):
        assert f"user={user} " in answer
    assert list(temp_root.iterdir()) == []
