"""The agent sandbox image (``deploy/agent-sandbox``) works under the sandbox's restrictions.

The build is too large for every CI run, so the container test needs an image built beforehand::

    docker build -t fabrikant/agent-sandbox:test deploy/agent-sandbox
    FABRIKANT_TEST_AGENT_IMAGE=fabrikant/agent-sandbox:test uv run pytest -m docker
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from fabrikant import sandbox

IMAGE_ENV = "FABRIKANT_TEST_AGENT_IMAGE"
DOCKERFILE = Path(__file__).parents[1] / "deploy" / "agent-sandbox" / "Dockerfile"


def test_image_unpacks_copilot_at_build_time():
    """Cheap guard for CI: without this the CLI needs more space than the container's HOME has."""
    text = DOCKERFILE.read_text(encoding="utf-8")

    assert "ENV COPILOT_PKG_CACHE_HOME=/opt/copilot-pkg" in text
    assert "HOME=/tmp/copilot-unpack copilot --version" in text


@pytest.mark.docker
@pytest.mark.parametrize("cli", ["claude", "codex", "copilot", "opencode"])
def test_cli_starts_in_the_hardened_container(cli, tmp_path):
    """The real ``docker run`` flags of the sandbox (read-only root, small tmpfs HOME), without network."""
    image = os.environ.get(IMAGE_ENV)
    if not image:
        pytest.skip(f"{IMAGE_ENV} is not set (see the module docstring)")
    exchange = sandbox.Exchange(tmp_path, "base", "ref")
    (tmp_path / "base.bundle").write_bytes(b"")
    exchange.out_dir.mkdir()
    cfg = sandbox.SandboxConfig(image=image, network="none", proxy_url="")
    argv = sandbox.render_docker_cmd(cfg, f"image-test-{cli}", [], exchange, {})
    # Replace the exchange entrypoint script: only the CLI itself is under test.
    argv = [*argv[: argv.index(image) + 1], "-c", f"{cli} --version"]

    result = subprocess.run(argv, capture_output=True, text=True, timeout=180, check=False)

    assert result.returncode == 0, result.stdout + result.stderr
