"""``scripts/contract.py`` (issue #134): the committed list of public names and the breaking-change check."""

import subprocess
import sys

import pytest

from fabrikant import config

sys.path.insert(0, str(config.PACKAGE_DIR.parents[1] / "scripts"))

import contract  # noqa: E402  # pyright: ignore[reportMissingImports]  # a script, not part of the package

Entry = contract.Entry


def test_committed_list_is_current():
    assert contract.main(["--check"]) == 0


def test_list_covers_every_kind_of_name():
    names = contract.load(contract.CONTRACT)

    assert names["cli/run/<project>"].required
    assert "mcp/get_run/run_id" in names
    assert names["template/develop/repo"].required and not names["template/develop/base"].required
    assert "env/FABRIKANT_HOME" in names
    assert "variable/issue_title" in names
    assert "spec/step-type/shell" in names and names["spec/step-type/shell/cmd"].constraint
    assert names["spec/trigger-type/on_alert/secret_env"].required_when == {"source": ('"cloudwatch"', '"sentry"')}
    assert names["helm/fabrikant/auth/mode"].values == ('"local"', '"oidc"')  # from values.schema.json
    assert names["helm/fabrikant-steps/networkPolicy/blockedCidrs"] == Entry()  # a key of values.yaml: path only


def test_render_and_load_round_trip(tmp_path):
    names = {
        "a": Entry(),
        "a/b": Entry(required=True, types=("string",), values=('"x"',), closed=True),
        "a/c": Entry(constraint=True, required_when={"source": ('"sentry"', '"cloudwatch"')}),
    }
    path = tmp_path / "c.json"
    path.write_text(contract.render(names))

    assert contract.load(path) == names


BASE = {
    "cli/run": Entry(),
    "cli/run/--note": Entry(types=("value",)),
    "spec": Entry(types=("object",)),
    "spec/mode": Entry(types=("boolean", "string"), values=('"head"', '"updated"')),
    "spec/count": Entry(types=("integer",)),
    "spec/step-type/shell": Entry(),
    "spec/step-type/shell/cmd": Entry(required=True, constraint=True),
    "helm/chart": Entry(types=("object",)),
    "helm/chart/port": Entry(types=("number",)),
}


def _changes(**edits) -> list[str]:
    """Breaking changes after replacing (``None``: removing) entries of ``BASE``; ``__`` stands for ``/``."""
    new = dict(BASE)
    for name, entry in edits.items():
        key = name.replace("__", "/")
        if entry is None:
            del new[key]
        else:
            new[key] = entry
    return contract.breaking_changes(BASE, new)


@pytest.mark.parametrize(
    "edits",
    [
        {},
        {"cli__run__--dry": Entry()},  # new optional argument
        {"cli__new": Entry(), "cli__new__<x>": Entry(required=True)},  # new command with a required argument
        {"spec__mode": Entry(types=("boolean", "string"))},  # any string now
        {"spec__count": Entry(types=("number",))},  # number includes integer
        {"spec__step-type__shell__cmd": None},  # a rule dropped
        {"spec__step-type__new": Entry(), "spec__step-type__new__x": Entry(required=True, constraint=True)},
        {"helm__chart__extra": Entry(types=("string",))},  # a new optional values key
    ],
)
def test_compatible_changes_pass(edits):
    assert _changes(**edits) == []


@pytest.mark.parametrize(
    ("edits", "expected"),
    [
        ({"cli__run__--note": None}, ["cli/run/--note: removed"]),
        ({"cli__run": None, "cli__run__--note": None}, ["cli/run: removed"]),  # reported once
        ({"cli__run__<x>": Entry(required=True)}, ["cli/run/<x>: new and required"]),
        ({"cli__run__--note": Entry(required=True, types=("value",))}, ["cli/run/--note: is now required"]),
        (
            {"spec__mode": Entry(types=("string",), values=BASE["spec/mode"].values)},
            ["spec/mode: no longer accepts type: boolean"],
        ),
        (
            {"spec__mode": Entry(types=BASE["spec/mode"].types, values=('"head"',))},
            ['spec/mode: no longer accepts value: "updated"'],
        ),
        ({"spec__count": Entry(types=("integer",), values=("1",))}, ["spec/count: now restricts the value"]),
        ({"spec": Entry(types=("object",), closed=True)}, ["spec: no longer accepts unknown fields"]),
        (
            {"spec__step-type__shell__cwd": Entry(required=True, constraint=True)},
            ["spec/step-type/shell/cwd: new and required"],
        ),
        (
            {"spec__step-type__shell__mode": Entry(constraint=True, values=('"a"',))},
            ["spec/step-type/shell/mode: new restriction"],
        ),
        ({"helm__chart__port": None}, ["helm/chart/port: removed"]),
        ({"helm__chart__port": Entry(types=("string",))}, ["helm/chart/port: no longer accepts type: number"]),
    ],
)
def test_breaking_changes_are_reported(edits, expected):
    assert _changes(**edits) == expected


