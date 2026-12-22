"""gitops: dual-identity token resolution (ADR 0010) — dev (builder app) vs. reviewer (reviewer app)."""

from __future__ import annotations

import pytest

from fabrikant import gitops


def test_dev_token_from_env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "dev-tok")
    assert gitops._gh_token_safe("dev") == "dev-tok"


def test_reviewer_token_from_env(monkeypatch):
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "rev-tok")
    assert gitops._gh_token_safe("reviewer") == "rev-tok"


def test_roles_are_independent(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "dev-tok")
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "rev-tok")
    assert gitops._gh_token_safe("dev") != gitops._gh_token_safe("reviewer")


def test_reviewer_falls_back_to_env_file(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_REVIEWER_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    f = tmp_path / ".env"
    f.write_text('GITHUB_REVIEWER_TOKEN="file-tok"\nGITHUB_TOKEN=dev-file\n')
    monkeypatch.setenv("FABRIKANT_ENV_FILE", str(f))
    assert gitops._gh_token_safe("reviewer") == "file-tok"
    assert gitops._gh_token_safe("dev") == "dev-file"


def test_env_wins_over_file(monkeypatch, tmp_path):
    f = tmp_path / ".env"
    f.write_text("GITHUB_TOKEN=file-tok\n")
    monkeypatch.setenv("FABRIKANT_ENV_FILE", str(f))
    monkeypatch.setenv("GITHUB_TOKEN", "env-tok")
    assert gitops._gh_token_safe("dev") == "env-tok"


def test_token_file_is_re_read_on_every_call(monkeypatch, tmp_path):
    """The token file is the live source: a token rotated in the file between calls is picked
    up without a restart (Issue #312). os.environ is not involved — config no longer caches the
    file's token into it at import, so a stale in-memory value cannot shadow the file."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    f = tmp_path / ".env"
    f.write_text("GITHUB_TOKEN=first\n")
    monkeypatch.setenv("FABRIKANT_ENV_FILE", str(f))
    assert gitops._gh_token_safe("dev") == "first"
    f.write_text("GITHUB_TOKEN=rotated\n")  # the external refresh re-writes the file
    assert gitops._gh_token_safe("dev") == "rotated"  # picked up without a restart


def test_identity_env_gitlab_uses_role_token(monkeypatch):
    from fabrikant.hosting.select import spec_context

    monkeypatch.setenv("FABRIKANT_REVIEWER_TOKEN", "rev-tok")
    monkeypatch.setenv("FABRIKANT_GITLAB_TOKEN", "single")
    monkeypatch.setenv("GITHUB_TOKEN", "gh-dev")
    with spec_context({"hosting": "gitlab", "gitlab_host": "gitlab.example.com"}):
        env = gitops.identity_env("reviewer")
    assert env["FABRIKANT_GITLAB_TOKEN"] == "rev-tok"
    assert env["FABRIKANT_GITLAB_HOST"] == "gitlab.example.com"
    assert env[gitops.GH_IDENTITY_VAR] == "reviewer"
    assert env["GITHUB_TOKEN"] == "" and env["GH_TOKEN"] == ""


def test_identity_env_gitlab_missing_token_raises(monkeypatch):
    from fabrikant.hosting.select import spec_context

    for key in ("FABRIKANT_REVIEWER_TOKEN", "FABRIKANT_GITLAB_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FABRIKANT_GITLAB_TOKEN_FILE", "/nonexistent/token")
    with spec_context({"hosting": "gitlab"}), pytest.raises(RuntimeError, match="FABRIKANT_REVIEWER_TOKEN"):
        gitops.identity_env("reviewer")


def test_cleared_tokens_clears_gitlab_too():
    cleared = gitops.cleared_tokens()
    assert cleared["FABRIKANT_GITLAB_TOKEN"] == ""
    assert cleared["FABRIKANT_BUILDER_TOKEN"] == ""
    assert cleared["FABRIKANT_REVIEWER_TOKEN"] == ""


def test_missing_reviewer_token_raises(monkeypatch):
    monkeypatch.delenv("GITHUB_REVIEWER_TOKEN", raising=False)
    monkeypatch.setenv("FABRIKANT_ENV_FILE", "/nonexistent/.env")
    with pytest.raises(RuntimeError, match="GITHUB_REVIEWER_TOKEN"):
        gitops._gh_token("reviewer")


def test_missing_dev_token_raises(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("FABRIKANT_ENV_FILE", "/nonexistent/.env")
    with pytest.raises(RuntimeError, match="GITHUB_TOKEN"):
        gitops._gh_token("dev")


def test_unknown_role_raises():
    with pytest.raises(ValueError, match="role"):
        gitops._gh_token_safe("hacker")


def test_token_source_prefers_the_env_files_carried_in_the_mapping(tmp_path, monkeypatch):
    ambient = tmp_path / "ambient.env"
    project = tmp_path / "project.env"
    explicit = tmp_path / "explicit.env"
    monkeypatch.setenv(gitops.ENV_FILE_VAR, str(ambient))
    env = {gitops.GH_IDENTITY_VAR: "dev", gitops.ENV_FILE_VAR: str(project)}
    assert gitops.token_source(env) == (str(project), gitops.GH_TOKEN_ENV["dev"])
    # The project override marker wins over an inherited FABRIKANT_ENV_FILE.
    env[gitops.PROJECT_ENV_FILE_VAR] = str(explicit)
    assert gitops.token_source(env) == (str(explicit), gitops.GH_TOKEN_ENV["dev"])
    # Without a path in the mapping the ambient token file stays the fallback.
    assert gitops.token_source({gitops.GH_IDENTITY_VAR: "reviewer"}) == (
        str(ambient),
        gitops.GH_TOKEN_ENV["reviewer"],
    )
