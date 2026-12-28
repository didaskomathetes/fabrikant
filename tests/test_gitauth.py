"""git authentication against the code host (`fabrikant.gitauth`, `Provider.git_http_headers`)."""

from __future__ import annotations

import base64
import subprocess

import pytest

from fabrikant.gitops import auth as gitauth
from fabrikant.hosting import GitLabProvider, spec_context
from fabrikant.hosting.github import GitHubProvider
from fabrikant.hosting.select import provider_for_remote

TOKEN = "glpat-test"
BASIC = "Basic " + base64.b64encode(f"oauth2:{TOKEN}".encode()).decode()


@pytest.fixture(autouse=True)
def gitlab_token(monkeypatch):
    monkeypatch.setenv("FABRIKANT_GITLAB_TOKEN", TOKEN)
    monkeypatch.delenv("FABRIKANT_GITLAB_HOST", raising=False)


@pytest.mark.parametrize(
    ("base_url", "remote", "authenticated"),
    [
        (None, "https://gitlab.com/o/r.git", True),
        (None, "https://evil.example/o/r.git", False),  # another host never gets the token
        (None, "http://gitlab.com/o/r.git", False),  # no downgrade to plain http
        (None, "https://user:pw@gitlab.com/o/r.git", False),  # the remote's own credentials win
        (None, "git@gitlab.com:o/r.git", False),  # ssh: git's own keys
        ("http://127.0.0.1:8929/api/v4", "http://127.0.0.1:8929/o/r.git", True),  # a plain-http test server
    ],
)
def test_gitlab_sends_its_token_only_to_its_own_host(base_url, remote, authenticated):
    headers = GitLabProvider(base_url=base_url).git_http_headers(remote)

    assert headers == ({"Authorization": BASIC} if authenticated else {})


def test_gitlab_without_token_sends_nothing(monkeypatch):
    monkeypatch.delenv("FABRIKANT_GITLAB_TOKEN")
    monkeypatch.setenv("FABRIKANT_GITLAB_TOKEN_FILE", "/nonexistent/token")

    assert GitLabProvider().git_http_headers("https://gitlab.com/o/r.git") == {}


def test_github_leaves_git_to_its_credential_setup():
    assert GitHubProvider().git_http_headers("https://github.com/o/r.git") == {}


def test_provider_for_remote_takes_the_host_from_the_configuration():
    """The remote names the kind of host, never the host the token goes to."""
    spec = {"gitlab_host": "gitlab.example.org"}

    trusted = provider_for_remote("https://gitlab.example.org/o/r.git", spec)
    stranger = provider_for_remote("https://other.example/o/r.git", spec)

    assert trusted.git_http_headers("https://gitlab.example.org/o/r.git") == {"Authorization": BASIC}
    assert stranger.git_http_headers("https://other.example/o/r.git") == {}
    assert provider_for_remote("https://github.com/o/r.git", spec).name == "github"
    assert provider_for_remote("/srv/o/r.git", {"hosting": "gitlab"}).name == "gitlab"


def test_with_http_headers_appends_to_existing_config():
    env = gitauth.with_http_headers(
        {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"},
        "https://gitlab.com/o/r.git",
        {"Authorization": "Basic x"},
    )

    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_1"] == "http.https://gitlab.com/.extraHeader"
    assert env["GIT_CONFIG_VALUE_1"] == "Authorization: Basic x"
    assert env["GIT_CONFIG_KEY_0"] == "a.b"


def _repo(tmp_path, remote: str):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", remote], check=True)
    return tmp_path


def test_remote_env_configures_git_for_a_gitlab_origin(tmp_path):
    root = _repo(tmp_path, "https://gitlab.example.org/o/r.git")

    with spec_context({"hosting": "gitlab", "gitlab_host": "gitlab.example.org"}):
        env = gitauth.remote_env(root)

    assert env is not None
    shown = subprocess.run(
        ["git", "-C", str(root), "config", "--get", "http.https://gitlab.example.org/.extraHeader"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert shown.stdout.strip() == f"Authorization: {BASIC}"  # git reads it; the remote URL stays clean


@pytest.mark.parametrize(
    ("remote", "spec"),
    [
        ("https://github.com/o/r.git", {}),
        ("https://gitlab.example.org/o/r.git", {}),  # GitLab host not configured: gitlab.com is not this host
        ("/srv/origin.git", {"hosting": "gitlab"}),
    ],
)
def test_remote_env_is_none_where_git_keeps_its_own_setup(tmp_path, remote, spec):
    with spec_context(spec):
        assert gitauth.remote_env(_repo(tmp_path, remote)) is None


def test_remote_env_without_origin_is_none(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    assert gitauth.remote_env(tmp_path) is None


def test_remote_env_ignores_an_unknown_hosting(tmp_path):
    with spec_context({"hosting": "nowhere"}):
        assert gitauth.remote_env(_repo(tmp_path, "https://h.example/o/r.git")) is None


@pytest.mark.parametrize(
    "remote",
    ["https://github.com/o/r.git", "https://GitHub.com/o/r.git", "https://user@github.com/o/r.git"],
)
def test_github_token_env_sends_basic_auth_to_github(remote):
    env = gitauth.github_token_env({"KEEP": "1"}, remote, "tok")

    assert env is not None and env["KEEP"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"] == "Authorization: Basic " + base64.b64encode(b"x-access-token:tok").decode()


@pytest.mark.parametrize(
    "remote",
    [
        "https://codeberg.org/o/r.git",
        "https://github.com.example.org/o/r.git",
        "https://github.com@example.org/o/r.git",
        "https://example.org/github.com/r.git",
        "http://github.com/o/r.git",
        "git@github.com:o/r.git",
        "",
    ],
)
def test_github_token_env_refuses_other_remotes(remote):
    assert gitauth.github_token_env({}, remote, "tok") is None


def test_origin_url_push_is_the_pushurl(tmp_path):
    root = _repo(tmp_path, "https://github.com/o/r.git")
    assert gitauth.origin_url(root, push=True) == "https://github.com/o/r.git"  # no pushurl: the fetch URL
    subprocess.run(
        ["git", "-C", str(root), "remote", "set-url", "--push", "origin", "https://mirror.example/r.git"], check=True
    )

    assert gitauth.origin_url(root) == "https://github.com/o/r.git"
    assert gitauth.origin_url(root, push=True) == "https://mirror.example/r.git"


def test_remote_env_for_a_push_follows_the_pushurl(tmp_path):
    root = _repo(tmp_path, "https://other.example/o/r.git")
    subprocess.run(
        ["git", "-C", str(root), "remote", "set-url", "--push", "origin", "https://gitlab.example.org/o/r.git"],
        check=True,
    )

    with spec_context({"hosting": "gitlab", "gitlab_host": "gitlab.example.org"}):
        assert gitauth.remote_env(root) is None
        env = gitauth.remote_env(root, push=True)

    assert env is not None
    assert "http.https://gitlab.example.org/.extraHeader" in env.values()


def test_project_remote_is_the_origin_of_the_root(tmp_path):
    root = _repo(tmp_path, "https://github.com/o/r.git")
    assert gitauth.project_remote({"root": str(root)}) == "https://github.com/o/r.git"

    subprocess.run(["git", "-C", str(root), "remote", "remove", "origin"], check=True)
    assert gitauth.project_remote({"root": str(root)}) is None
    assert gitauth.project_remote({"root": str(tmp_path / "missing")}) is None
    assert gitauth.project_remote({}) is None