def test_schema_fields_rules_and_alternatives():
    names = contract.schema_entries(
        {
            "type": "object",
            "required": ["name"],
            "additionalProperties": False,
            "properties": {
                "name": {"type": "string"},
                "reconcile": {"oneOf": [{"type": "boolean"}, {"type": "string", "enum": ["head"]}]},
                "free": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                "slack": {
                    "oneOf": [{"type": "string"}, {"type": "object", "required": ["url"], "properties": {"url": {}}}]
                },
            },
            "patternProperties": {"^x-/": {}},
            "$defs": {
                "step": {
                    "type": "object",
                    "properties": {"type": {"type": "string"}},
                    "allOf": [{"if": {"properties": {"type": {"const": "shell"}}}, "then": {"required": ["cmd"]}}],
                }
            },
        }
    )

    assert names["spec"].closed and names["spec/name"].required
    assert names["spec/reconcile"] == Entry(types=("boolean", "string"), values=('"head"',))
    assert names["spec/free"] == Entry(types=("array", "string"))
    assert names["spec/slack/url"].required
    assert "spec/^x-%2F" in names  # a "/" in a name must not look like nesting
    assert names["spec/step-type/shell/cmd"] == Entry(required=True, constraint=True)


def test_schema_nested_conditional_requirements():
    schema = {
        "$defs": {
            "trigger": {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "enum": ["on_alert"]},
                    "source": {"enum": ["sentry", "datadog"]},
                },
                "allOf": [
                    {
                        "if": {"properties": {"type": {"const": "on_alert"}}},
                        "then": {
                            "required": ["source"],
                            "if": {"required": ["source"], "properties": {"source": {"const": "datadog"}}},
                            "then": {"required": ["token_env"]},
                            "else": {"required": ["secret_env"]},
                        },
                    }
                ],
            }
        }
    }

    names = contract.schema_entries(schema)

    assert names["spec/trigger-type/on_alert/source"] == Entry(required=True, constraint=True)
    assert names["spec/trigger-type/on_alert/token_env"] == Entry(
        constraint=True, required_when={"source": ('"datadog"',)}
    )
    assert names["spec/trigger-type/on_alert/secret_env"] == Entry(
        constraint=True, required_when={"source": ('"sentry"',)}
    )


def test_unknown_form_of_schema_rule_is_not_skipped():
    schema = {"$defs": {"step": {"allOf": [{"if": {"required": ["x"]}, "then": {"required": ["y"]}}]}}}

    with pytest.raises(ValueError, match="unknown form"):
        contract.schema_entries(schema)


@pytest.mark.parametrize(
    ("title", "code"),
    [("feat: drop it", 1), ("feat!: drop it", 0), ("feat(cli)!: drop it", 0), ("drop it!", 1), ("", 1)],
)
def test_breaking_change_needs_the_mark_in_the_title(tmp_path, monkeypatch, capsys, title, code):
    current = contract.load(contract.CONTRACT)
    old = tmp_path / "old.json"
    old.write_text(contract.render({**current, "env/FABRIKANT_GONE": Entry()}))
    monkeypatch.setenv("PR_TITLE", title)

    assert contract.main(["--breaking", str(old)]) == code
    assert "env/FABRIKANT_GONE: removed" in capsys.readouterr().out


@pytest.mark.parametrize(("title", "code"), [("fix: drop a chart value", 1), ("fix!: drop a chart value", 0)])
def test_removed_helm_value_needs_the_mark(tmp_path, monkeypatch, capsys, title, code):
    current = contract.load(contract.CONTRACT)
    old = tmp_path / "old.json"
    old.write_text(contract.render({**current, "helm/fabrikant/gone": Entry(types=("string",))}))
    monkeypatch.setenv("PR_TITLE", title)

    assert contract.main(["--breaking", str(old)]) == code
    assert "helm/fabrikant/gone: removed" in capsys.readouterr().out


def test_new_optional_helm_value_passes(tmp_path, monkeypatch, capsys):
    names = contract.load(contract.CONTRACT)
    old = tmp_path / "old.json"
    old.write_text(contract.render(names))
    committed = tmp_path / "new.json"
    committed.write_text(contract.render({**names, "helm/fabrikant/newValue": Entry(types=("string",))}))
    monkeypatch.setattr(contract, "CONTRACT", committed)

    assert contract.main(["--breaking", str(old)]) == 0
    assert "No breaking changes" in capsys.readouterr().out


def test_no_change_passes_whatever_the_title(capsys):
    assert contract.main(["--breaking", str(contract.CONTRACT), "--title", "x"]) == 0
    assert "No breaking changes" in capsys.readouterr().out


