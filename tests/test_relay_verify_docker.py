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
from fabrikant.relay import commands

pytestmark = pytest.mark.docker

# Credentials of the server process that no verify command may see.
HOST_SECRETS = ("GH_TOKEN", "GITHUB_TOKEN", "FABRIKANT_GITLAB_TOKEN", "FABRIKANT_TOKEN")
# What an agent could have written into the script the verify command runs: name every secret it can read.
PROBE = (
    "test -f /etc/alpine-release || { echo on-the-host; exit 0; }\n"
    f"for name in {' '.join(HOST_SECRETS)}; do\n"
    '  eval "value=\\${$name:-}"; test -n "$value" && seen="$seen $name"\n'
    "done\n"
    'echo "container sees:${seen:- nothing}"\n'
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
        monkeypatch.setenv(name, f"host-{name.lower()}")  # stand-ins, never real credentials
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


def test_the_credential_probe_notices_a_leak(worktree: Path, monkeypatch):
    """Positive control: the test above is only worth something if a leaked token would show."""
    real_env = commands.container_env

    def leaking_env(*args, **kwargs):
        return {**real_env(*args, **kwargs), "GH_TOKEN": os.environ["GH_TOKEN"]}

    monkeypatch.setattr(commands, "container_env", leaking_env)

    assert _probe(worktree) == "container sees: GH_TOKEN"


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
