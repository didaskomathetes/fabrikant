"""gitops: dual-identity token resolution (ADR 0010) — dev (builder app) vs. reviewer (reviewer app)."""

from __future__ import annotations

import os
from datetime import UTC, datetime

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


TOKEN_NAMES = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITHUB_REVIEWER_TOKEN",
    "FABRIKANT_GITLAB_TOKEN",
    "FABRIKANT_GITLAB_BUILDER_TOKEN",
    "FABRIKANT_GITLAB_REVIEWER_TOKEN",
)


def _present_token_names(env):
    return {name for name in TOKEN_NAMES if env.get(name)}


def test_identity_env_gitlab_uses_role_token(monkeypatch):
    from fabrikant.hosting.select import spec_context

    reviewer_token = "reviewer-token-1234"
    monkeypatch.setenv("FABRIKANT_GITLAB_REVIEWER_TOKEN", reviewer_token)
    monkeypatch.setenv("FABRIKANT_GITLAB_TOKEN", "general-token-1234")
    monkeypatch.setenv("GITHUB_TOKEN", "github-token-1234")
    with spec_context({"hosting": "gitlab", "gitlab_host": "gitlab.example.com"}):
        env = gitops.identity_env("reviewer")
    assert bool(env["FABRIKANT_GITLAB_TOKEN"] == reviewer_token)
    assert env["FABRIKANT_GITLAB_HOST"] == "gitlab.example.com"
    assert gitops.GH_IDENTITY_VAR not in env
    assert _present_token_names(env) == {"FABRIKANT_GITLAB_TOKEN"}
    assert env["FABRIKANT_GITLAB_REVIEWER_TOKEN"] == ""


def test_identity_env_gitlab_wraps_only_hosting_and_os_errors(monkeypatch):
    from fabrikant.hosting.base import HostingError
    from fabrikant.hosting.select import spec_context

    for exc in (HostingError("no token"), OSError("unreadable token file")):

        def fail(role, exc=exc):
            raise exc

        monkeypatch.setattr("fabrikant.hosting.gitlab.gitlab_token", fail)
        with (
            spec_context({"hosting": "gitlab"}),
            pytest.raises(RuntimeError, match="no GitLab token for identity 'reviewer'"),
        ):
            gitops.identity_env("reviewer")

    def programming_error(role):
        raise ValueError("bad role")

    monkeypatch.setattr("fabrikant.hosting.gitlab.gitlab_token", programming_error)
    with spec_context({"hosting": "gitlab"}), pytest.raises(ValueError, match="bad role"):
        gitops.identity_env("reviewer")


def test_identity_env_gitlab_host_follows_from_github_url(monkeypatch):
    from fabrikant.hosting.select import spec_context

    monkeypatch.setenv("FABRIKANT_GITLAB_REVIEWER_TOKEN", "rev-token-123456")
    monkeypatch.setenv("FABRIKANT_HOSTING", "github")  # server env must not override the project's host
    monkeypatch.setenv("GITHUB_TOKEN", "gh-dev")
    spec = {"github": "https://gitlab.example.org/group/proj", "repo": {"branch": "main", "subpath": "src"}}
    with spec_context(spec):
        env = gitops.identity_env("reviewer")
    assert env["FABRIKANT_GITLAB_TOKEN"] == "rev-token-123456"
    assert env["FABRIKANT_HOSTING"] == "gitlab"
    assert env["FABRIKANT_GITLAB_HOST"] == "gitlab.example.org"
    assert env["GITHUB_TOKEN"] == "" and env["GH_TOKEN"] == ""


def test_identity_env_gitlab_missing_token_raises(monkeypatch):
    from fabrikant.hosting.select import spec_context

    for key in ("FABRIKANT_GITLAB_REVIEWER_TOKEN", "FABRIKANT_GITLAB_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FABRIKANT_GITLAB_TOKEN_FILE", "/nonexistent/token")
    with spec_context({"hosting": "gitlab"}), pytest.raises(RuntimeError, match="FABRIKANT_GITLAB_REVIEWER_TOKEN"):
        gitops.identity_env("reviewer")


