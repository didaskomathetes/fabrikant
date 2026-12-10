"""The removed JSON run store backend fails startup with a migration hint (#62).

Both removed variables are rejected: ``FABRIKANT_RUN_STORE`` (backend switch) and ``FABRIKANT_SESSIONLOG``
(location of the local session log file of the JSON backend)."""

import pytest

from fabrikant import cli, config, mcp_server

REMOVED = sorted(config.REMOVED_RUN_STORE_ENVS)


@pytest.mark.parametrize("value", ["json", "sql", " JSON ", "nonsense"])
def test_leftover_run_store_env_is_rejected(monkeypatch, value):
    """Any value fails — ``sql`` is the default, so setting it is redundant (#62)."""
    monkeypatch.setenv(config.RUN_STORE_ENV, value)

    with pytest.raises(ValueError, match="FABRIKANT_RUN_STORE.*migrate-runs"):
        config.reject_run_store_env()


def test_leftover_sessionlog_env_is_rejected_with_its_path(monkeypatch):
    """The hint names the file, so ``migrate-runs --sessionlog`` can still import it."""
    monkeypatch.setenv(config.SESSIONLOG_ENV, "/data/old/sessionlog.db")

    with pytest.raises(ValueError, match="FABRIKANT_SESSIONLOG") as error:
        config.reject_run_store_env()

    assert "migrate-runs --sessionlog /data/old/sessionlog.db" in str(error.value)


@pytest.mark.parametrize("env", REMOVED)
@pytest.mark.parametrize("value", [None, "", "  "])
def test_unset_or_blank_env_passes(monkeypatch, env, value):
    if value is not None:
        monkeypatch.setenv(env, value)

    assert config.reject_run_store_env() is None


@pytest.mark.parametrize("env", REMOVED)
def test_cli_exits_with_the_migration_hint(monkeypatch, env):
    monkeypatch.setenv(env, "json")
    monkeypatch.setattr(cli, "cmd_list", lambda _args: print("listed"))

    with pytest.raises(SystemExit) as exit_info:
        cli.main(["list"])

    assert env in str(exit_info.value) and "migrate-runs" in str(exit_info.value)


@pytest.mark.parametrize("env", REMOVED)
def test_mcp_entry_point_refuses_to_serve(monkeypatch, env):
    monkeypatch.setenv(env, "json")
    monkeypatch.setattr(mcp_server, "serve_stdio", lambda: None)

    with pytest.raises(SystemExit) as exit_info:
        mcp_server.main()

    assert env in str(exit_info.value)


@pytest.mark.parametrize("env", REMOVED)
def test_migrate_runs_is_exempt_from_the_guard(monkeypatch, env):
    """The rejection hint points at ``migrate-runs``, so the escape hatch itself must not be blocked (#62)."""
    monkeypatch.setenv(env, "json")

    class _Report:
        ok = True

        def lines(self):
            return ["dry run: nothing to import"]

    monkeypatch.setattr("fabrikant.runmigrate.migrate_runs", lambda *args, **kwargs: _Report())

    with pytest.raises(SystemExit) as exit_info:
        cli.main(["migrate-runs", "--dry-run"])

    assert exit_info.value.code == 0  # the migration ran and exited 0 — not the guard's exit
