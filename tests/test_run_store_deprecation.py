"""The deprecated JSON run store warns at CLI and MCP startup (#62)."""

import pytest

from fabrikant import cli, config, mcp_server


@pytest.mark.parametrize("value", ["json", " JSON "])
def test_json_backend_is_reported_as_deprecated(monkeypatch, value):
    monkeypatch.setenv(config.RUN_STORE_ENV, value)

    warning = config.run_store_deprecation()

    assert warning is not None
    assert "migrate-runs" in warning


@pytest.mark.parametrize("value", [None, "", "sql", "nonsense"])
def test_other_values_do_not_warn(monkeypatch, capsys, value):
    if value is None:
        monkeypatch.delenv(config.RUN_STORE_ENV, raising=False)
    else:
        monkeypatch.setenv(config.RUN_STORE_ENV, value)

    config.warn_deprecated_run_store()

    assert capsys.readouterr().err == ""


def test_cli_warns_on_stderr_only(monkeypatch, capsys):
    monkeypatch.setenv(config.RUN_STORE_ENV, config.RUN_STORE_JSON)
    monkeypatch.setattr(cli, "cmd_list", lambda _args: print("listed"))

    cli.main(["list"])

    out, err = capsys.readouterr()
    assert out == "listed\n"
    assert config.run_store_deprecation() in err


def test_mcp_entry_point_warns_before_serving(monkeypatch, capsys):
    monkeypatch.setenv(config.RUN_STORE_ENV, config.RUN_STORE_JSON)
    monkeypatch.setattr(mcp_server, "serve_stdio", lambda: None)

    mcp_server.main()

    out, err = capsys.readouterr()
    assert out == ""
    assert config.run_store_deprecation() in err