def test_cleared_tokens_clears_gitlab_too():
    cleared = gitops.cleared_tokens()
    assert cleared["FABRIKANT_GITLAB_TOKEN"] == ""
    assert cleared["FABRIKANT_GITLAB_BUILDER_TOKEN"] == ""
    assert cleared["FABRIKANT_GITLAB_REVIEWER_TOKEN"] == ""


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


# ---------------------------------------------------------------- token expiry preflight (#534)
NOW = datetime(2026, 1, 1, tzinfo=UTC).timestamp()


def _clear_token_env(monkeypatch, tmp_path, *, reviewer=False):
    keys = (
        ("GITHUB_REVIEWER_TOKEN", "GITHUB_REVIEWER_TOKEN_EXPIRES_AT")
        if reviewer
        else ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN_EXPIRES_AT", "GH_TOKEN_EXPIRES_AT")
    )
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv(gitops.PROJECT_ENV_FILE_VAR, raising=False)
    monkeypatch.setenv(gitops.ENV_FILE_VAR, str(tmp_path / ".env"))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-01-01T00:00:00Z", NOW),
        ("2026-01-01T01:00:00+01:00", NOW),
        ("2026-01-01T00:00:00", NOW),
        (NOW, NOW),
        (str(NOW), NOW),
    ],
)
def test_parse_token_expiry_formats(value, expected):
    assert gitops.parse_token_expiry(value) == pytest.approx(expected)


@pytest.mark.parametrize("value", [None, "", "not-a-date", True, float("nan"), float("inf")])
def test_parse_token_expiry_rejects_invalid_values(value):
    assert gitops.parse_token_expiry(value) is None


def test_token_expiry_from_file_explicit_metadata(monkeypatch, tmp_path):
    _clear_token_env(monkeypatch, tmp_path)
    f = tmp_path / ".env"
    f.write_text("GITHUB_TOKEN=ghp_x\nGITHUB_TOKEN_EXPIRES_AT=2026-01-01T00:00:00Z\n")
    assert gitops.token_expiry("dev") == pytest.approx(NOW)


def test_token_expiry_from_installation_token_mtime_fallback(monkeypatch, tmp_path):
    _clear_token_env(monkeypatch, tmp_path)
    f = tmp_path / ".env"
    f.write_text("GITHUB_TOKEN=ghs_install\n")
    os.utime(f, (NOW - 3590, NOW - 3590))
    mtime = f.stat().st_mtime
    assert gitops.token_expiry("dev") == pytest.approx(mtime + 3600)


def test_token_expiry_unknown_for_non_installation_token_without_metadata(monkeypatch, tmp_path):
    _clear_token_env(monkeypatch, tmp_path)
    f = tmp_path / ".env"
    f.write_text("GITHUB_TOKEN=ghp_x\n")
    assert gitops.token_expiry("dev") is None
    assert gitops.token_expiry_problem("dev", now=NOW) is None


def test_token_expiry_from_ambient_env_metadata(monkeypatch, tmp_path):
    _clear_token_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_TOKEN_EXPIRES_AT", "2026-01-01T00:00:00Z")
    assert gitops.token_expiry("dev") == pytest.approx(NOW)


def test_token_expiry_problem_margin_boundaries(monkeypatch, tmp_path):
    _clear_token_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_TOKEN_EXPIRES_AT", str(NOW + 60))
    problem = gitops.token_expiry_problem("dev", now=NOW)
    assert problem is not None and "dev" in problem and "60" in problem
    # Already expired still names the role and clamps the countdown at 0.
    monkeypatch.setenv("GITHUB_TOKEN_EXPIRES_AT", str(NOW - 10))
    expired = gitops.token_expiry_problem("dev", now=NOW)
    assert expired is not None and "0" in expired
    # Outside the safety margin is fine.
    monkeypatch.setenv("GITHUB_TOKEN_EXPIRES_AT", str(NOW + gitops.TOKEN_EXPIRY_MARGIN_S + 1))
    assert gitops.token_expiry_problem("dev", now=NOW) is None


