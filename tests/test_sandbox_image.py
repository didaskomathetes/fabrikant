"""The agent sandbox image (``deploy/agent-sandbox``) works under the sandbox's restrictions.

The build is too large for every CI run, so the container test needs an image built beforehand::

    docker build -t fabrikant/agent-sandbox:test deploy/agent-sandbox
    FABRIKANT_TEST_AGENT_IMAGE=fabrikant/agent-sandbox:test uv run pytest -m docker
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from fabrikant import sandbox

IMAGE_ENV = "FABRIKANT_TEST_AGENT_IMAGE"
SANDBOX_DIR = Path(__file__).parents[1] / "deploy" / "agent-sandbox"
DOCKERFILE = SANDBOX_DIR / "Dockerfile"
PACKAGE_JSON = SANDBOX_DIR / "package.json"
PACKAGE_LOCK = SANDBOX_DIR / "package-lock.json"
DEPENDABOT_CONFIG = Path(__file__).parents[1] / ".github" / "dependabot.yml"
AGENT_CLIS = ("@anthropic-ai/claude-code", "@openai/codex", "@github/copilot")


def test_image_unpacks_copilot_at_build_time():
    """Cheap guard for CI: without this the CLI needs more space than the container's HOME has."""
    text = DOCKERFILE.read_text(encoding="utf-8")

    assert "ENV COPILOT_PKG_CACHE_HOME=/opt/copilot-pkg" in text
    assert "HOME=/tmp/copilot-unpack copilot --version" in text


def test_package_manifest_matches_lockfile():
    """The lockfile is in sync with the manifest and declares exactly the three CLIs."""
    manifest = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))
    lock = json.loads(PACKAGE_LOCK.read_text(encoding="utf-8"))

    assert set(manifest["dependencies"]) == set(AGENT_CLIS)
    assert lock["packages"][""]["dependencies"] == manifest["dependencies"]
    for cli, version in manifest["dependencies"].items():
        entry = lock["packages"][f"node_modules/{cli}"]
        assert entry["version"] == version
        assert entry["resolved"].startswith("https://registry.npmjs.org/")
        assert entry["integrity"].startswith("sha512-")
    assert all(not entry.get("dev") and not entry.get("devOptional") for key, entry in lock["packages"].items() if key)


def test_dockerfile_installs_agent_clis_from_lockfile():
    """The image installs the CLIs with npm ci from the lockfile, not with version ARGs."""
    text = DOCKERFILE.read_text(encoding="utf-8")

    assert "COPY package.json package-lock.json" in text
    assert "npm ci --prefix /opt/agent-cli --omit=dev" in text
    for arg in ("CLAUDE_CODE_VERSION", "CODEX_VERSION", "COPILOT_VERSION"):
        assert arg not in text
    assert "npm install -g" not in text
    assert "bump the versions below deliberately" not in text


def test_dependabot_covers_agent_clis_and_sandbox_images():
    """Agent CLIs are grouped in a weekly npm update; every sandbox image is watched."""
    config = yaml.safe_load(DEPENDABOT_CONFIG.read_text(encoding="utf-8"))
    entries = {(entry["package-ecosystem"], entry["directory"]): entry for entry in config["updates"]}

    for ecosystem, directory in (
        ("pip", "/"),
        ("github-actions", "/"),
        ("docker", "/"),
        ("docker", "/deploy/agent-sandbox"),
        ("docker", "/deploy/agent-sandbox-godot"),
        ("pip", "/deploy/agent-sandbox-godot"),
        ("docker", "/tests/sandbox_stub"),
    ):
        assert entries[(ecosystem, directory)]["schedule"]["interval"] == "weekly"

    npm = entries[("npm", "/deploy/agent-sandbox")]
    assert npm["schedule"]["interval"] == "weekly"
    patterns = {pattern for group in npm["groups"].values() for pattern in group["patterns"]}
    assert set(AGENT_CLIS) <= patterns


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
