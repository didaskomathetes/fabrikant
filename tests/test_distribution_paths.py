"""Package-data and home resolution for installed wheels (ADR 0069)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from fabrikant import config, spec_sources

GH_DOCKERFILES = [
    pytest.param(Path(__file__).resolve().parent.parent / "Dockerfile", id="server"),
    pytest.param(
        Path(__file__).resolve().parent.parent / "deploy" / "agent-sandbox" / "Dockerfile",
        id="agent-sandbox",
    ),
]


@pytest.mark.parametrize("dockerfile", GH_DOCKERFILES)
def test_images_install_pinned_gh_release_with_checksum(dockerfile: Path):
    """Debian's gh is too old for `gh api --slurp` (gh >= 2.48): both images pin an official release."""
    text = dockerfile.read_text(encoding="utf-8")
    version = re.search(r"^ARG GH_VERSION=(\d+)\.(\d+)\.(\d+)$", text, re.MULTILINE)
    assert version is not None
    assert tuple(map(int, version.groups())) >= (2, 48, 0)
    assert "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${arch}.tar.gz" in text
    for arch in ("AMD64", "ARM64"):
        checksum = re.search(rf"^ARG GH_{arch}_SHA256=([0-9a-f]{{64}})$", text, re.MULTILINE)
        assert checksum is not None
    assert 'echo "${checksum}  /tmp/gh.tar.gz" | sha256sum -c -' in text
    assert "COPY --from=gh /usr/local/bin/gh /usr/local/bin/gh" in text
    final_stage = text.rsplit("\nFROM ", 1)[1]
    assert "apt-get install" in final_stage
    assert re.search(r"apt-get install[^\n]*\bgh\b", final_stage) is None


def _checkout(root: Path) -> Path:
    (root / "src" / "fabrikant").mkdir(parents=True)
    (root / "pyproject.toml").write_text("")
    return root


def test_explicit_home_wins(tmp_path):
    env = {"FABRIKANT_HOME": str(tmp_path / "h")}
    assert config.default_home(env, _checkout(tmp_path / "co"), tmp_path) == tmp_path / "h"


def test_source_checkout_is_its_own_home(tmp_path):
    co = _checkout(tmp_path / "co")
    assert config.default_home({}, co, tmp_path) == co


def test_installed_wheel_uses_xdg_data_home(tmp_path):
    env = {"XDG_DATA_HOME": str(tmp_path / "xdg")}
    assert config.default_home(env, tmp_path / "site-packages", tmp_path) == tmp_path / "xdg" / "fabrikant"


def test_installed_wheel_default_is_local_share(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert config.default_home({}, tmp_path / "site-packages", tmp_path) == tmp_path / ".local" / "share" / "fabrikant"


def test_bundled_assets_live_inside_the_package():
    for d in (config.WEB_DIR, config.TEMPLATES_DIR):
        assert d.is_dir() and d.is_relative_to(config.PACKAGE_DIR)
    assert (config.WEB_DIR / "index.html").is_file()
    assert (config.PACKAGE_DIR / "prompts" / "relay" / "session.prompt.md").is_file()
    assert (config.PACKAGE_DIR / "examples" / "hello.fabrikant.yaml").is_file()


def test_relative_prompt_falls_back_to_bundled_package_asset(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FABRIKANT_HOME", tmp_path / "empty-home")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "empty-data")
    got = spec_sources.resolve_relative("prompts/relay/session.prompt.md", None)
    assert got == config.PACKAGE_DIR / "prompts" / "relay" / "session.prompt.md"


def test_relative_prompt_prefers_data_dir_over_package(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "prompts" / "relay").mkdir(parents=True)
    mine = data / "prompts" / "relay" / "session.prompt.md"
    mine.write_text("custom")
    monkeypatch.setattr(config, "FABRIKANT_HOME", tmp_path / "empty-home")
    monkeypatch.setattr(config, "DATA_DIR", data)
    assert spec_sources.resolve_relative("prompts/relay/session.prompt.md", None) == mine


def test_dockerfile_build_stage_copies_hatch_hook_and_scripts():
    dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(encoding="utf-8")
    build_stage = dockerfile.split("\nFROM ", 2)[1]
    assert "COPY hatch_build.py ./" in build_stage
    assert "COPY scripts ./scripts" in build_stage
    assert build_stage.index("COPY hatch_build.py ./") < build_stage.index("python -m build --wheel")
    assert build_stage.index("COPY scripts ./scripts") < build_stage.index("python -m build --wheel")


def test_server_image_installs_oidc_extra_and_docs_name_it():
    root = Path(__file__).resolve().parent.parent
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    assert "[k8s,postgres,oidc]" in dockerfile
    auth_doc = (root / "docs" / "auth.md").read_text(encoding="utf-8")
    assert "The chart needs an image with the `fabrikant[oidc]` extra" not in auth_doc
    assert "pip install 'fabrikant[oidc]'" in auth_doc
    values = (root / "deploy" / "helm" / "fabrikant" / "values.yaml").read_text(encoding="utf-8")
    assert "image with the `oidc` extra" not in values


def test_cwd_with_fabrikant_env_is_the_home(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "fabrikant.env").write_text("")
    assert config.default_home({}, tmp_path / "site-packages", work) == work
    assert (
        config.default_home({"FABRIKANT_HOME": str(tmp_path / "h")}, tmp_path / "site-packages", work) == tmp_path / "h"
    )
