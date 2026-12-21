"""Host-side git steps commit with an identity on a fresh installation (issue #888)."""

from __future__ import annotations

import subprocess

import pytest

from fabrikant.pushpolicy import LOCAL_IDENTITY
from fabrikant.steps.git import _git

_IDENTITY_VARS = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL")


@pytest.fixture
def bare_repo(tmp_path, monkeypatch):
    """A repository on a host with no git identity anywhere; git may not guess one from the host name."""
    home = tmp_path / "home"
    home.mkdir()
    global_config = home / ".gitconfig"
    global_config.write_text("[user]\n\tuseConfigOnly = true\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in _IDENTITY_VARS:
        monkeypatch.delenv(var, raising=False)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    return repo


def _identities(repo) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%an <%ae> | %cn <%ce>"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_plain_git_has_no_identity_here(bare_repo):
    """The fixture reproduces the fresh installation: git itself refuses to commit."""
    p = subprocess.run(["git", "-C", str(bare_repo), "commit", "-q", "-m", "x"], capture_output=True, text=True)
    assert p.returncode != 0


def test_commit_falls_back_to_the_local_identity(bare_repo):
    _git({}, bare_repo, "commit", "-q", "-m", "x")
    name, email = LOCAL_IDENTITY["GIT_AUTHOR_NAME"], LOCAL_IDENTITY["GIT_AUTHOR_EMAIL"]
    assert _identities(bare_repo) == f"{name} <{email}> | {name} <{email}>"


def test_repository_config_wins_over_the_fallback(bare_repo):
    subprocess.run(["git", "-C", str(bare_repo), "config", "user.name", "Repo Bot"], check=True)
    subprocess.run(["git", "-C", str(bare_repo), "config", "user.email", "repo@example.invalid"], check=True)
    _git({}, bare_repo, "commit", "-q", "-m", "x")
    assert _identities(bare_repo) == "Repo Bot <repo@example.invalid> | Repo Bot <repo@example.invalid>"


def test_operator_env_wins_over_config_and_fallback(bare_repo, monkeypatch):
    subprocess.run(["git", "-C", str(bare_repo), "config", "user.name", "Repo Bot"], check=True)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Operator")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "op@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Operator")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "op@example.invalid")
    _git({}, bare_repo, "commit", "-q", "-m", "x")
    assert _identities(bare_repo) == "Operator <op@example.invalid> | Operator <op@example.invalid>"


def test_each_part_falls_back_on_its_own(bare_repo):
    """A configured name is kept; only the missing address comes from the fallback."""
    subprocess.run(["git", "-C", str(bare_repo), "config", "user.name", "Repo Bot"], check=True)
    _git({}, bare_repo, "commit", "-q", "-m", "x")
    email = LOCAL_IDENTITY["GIT_AUTHOR_EMAIL"]
    assert _identities(bare_repo) == f"Repo Bot <{email}> | Repo Bot <{email}>"


def test_partial_operator_env_is_completed(bare_repo, monkeypatch):
    """Only the author is set: the committer gets the fallback, the author stays."""
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Operator")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "op@example.invalid")
    _git({}, bare_repo, "commit", "-q", "-m", "x")
    name, email = LOCAL_IDENTITY["GIT_COMMITTER_NAME"], LOCAL_IDENTITY["GIT_COMMITTER_EMAIL"]
    assert _identities(bare_repo) == f"Operator <op@example.invalid> | {name} <{email}>"


def test_read_only_commands_skip_the_identity_lookup(bare_repo, monkeypatch):
    """Only committing subcommands pay for the config lookup."""
    import fabrikant.steps.git as git_step

    calls: list[str] = []
    monkeypatch.setattr(git_step, "_configured", lambda base, key, env: calls.append(key) or False)
    _git({}, bare_repo, "status", "--porcelain")
    assert calls == []
    _git({}, bare_repo, "commit", "-q", "-m", "x")
    assert calls == ["user.name", "user.email"]
