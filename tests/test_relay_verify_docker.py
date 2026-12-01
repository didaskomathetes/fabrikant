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


@pytest.fixture
def worktree(tmp_path: Path, monkeypatch) -> Path:
    image = os.environ.get(SANDBOX_IMAGE_ENV)
    if not image:
        pytest.skip(f"{SANDBOX_IMAGE_ENV} is not set (see the module docstring)")
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv(sandbox.IMAGE_VAR, image)
    monkeypatch.setenv(sandbox.NETWORK_VAR, "none")
    monkeypatch.setenv("GH_TOKEN", "host-token")
    monkeypatch.setenv("FABRIKANT_TOKEN", "server-token")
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


def test_verify_sees_neither_host_secrets_nor_host_files(worktree: Path, tmp_path: Path):
    secret = tmp_path / "host-secret"
    secret.write_text("secret\n")
    # What an agent could have written into the script the verify command runs.
    (worktree / "check.sh").write_text(
        "test -f /etc/alpine-release || { echo on-the-host; exit 0; }\n"
        f"test -e '{secret}' && {{ echo host-file-visible; exit 0; }}\n"
        'echo "container GH_TOKEN=${GH_TOKEN:-none} FABRIKANT_TOKEN=${FABRIKANT_TOKEN:-none}"\n'
    )

    assert commands.run_verify("sh check.sh", worktree, 120) == "container GH_TOKEN=none FABRIKANT_TOKEN=none"


def test_verify_writes_do_not_reach_the_host_outside_the_worktree(worktree: Path):
    escape = Path("/var/tmp") / f"fabrikant-verify-{uuid.uuid4().hex}"

    try:
        assert commands.run_verify(f"echo x > '{escape}'; echo done", worktree, 120) == "done"
        assert not escape.exists()
    finally:
        escape.unlink(missing_ok=True)  # a regression must not leave the file on the host


def test_verify_reports_a_failing_command(worktree: Path):
    assert commands.run_verify("echo broken >&2; exit 3", worktree, 120) == "exit 3: broken"
