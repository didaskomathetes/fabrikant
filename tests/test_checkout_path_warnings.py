"""Warnings for checkout-only `{fabrikant_home}/scripts` and `{fabrikant_home}/.venv` paths."""

from __future__ import annotations

import pytest

from fabrikant import cli, specs
from fabrikant.i18n import t
from fabrikant.specs import checkout_paths


def _spec(tmp_path, *steps, **extra):
    return {"name": "p", "root": str(tmp_path), "loops": {"l": {"steps": list(steps)}}, **extra}


def _warning(where: str, path: str, replacement: str) -> str:
    return t("specs.checkout_only_path_warning", where=where, path=path, replacement=replacement)


def test_no_warnings_for_portable_variables_or_unrelated_home_paths(tmp_path):
    spec = _spec(
        tmp_path,
        {
            "type": "shell",
            "cmd": 'python3 "{fabrikant_scripts}/pr-status.py" && "{fabrikant_python}" -V',
            "env": {"DATA": "{fabrikant_home}/runs", "OTHER": "{fabrikant_home}/scriptsX"},
        },
        description="{fabrikant_home}/scripts/readme",
    )
    # Description is still user-visible text: one warning, but the portable variables are not flagged.
    warnings = checkout_paths.checkout_path_warnings(spec)
    assert warnings == [_warning("description", "{fabrikant_home}/scripts", "{fabrikant_scripts}")]


def test_warns_for_scripts_and_venv_paths_with_location_and_hint(tmp_path):
    spec = _spec(
        tmp_path,
        {
            "type": "shell",
            "cmd": 'python3 "{fabrikant_home}/scripts/pr-status.py"',
            "env": {"PYTHON": "{fabrikant_home}/.venv/bin/python"},
        },
    )
    warnings = checkout_paths.checkout_path_warnings(spec)
    assert warnings == [
        _warning("loop l step 0 cmd", "{fabrikant_home}/scripts", "{fabrikant_scripts}"),
        _warning("loop l step 0 env.PYTHON", "{fabrikant_home}/.venv", "{fabrikant_python}"),
    ]


def test_warns_for_bare_directory_and_nested_trigger_values(tmp_path):
    spec = {
        "name": "p",
        "root": str(tmp_path),
        "vars": {"helper": "{fabrikant_home}/scripts/x.py"},
        "loops": {
            "l": {
                "triggers": [{"type": "on_pr", "repo": "o/r", "template": "{fabrikant_home}/.venv/bin/python"}],
                "steps": [{"type": "shell", "cmd": "ls {fabrikant_home}/scripts"}],
            }
        },
    }
    warnings = checkout_paths.checkout_path_warnings(spec)
    assert warnings == [
        _warning("vars.helper", "{fabrikant_home}/scripts", "{fabrikant_scripts}"),
        _warning("loop l trigger 0 template", "{fabrikant_home}/.venv", "{fabrikant_python}"),
        _warning("loop l step 0 cmd", "{fabrikant_home}/scripts", "{fabrikant_scripts}"),
    ]


def test_warns_for_both_kinds_in_one_string_and_ignores_non_strings(tmp_path):
    spec = {
        "name": None,
        "root": 123,
        "loops": {
            "l": {
                "steps": [
                    {
                        "type": "shell",
                        "cmd": "python3 {fabrikant_home}/scripts/a.py && {fabrikant_home}/.venv/bin/python x",
                        "timeout": 30,
                    }
                ]
            }
        },
    }
    warnings = checkout_paths.checkout_path_warnings(spec)
    assert warnings == [
        _warning("loop l step 0 cmd", "{fabrikant_home}/scripts", "{fabrikant_scripts}"),
        _warning("loop l step 0 cmd", "{fabrikant_home}/.venv", "{fabrikant_python}"),
    ]


def test_internal_loader_metadata_is_not_scanned(tmp_path):
    spec = _spec(tmp_path, {"type": "shell", "cmd": "true"})
    spec["_path"] = "/x/{fabrikant_home}/scripts/a.py"
    spec["_error"] = "{fabrikant_home}/.venv/bin/python"
    assert checkout_paths.checkout_path_warnings(spec) == []


def test_malformed_spec_shapes_are_ignored():
    assert checkout_paths.checkout_path_warnings({"loops": {"a": None, "b": {"steps": "x", "triggers": [1]}}}) == []


def test_validate_warns_and_still_succeeds(tmp_path, capsys):
    spec = tmp_path / "p.fabrikant.yaml"
    spec.write_text(
        f"name: p\nroot: {tmp_path}\nloops:\n  l:\n    steps:\n"
        "      - {type: shell, cmd: 'python3 \"{fabrikant_home}/scripts/x.py\"'}\n"
        "      - {type: shell, cmd: '\"{fabrikant_home}/.venv/bin/python\" -V'}\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc:
        cli.main(["validate", "--offline", str(spec)])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert _warning("loop l step 0 cmd", "{fabrikant_home}/scripts", "{fabrikant_scripts}") in out
    assert _warning("loop l step 1 cmd", "{fabrikant_home}/.venv", "{fabrikant_python}") in out


def test_spec_loading_logs_warning_once(tmp_path, projects_dir, caplog, monkeypatch):
    spec = projects_dir / "p.fabrikant.yaml"
    spec.write_text(
        f"name: p\nroot: {tmp_path}\nloops:\n  l:\n    steps:\n"
        "      - {type: shell, cmd: 'python3 \"{fabrikant_home}/scripts/x.py\"'}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(specs, "_logged_identity_warnings", set())
    with caplog.at_level("WARNING"):
        specs.load_projects()
        specs.load_projects()
    records = [r.getMessage() for r in caplog.records if "{fabrikant_home}/scripts" in r.getMessage()]
    assert len(records) == 1
    assert "{fabrikant_scripts}" in records[0]