def test_token_expiry_problem_covers_the_step_timeout(monkeypatch, tmp_path):
    """A token nothing refreshes must outlive the whole step: 50 min do not cover a 1.5 h step (#534)."""
    _clear_token_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_TOKEN_EXPIRES_AT", str(NOW + 3000))
    assert gitops.token_expiry_problem("dev", timeout_s=5400, now=NOW) is not None
    assert gitops.token_expiry_problem("dev", timeout_s=3000 - gitops.TOKEN_EXPIRY_MARGIN_S - 1, now=NOW) is None


def test_token_expiry_problem_of_a_refreshed_token_ignores_the_timeout(monkeypatch, tmp_path):
    """The sandbox gets rotations of the token file while the step runs (#573): only the margin counts."""
    _clear_token_env(monkeypatch, tmp_path)
    f = tmp_path / ".env"
    f.write_text(f"GITHUB_TOKEN=ghs_x\nGITHUB_TOKEN_EXPIRES_AT={NOW + 3000}\n")
    assert gitops.token_expiry_problem("dev", timeout_s=5400, now=NOW) is None
    f.write_text(f"GITHUB_TOKEN=ghs_x\nGITHUB_TOKEN_EXPIRES_AT={NOW + 60}\n")
    assert gitops.token_expiry_problem("dev", timeout_s=5400, now=NOW) is not None


def test_token_expiry_prefers_own_metadata_over_the_shared_file_mtime(monkeypatch, tmp_path):
    """Writing the builder token bumps the mtime but does not make the reviewer token look fresh (#534)."""
    _clear_token_env(monkeypatch, tmp_path, reviewer=True)
    f = tmp_path / ".env"
    f.write_text(f"GITHUB_TOKEN=ghs_new\nGITHUB_REVIEWER_TOKEN=ghs_old\nGITHUB_REVIEWER_TOKEN_EXPIRES_AT={NOW - 60}\n")
    os.utime(f, (NOW, NOW))
    assert gitops.token_expiry_problem("reviewer", now=NOW) is not None


def test_token_expiry_problem_is_skipped_for_gitlab_projects(monkeypatch, tmp_path):
    """GitLab tokens are static project tokens; an unrelated expired GitHub token must not stop the step."""
    from fabrikant.hosting.select import spec_context

    _clear_token_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "expired-github-token")
    monkeypatch.setenv("GITHUB_TOKEN_EXPIRES_AT", str(NOW - 10))
    with spec_context({"hosting": "gitlab"}):
        assert gitops.token_expiry_problem("dev", now=NOW) is None
    # The host also follows from a GitLab URL.
    with spec_context({"github": "https://gitlab.example.org/group/project"}):
        assert gitops.token_expiry_problem("dev", now=NOW) is None
    # A GitHub project still refuses the expired token.
    with spec_context({"hosting": "github"}):
        assert gitops.token_expiry_problem("dev", now=NOW) is not None


def test_token_expiry_problem_ignores_unknown_or_missing_token(monkeypatch, tmp_path):
    _clear_token_env(monkeypatch, tmp_path)
    assert gitops.token_expiry_problem("dev", now=NOW) is None
    monkeypatch.setenv("GITHUB_TOKEN", "qa-token")
    assert gitops.token_expiry_problem("dev", now=NOW) is None


def test_token_expiry_project_override_ignores_ambient_token(monkeypatch, tmp_path):
    _clear_token_env(monkeypatch, tmp_path)
    project = tmp_path / "project.env"
    project.write_text("GITHUB_TOKEN=project-tok\nGITHUB_TOKEN_EXPIRES_AT=2026-01-01T00:00:00Z\n")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-expired")
    monkeypatch.setenv("GITHUB_TOKEN_EXPIRES_AT", "1970-01-01T00:00:00Z")
    with gitops.project_github({"github_env_file": str(project)}):
        assert gitops.token_expiry("dev") == pytest.approx(NOW)


def test_token_expiry_from_ambient_env_matching_file_metadata(monkeypatch, tmp_path):
    _clear_token_env(monkeypatch, tmp_path)
    f = tmp_path / ".env"
    f.write_text("GITHUB_TOKEN=ghs_same\nGITHUB_TOKEN_EXPIRES_AT=2026-01-01T00:00:00Z\n")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_same")
    assert gitops.token_expiry("dev") == pytest.approx(NOW)
