"""Host git commands run without repository hooks and fsmonitor (fabrikant.gitenv)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from fabrikant import config, gitops, sandbox
from fabrikant.gitops import env as gitenv
from fabrikant.relay.workspace import Workspace

# Hooks the tests below would trigger if hooks ran.
HOOK_NAMES = ("pre-commit", "commit-msg", "post-commit", "pre-push", "post-checkout", "reference-transaction")


# ---------------------------------------------------------------- environment
def test_append_config_appends_to_existing_entries():
    env = gitenv.append_config(
        {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"}, [("d.e", "f")]
    )
    assert env == {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "a.b",
        "GIT_CONFIG_VALUE_0": "c",
        "GIT_CONFIG_KEY_1": "d.e",
        "GIT_CONFIG_VALUE_1": "f",
    }


@pytest.mark.parametrize("count", ["", "x", "-1", " "])
def test_append_config_restarts_on_a_malformed_count(count):
    env = gitenv.append_config({"GIT_CONFIG_COUNT": count}, [("d.e", "f")])
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert (env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]) == ("d.e", "f")


def test_hardened_git_env_turns_hooks_and_fsmonitor_off(monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    monkeypatch.setenv("FABRIKANT_TEST_MARKER", "kept")
    env = gitenv.hardened_git_env()
    assert env["FABRIKANT_TEST_MARKER"] == "kept"  # the process environment is the default base
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert (env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]) == ("core.hooksPath", os.devnull)
    assert (env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_VALUE_1"]) == ("core.fsmonitor", "false")


def test_hardened_git_env_builds_on_a_given_base_and_wins_over_it():
    env = gitenv.hardened_git_env(
        {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "h"}
    )
    assert env["GIT_CONFIG_COUNT"] == "3"
    assert env["GIT_CONFIG_VALUE_0"] == "h"  # preserved, but the later entry wins in git
    assert (env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_VALUE_1"]) == ("core.hooksPath", os.devnull)


# ---------------------------------------------------------------- host git commands
def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def hooked(tmp_path: Path) -> tuple[Path, Path]:
    """A repo with a bare origin whose hooks and fsmonitor each record their name in a log, if they ever run.

    Returns (repo, log)."""
    log = tmp_path / "ran.log"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name in (*HOOK_NAMES, "fsmonitor"):
        script = hooks / name
        script.write_text(f'#!/bin/sh\necho "$(basename "$0")" >> "{log}"\n')
        script.chmod(0o755)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    (repo / "f.txt").write_text("x")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "c1")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    # Only now: the setup above must not fill the log.
    _git(repo, "config", "core.hooksPath", str(hooks))
    _git(repo, "config", "core.fsmonitor", str(hooks / "fsmonitor"))
    return repo, log


def _ran(log: Path) -> list[str]:
    return log.read_text().split() if log.exists() else []


def test_the_fixture_hooks_run_without_the_hardened_env(hooked):
    repo, log = hooked
    (repo / "g.txt").write_text("y")
    _git(repo, "add", "g.txt")
    _git(repo, "commit", "-q", "-m", "plain")
    assert {"pre-commit", "commit-msg", "reference-transaction", "fsmonitor"} <= set(_ran(log))


def test_relay_workspace_commit_and_push_run_no_hooks(hooked):
    repo, log = hooked
    ws = Workspace(repo, 7)
    (repo / "g.txt").write_text("y")
    ws.commit(["g.txt"], "relay", ("a", "a@b"))
    ws.git("status")
    ws.git("push", "-q", "origin", "HEAD:refs/heads/relay")
    assert _git(repo, "log", "-1", "--format=%s").strip() == "relay"
    assert _ran(log) == []


def test_sandbox_exchange_runs_no_hooks(hooked):
    repo, log = hooked
    (repo / "g.txt").write_text("y")  # uncommitted: the exchange builds a commit of the worktree state
    ex = sandbox.prepare_exchange("sid-hooks", str(repo))
    try:
        assert sandbox.default_branch_refs(str(repo)) == ("refs/remotes/origin/main",)
    finally:
        sandbox.discard_exchange(ex, str(repo))
    assert _ran(log) == []


def test_run_worktree_add_runs_no_hooks(hooked, tmp_path, monkeypatch):
    repo, log = hooked
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    wt = gitops.ensure_worktree({"name": "p", "root": str(repo), "repo": {"branch": "main"}}, "r1")
    assert (wt / "f.txt").is_file()
    assert gitops.remove_worktree(repo, wt) is True
    assert _ran(log) == []