def test_stale_list_fails_the_check(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(contract, "CONTRACT", contract.REPO_ROOT / "docs" / "no-such-list.json")

    assert contract.main(["--check"]) == 1
    assert "stale" in capsys.readouterr().err


def _griffe(monkeypatch, returncode: int, stderr: str) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(command, **_):
        calls.append(command)
        return subprocess.CompletedProcess(command, returncode, "", stderr)

    monkeypatch.setattr(contract.subprocess, "run", run)
    return calls


def test_plugin_api_breaks_are_read_from_griffe(monkeypatch):
    line = "src/fabrikant/sdk.py:40: ok(code): Parameter was added as required"
    calls = _griffe(monkeypatch, 1, f"Installed 4 packages\n{line}\n")

    assert contract.api_changes("abc") == [line]
    assert calls[0][-3:] == ["--against", "abc", "fabrikant.sdk"]


def test_a_failing_griffe_is_an_error_even_with_the_mark(monkeypatch):
    _griffe(monkeypatch, 1, "fatal: invalid reference: nope\n")

    with pytest.raises(RuntimeError, match="invalid reference"):
        contract.main(["--breaking", str(contract.CONTRACT), "--api-against", "nope", "--title", "feat!: x"])


@pytest.mark.parametrize(("title", "code"), [("fix: x", 1), ("fix!: x", 0)])
def test_missing_earlier_list_still_checks_the_plugin_api(monkeypatch, tmp_path, capsys, title, code):
    _griffe(monkeypatch, 1, "src/fabrikant/sdk.py:0: substitute: Public object was removed\n")

    assert contract.main(["--breaking", str(tmp_path / "none.json"), "--api-against", "x", "--title", title]) == code
    assert "no earlier list" in capsys.readouterr().out


def test_helm_schema_is_the_whole_contract_of_a_chart():
    schema = {
        "type": "object",
        "required": ["image"],
        "properties": {
            "image": {"type": "object", "required": ["tag"], "properties": {"tag": {"type": "string"}}},
            "mode": {"enum": ["local", "oidc"]},
            "a/b": {"type": ["string", "null"]},
        },
    }

    names = contract.helm_chart_entries("chart", {"unlisted": 1, "mode": "local"}, schema)

    assert names == {
        "helm/chart": Entry(types=("object",)),
        "helm/chart/image": Entry(required=True, types=("object",)),
        "helm/chart/image/tag": Entry(required=True, types=("string",)),
        "helm/chart/mode": Entry(values=('"local"', '"oidc"')),
        "helm/chart/a%2Fb": Entry(types=("null", "string")),
    }  # a property the schema does not list (even if values.yaml has it) is not part of the contract


def test_helm_chart_without_schema_lists_the_keys_of_values_yaml():
    names = contract.helm_chart_entries("chart", {"a": {"b": 1, "c/d": [1]}, "e": "x"}, None)

    assert names == {
        "helm/chart": Entry(),
        "helm/chart/a": Entry(),
        "helm/chart/a/b": Entry(),
        "helm/chart/a/c%2Fd": Entry(),
        "helm/chart/e": Entry(),
    }


def test_helm_schema_changes_are_breaking():
    def chart(**props):
        return contract.helm_chart_entries("chart", {}, {"properties": props})

    old = chart(a={"type": "string"}, b={"type": "number"}, c={})
    new = contract.helm_chart_entries(
        "chart", {}, {"required": ["c"], "properties": {"b": {"type": "string"}, "c": {}, "d": {}}}
    )

    assert contract.breaking_changes(old, new) == [
        "helm/chart/a: removed",
        "helm/chart/b: no longer accepts type: number",
        "helm/chart/c: is now required",
    ]  # the new optional "d" is not breaking


def test_helm_entries_cover_the_shipped_charts():
    names = contract._helm_entries()

    assert names["helm/fabrikant/auth/mode"].values == ('"local"', '"oidc"')
    assert "helm/fabrikant-steps/egressProxy/resources/requests/cpu" in names


def test_a_renamed_helm_value_is_a_removal():
    old = contract.helm_chart_entries("chart", {}, {"properties": {"mode": {"type": "string"}}})
    new = contract.helm_chart_entries("chart", {}, {"properties": {"kind": {"type": "string"}}})

    assert contract.breaking_changes(old, new) == ["helm/chart/mode: removed"]


def test_helm_schema_reads_the_direct_type_boolean_properties_and_sorts_enum_keys():
    schema = {
        "properties": {"n": {"type": "number", "oneOf": [{"minimum": 0}]}, "t": True, "e": {"enum": [{"b": 1, "a": 2}]}}
    }

    names = contract.helm_chart_entries("chart", {}, schema)

    assert names["helm/chart/n"].types == ("number",)
    assert names["helm/chart/t"] == Entry()
    assert names["helm/chart/e"].values == ('{"a": 2, "b": 1}',)
    new = contract.helm_chart_entries("chart", {}, {"required": ["t"], "properties": {"t": True}})
    assert contract.breaking_changes(names, {**names, **new}) == ["helm/chart/t: is now required"]
