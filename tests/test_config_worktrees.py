"""config: worktree root outside the source checkout (ADR 0047, addendum 2026-11-03)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fabrikant import config


def test_explicit_env_wins(tmp_path):
    env = {config.WORKTREES_ENV: str(tmp_path / "wt"), "XDG_STATE_HOME": "/ignored"}
    assert config.default_worktrees_dir(tmp_path, env) == tmp_path / "wt"


def test_explicit_env_expands_user(tmp_path):
    env = {config.WORKTREES_ENV: "~/fabrikant-wt"}
    assert config.default_worktrees_dir(tmp_path, env) == Path.home() / "fabrikant-wt"


def test_xdg_state_home(tmp_path):
    home = tmp_path / "fabrikant"
    home.mkdir()
    got = config.default_worktrees_dir(home, {"XDG_STATE_HOME": str(tmp_path / "state")})
    assert got == tmp_path / "state" / "fabrikant" / "worktrees" / config.install_id(home)


def test_falls_back_to_local_state(tmp_path):
    got = config.default_worktrees_dir(tmp_path, {config.WORKTREES_ENV: "  ", "XDG_STATE_HOME": ""})
    assert got.parent == Path.home() / ".local" / "state" / "fabrikant" / "worktrees"


def test_default_is_outside_the_checkout(tmp_path):
    """Core of the decision: not under FABRIKANT_HOME and not in the repo above it (IDE index)."""
    repo = tmp_path / "repo"
    home = repo / "fabrikant"
    home.mkdir(parents=True)
    got = config.default_worktrees_dir(home, {"XDG_STATE_HOME": str(tmp_path / "state")})
    assert not got.is_relative_to(repo)


def test_install_id_stable_and_distinct(tmp_path):
    a, b = tmp_path / "a" / "fabrikant", tmp_path / "b" / "fabrikant"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    first = config.install_id(a)
    again = config.install_id(a)
    assert first == again  # stable: a second call returns the same
    assert first != config.install_id(b)  # same folder name, different installation
    assert first.startswith("fabrikant-")


def test_user_home_without_home_gives_a_clear_error(monkeypatch):
    """No HOME and no passwd entry: the error names the way out instead of a bare Path.home() failure."""

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", staticmethod(no_home))
    with pytest.raises(RuntimeError, match="HOME.*FABRIKANT_HOME"):
        config.user_home()
    with pytest.raises(RuntimeError, match="cannot determine the home directory"):
        config.default_worktrees_dir(Path("/x/fabrikant"), {})


def test_user_home_is_the_normal_home(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    assert config.user_home() == tmp_path
