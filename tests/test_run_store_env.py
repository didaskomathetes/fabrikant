"""The removed JSON run store backend fails startup with a migration hint (#62)."""

import pytest

from fabrikant import cli, config, mcp_server


@pytest.mark.parametrize("value", ["json", "sql", " JSON ", "nonsense"])
def test_leftover_run_store_env_is_rejected(monkeypatch, value):
    """Any value fails — ``sql`` is the default, so setting it is redundant (#62)."""
    monkeypatch.setenv(config.RUN_STORE_ENV, value)

    with pytest.raises(ValueError, match="migrate-runs"):
        config.reject_run_store_env()


@pytest.mark.parametrize("value", [None, ""])
def test_unset_or_empty_env_passes(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(config.RUN_STORE_ENV, raising=False)
    else:
        monkeypatch.setenv(config.RUN_STORE_ENV, value)

    assert config.reject_run_store_env() is None


def test_cli_exits_with_the_migration_hint(monkeypatch):
    monkeypatch.setenv(config.RUN_STORE_ENV, "json")
    monkeypatch.setattr(cli, "cmd_list", lambda _args: print("listed"))

    with pytest.raises(SystemExit) as exit_info:
        cli.main(["list"])

    assert "migrate-runs" in str(exit_info.value)


def test_mcp_entry_point_refuses_to_serve(monkeypatch):
    monkeypatch.setenv(config.RUN_STORE_ENV, "json")
    monkeypatch.setattr(mcp_server, "serve_stdio", lambda: None)

    with pytest.raises(SystemExit):
        mcp_server.main()


def test_migrate_runs_is_exempt_from_the_guard(monkeypatch):
    """The rejection hint points at ``migrate-runs``, so the escape hatch itself must not be blocked (#62)."""
    monkeypatch.setenv(config.RUN_STORE_ENV, "json")

    class _Report:
        ok = True

        def lines(self):
            return ["dry run: nothing to import"]

    monkeypatch.setattr("fabrikant.runmigrate.migrate_runs", lambda *args, **kwargs: _Report())

    with pytest.raises(SystemExit) as exit_info:
        cli.main(["migrate-runs", "--dry-run"])

    assert exit_info.value.code == 0  # the migration ran and exited 0 — not the guard's exit
