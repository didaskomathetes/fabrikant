"""Relay's verify command in a real container (marker ``docker``): it runs files the agent session just changed,
so with the sandbox on it must never see the host. The unit tests only check what is passed to the sandbox.

    docker build -t fabrikant-sandbox-stub tests/sandbox_stub
    FABRIKANT_TEST_SANDBOX_IMAGE=fabrikant-sandbox-stub uv run pytest -m docker tests/test_relay_verify_docker.py
"""

import os
import subprocess
import uuid
from pathlib import Path

import pytest
from conftest import SANDBOX_IMAGE_ENV

from fabrikant import sandbox
from fabrikant.agentenv import CLAUDE_AUTH_VARS, CODEX_AUTH_VARS, COPILOT_AUTH_VARS
from fabrikant.gitops import GH_CLI_TOKEN_VAR, GH_TOKEN_ENV
from fabrikant.relay import commands

pytestmark = pytest.mark.docker

# Credentials the server process may hold; the verify container gets none of them (only the agent allowlist).
HOST_SECRETS = (
    GH_CLI_TOKEN_VAR,
    *GH_TOKEN_ENV.values(),
    "FABRIKANT_GITLAB_TOKEN",
    "FABRIKANT_TOKEN",
    "RELAY_PUSH_TOKEN",
    *CLAUDE_AUTH_VARS,
    *CODEX_AUTH_VARS,
    *COPILOT_AUTH_VARS,
)
# Every stand-in value starts with this marker, so the probe finds one under any variable name.
STAND_IN = "stand-in-credential"
# What an agent could have written into the script the verify command runs: list every variable that holds
# a stand-in (names only, never the values).
PROBE = (
    "test -f /etc/alpine-release || { echo on-the-host; exit 0; }\n"
    f"seen=$(env | grep -F '={STAND_IN}' | cut -d= -f1 | sort | tr '\\n' ' ')\n"
    'echo "container sees: ${seen:-nothing}"\n'
)


@pytest.fixture
def worktree(tmp_path: Path, monkeypatch) -> Path:
    image = os.environ.get(SANDBOX_IMAGE_ENV)
    if not image:
        pytest.skip(f"{SANDBOX_IMAGE_ENV} is not set (see the module docstring)")
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv(sandbox.IMAGE_VAR, image)
    monkeypatch.setenv(sandbox.NETWORK_VAR, "none")
    for name in HOST_SECRETS:
        monkeypatch.setenv(name, f"{STAND_IN}-{name.lower()}")  # stand-ins, never real credentials
    root = tmp_path / "wt"
    root.mkdir()
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "t"),
        ("config", "user.email", "t@t"),
        ("commit", "-q", "--allow-empty", "-m", "init"),
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    return root


def _probe(worktree: Path) -> str:
    (worktree / "check.sh").write_text(PROBE)
    return commands.run_verify("sh check.sh", worktree, 120)


def test_verify_sees_no_host_credentials(worktree: Path):
    assert _probe(worktree) == "container sees: nothing"


@pytest.mark.parametrize("leaked_as", [GH_CLI_TOKEN_VAR, "RENAMED_BY_A_REGRESSION"])
def test_the_credential_probe_notices_a_leak(worktree: Path, monkeypatch, leaked_as: str):
    """Positive control: the test above is only worth something if a leaked token would show, under any name."""
    real_env = commands.container_env

    def leaking_env(*args, **kwargs):
        return {**real_env(*args, **kwargs), leaked_as: os.environ[GH_CLI_TOKEN_VAR]}

    monkeypatch.setattr(commands, "container_env", leaking_env)

    assert _probe(worktree) == f"container sees: {leaked_as}"


def test_verify_sees_no_host_files(worktree: Path, tmp_path: Path):
    secret = tmp_path / "host-secret"
    secret.write_text("secret\n")

    command = f"test -f /etc/alpine-release && ! test -e '{secret}' && echo hidden"

    assert commands.run_verify(command, worktree, 120) == "hidden"


def test_verify_writes_do_not_reach_the_host_outside_the_worktree(worktree: Path):
    escape = Path("/var/tmp") / f"fabrikant-verify-{uuid.uuid4().hex}"

    try:
        assert commands.run_verify(f"echo x > '{escape}'; echo done", worktree, 120) == "done"
        assert not escape.exists()
    finally:
        escape.unlink(missing_ok=True)  # a regression must not leave the file on the host


def test_verify_reports_a_failing_command(worktree: Path):
    assert commands.run_verify("echo broken >&2; exit 3", worktree, 120) == "exit 3: broken"
