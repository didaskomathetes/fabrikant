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
    assert names["helm/fabrikant/image/repository"] == Entry(types=("string",))
    assert names["helm/fabrikant/containerPort"] == Entry(types=("integer",))  # the schema is stricter
    assert names["helm/fabrikant/auth/mode"].values == ('"local"', '"oidc"')  # from values.schema.json
    assert names["helm/fabrikant-steps/networkPolicy/blockedCidrs"] == Entry(types=("array",))
    assert names["helm/fabrikant-steps/executor/serviceAccounts/[]/name"] == Entry()  # read in a range
    assert names["helm/fabrikant-steps/executor/serviceAccounts/[]/namespace"] == Entry()
    assert names["helm/fabrikant/env/*"] == Entry(types=("string",), constraint=True)  # the schema's wildcard
    assert "helm/fabrikant-steps/egressProxy/resources/requests/cpu" in names  # every values.yaml key is listed


def test_render_and_load_round_trip(tmp_path):
    names = {"a": Entry(), "a/b": Entry(required=True, types=("string",), values=('"x"',), closed=True)}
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


def test_helm_entries_cover_what_the_templates_read():
    values = {
        "image": {"repository": "ghcr.io/x/y", "tag": ""},
        "mode": "local",
        "resources": {"requests": {"cpu": "100m"}, "limits": {"memory": "1Gi"}},
        "env": {},
        "accounts": [],
    }
    schema = {
        "type": "object",
        "properties": {"mode": {"enum": ["local", "oidc"]}, "image": {"type": "object"}, "other": {"type": "number"}},
    }
    reads = {"image/repository", "mode", "resources", "env", "accounts/[]/name", "accounts/[]/namespace"}

    names = contract.helm_chart_entries("chart", values, schema, reads)

    assert names["helm/chart"] == Entry(types=("object",))
    assert "helm/chart/" not in names  # the schema's root type is not a key
    assert names["helm/chart/image"] == Entry(types=("object",))  # a parent, for the tree
    assert names["helm/chart/image/repository"] == Entry(types=("string",))
    assert names["helm/chart/mode"] == Entry(values=('"local"', '"oidc"'))  # the schema wins, and has no type
    assert names["helm/chart/resources"] == Entry(types=("object",))
    assert names["helm/chart/resources/requests/cpu"] == Entry(types=("string",))  # values.yaml is the source
    assert names["helm/chart/env"] == Entry(types=("object",))
    assert names["helm/chart/accounts"] == Entry(types=("array",))
    assert names["helm/chart/accounts/[]"] == Entry(types=("object",))
    assert names["helm/chart/accounts/[]/name"] == Entry()
    assert names["helm/chart/accounts/[]/namespace"] == Entry()
    assert names["helm/chart/other"] == Entry(types=("number",))  # the schema lists it, though no template reads it


def test_schema_only_keys_are_chart_values():
    names = contract.helm_chart_entries(
        "chart", {}, {"properties": {"limit": {"type": "integer", "minimum": 1}}}, set()
    )

    assert names == {"helm/chart": Entry(types=("object",)), "helm/chart/limit": Entry(types=("integer",))}


def test_a_newly_required_schema_value_is_breaking():
    schema = {"properties": {"mode": {"type": "string"}}}
    old = contract.helm_chart_entries("chart", {"mode": "local"}, schema, {"mode"})
    new = contract.helm_chart_entries("chart", {"mode": "local"}, {**schema, "required": ["mode"]}, {"mode"})

    assert contract.breaking_changes(old, new) == ["helm/chart/mode: is now required"]


def test_a_required_name_without_a_property_schema_is_recorded():
    empty = contract.helm_chart_entries("chart", {}, {"required": ["ingress"], "properties": {"ingress": {}}}, set())
    absent = contract.helm_chart_entries("chart", {}, {"required": ["ingress"]}, set())

    assert empty["helm/chart/ingress"].required
    assert absent["helm/chart/ingress"].required


def test_a_newly_required_name_without_a_property_schema_is_breaking():
    old = contract.helm_chart_entries("chart", {"ingress": {}}, {}, {"ingress"})
    new = contract.helm_chart_entries("chart", {"ingress": {}}, {"required": ["ingress"]}, {"ingress"})

    assert contract.breaking_changes(old, new) == ["helm/chart/ingress: is now required"]


def test_a_typed_wildcard_added_later_is_breaking():
    old = contract.helm_chart_entries("chart", {"env": {}}, {}, {"env"})
    new = contract.helm_chart_entries(
        "chart",
        {"env": {}},
        {"properties": {"env": {"additionalProperties": {"type": "string"}}}},
        {"env"},
    )

    assert contract.breaking_changes(old, new) == ["helm/chart/env/*: new restriction"]


def test_closing_an_object_is_breaking():
    old = contract.helm_chart_entries("chart", {"section": {}}, {}, {"section"})
    new = contract.helm_chart_entries(
        "chart", {"section": {}}, {"properties": {"section": {"additionalProperties": False}}}, {"section"}
    )

    assert contract.breaking_changes(old, new) == ["helm/chart/section: no longer accepts unknown fields"]


def test_a_renamed_value_is_reported_when_the_schema_follows():
    schema = {"properties": {"auth": {"properties": {"mode": {"enum": ["local", "oidc"]}}}}}
    old = contract.helm_chart_entries("chart", {"auth": {"mode": "local"}}, schema, {"auth/mode"})
    new = contract.helm_chart_entries(
        "chart",
        {"auth": {"mechanism": "local"}},
        {"properties": {"auth": {"properties": {"mechanism": {"enum": ["local", "oidc"]}}}}},
        {"auth/mechanism"},
    )

    assert contract.breaking_changes(old, new) == ["helm/chart/auth/mode: removed"]


def test_template_scanner_follows_variables_and_ranges(tmp_path):
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "values.yaml").write_text("accounts: []\nenv: {}\nmode: local\n", encoding="utf-8")
    (chart / "templates" / "main.yaml").write_text(
        "{{- $a := .Values.accounts }}\n"
        '{{- range .Values.accounts }}\n- {name: {{ required "x" .name }}, ns: {{ .namespace }}}\n{{- end }}\n'
        "{{- range $name, $value := .Values.env }}{{ $name }}={{ $value }}\n{{- end }}\n"
        '{{- if eq .Values.mode "local" }}{{- with $a }}{{- end }}{{- end }}\n',
        encoding="utf-8",
    )

    assert contract._template_value_paths(chart) == {
        "accounts",
        "accounts/[]/name",
        "accounts/[]/namespace",
        "env",
        "mode",
    }


def test_scanner_keeps_the_block_dot_after_a_nested_if(tmp_path):
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "values.yaml").write_text("accounts: []\n", encoding="utf-8")
    (chart / "templates" / "main.yaml").write_text(
        "{{- range .Values.accounts }}\n"
        "{{- if .enabled }}\nflag: {{ .flag }}\n{{- end }}\n"
        "name: {{ .name }}\n"
        "{{- end }}\n",
        encoding="utf-8",
    )

    # ``name`` is read after the nested if's ``end``: the range's dot must still be in effect
    assert contract._template_value_paths(chart) == {
        "accounts",
        "accounts/[]/enabled",
        "accounts/[]/flag",
        "accounts/[]/name",
    }


def test_scanner_replaces_the_dot_at_else_with(tmp_path):
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "values.yaml").write_text("section: {}\nother: {}\n", encoding="utf-8")
    (chart / "templates" / "main.yaml").write_text(
        "{{- with .Values.section }}\n"
        "{{- if .flag }}\nx: {{ .x }}\n"
        "{{- else with .Values.other }}\ny: {{ .y }}\n{{- end }}\n"
        "z: {{ .z }}\n"
        "{{- end }}\ntop: {{ .Values.top }}\n",
        encoding="utf-8",
    )

    # ``else with`` replaces the if's dot, so ``z`` stays in ``section`` and ``top`` is top-level again
    assert contract._template_value_paths(chart) == {
        "section",
        "section/flag",
        "section/x",
        "other",
        "other/y",
        "section/z",
        "top",
    }


def test_scanner_else_with_resolves_against_the_ifs_enclosing_dot(tmp_path):
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "values.yaml").write_text("section: {inner: {}}\n", encoding="utf-8")
    (chart / "templates" / "main.yaml").write_text(
        "{{- with .Values.section }}\n"
        "{{- if .flag }}\n"
        "{{- with .inner }}\na: {{ .a }}\n"
        "{{- else with .other }}\nb: {{ .b }}\n{{- end }}\n"
        "z: {{ .z }}\n"
        "{{- end }}\n",
        encoding="utf-8",
    )

    # ``else with`` resolves against the if's enclosing dot (``section``), not the inner with's (``section/inner``)
    assert contract._template_value_paths(chart) == {
        "section",
        "section/flag",
        "section/inner",
        "section/inner/a",
        "section/other",
        "section/other/b",
        "section/z",
    }


def test_scanner_plain_else_keeps_the_ifs_enclosing_dot(tmp_path):
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "values.yaml").write_text("section: {inner: {}}\n", encoding="utf-8")
    (chart / "templates" / "main.yaml").write_text(
        "{{- with .Values.section }}\n"
        "{{- if .flag }}\n"
        "{{- with .inner }}\na: {{ .a }}\n"
        "{{- else }}\nb: {{ .b }}\n{{- end }}\n"
        "z: {{ .z }}\n"
        "{{- end }}\n",
        encoding="utf-8",
    )

    # a plain ``else`` keeps the if's enclosing dot (``section``), not the inner with's (``section/inner``)
    assert contract._template_value_paths(chart) == {
        "section",
        "section/flag",
        "section/inner",
        "section/inner/a",
        "section/b",
        "section/z",
    }


def test_helm_entries_cover_the_shipped_charts():
    names = contract._helm_entries()

    assert any(key.startswith("helm/fabrikant/") for key in names)
    assert any(key.startswith("helm/fabrikant-steps/") for key in names)
    assert names["helm/fabrikant/auth/mode"].values == ('"local"', '"oidc"')
    assert names["helm/fabrikant-steps/executor/serviceAccounts/[]/name"] == Entry()
    assert names["helm/fabrikant/env/*"] == Entry(types=("string",), constraint=True)  # the schema's wildcard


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


def _chart(schema: dict) -> contract.Contract:
    return contract.helm_chart_entries("chart", {}, schema, set())


def test_a_required_child_under_an_unconstrained_parent_is_breaking():
    old = _chart({"properties": {"auth": {"properties": {"mode": {"type": "string"}}}}})
    new = _chart({"properties": {"auth": {"required": ["secret"], "properties": {"mode": {"type": "string"}}}}})

    assert contract.breaking_changes(old, new) == ["helm/chart/auth/secret: new and required"]


def test_a_newly_closed_or_typed_wildcard_object_is_breaking():
    old = _chart({"properties": {"env": {"properties": {"A": {"type": "string"}}}}})
    closed = _chart({"properties": {"env": {"additionalProperties": False, "properties": {"A": {"type": "string"}}}}})
    typed = _chart(
        {"properties": {"env": {"additionalProperties": {"type": "string"}, "properties": {"A": {"type": "string"}}}}}
    )

    assert contract.breaking_changes(old, closed) == ["helm/chart/env: no longer accepts unknown fields"]
    assert contract.breaking_changes(old, typed) == ["helm/chart/env/*: new restriction"]


def test_else_belongs_to_the_innermost_block():
    text = "{{ if .Values.a }}{{ with .Values.b }}{{ .x }}{{ else }}{{ .Values.c }}{{ end }}{{ .Values.d }}{{ end }}"
    paths: set[str] = set()

    contract._scan_template(text, {}, contract.ScanState({}, []), paths)

    assert paths == {"a", "b", "b/x", "c", "d"}


def test_empty_schema_parent_and_one_of_alternatives_are_compared():
    old = _chart({"properties": {"auth": {}}})
    new = _chart({"properties": {"auth": {"required": ["secret"]}}})
    assert contract.breaking_changes(old, new) == ["helm/chart/auth/secret: new and required"]
    mode = {"properties": {"auth": {"properties": {"mode": {"type": "string"}}}}}
    alt = {
        "properties": {
            "auth": {
                "properties": {"mode": {"type": "string"}},
                "oneOf": [{"properties": {"mode": {"enum": ["local", "oidc"]}}}],
            }
        }
    }
    assert contract.breaking_changes(_chart(mode), _chart(alt)) == ["helm/chart/auth/mode: now restricts the value"]


def test_template_read_parent_without_default_or_schema_is_compared():
    old = contract.helm_chart_entries("chart", {}, None, {"auth/mode"})
    new = contract.helm_chart_entries("chart", {}, {"properties": {"auth": {"required": ["secret"]}}}, {"auth/mode"})

    assert contract.breaking_changes(old, new) == ["helm/chart/auth/secret: new and required"]


def test_removing_a_one_of_alternative_is_breaking():
    def schema(*kinds):
        return {"properties": {"auth": {"oneOf": [{"properties": {"n": {"type": k}}} for k in kinds]}}}

    old = contract.helm_chart_entries("chart", {}, schema("number", "string"), set())
    new = contract.helm_chart_entries("chart", {}, schema("string"), set())

    assert contract.breaking_changes(old, new) == ["helm/chart/auth/n: no longer accepts type: number"]


def test_typing_an_unconstrained_value_with_a_default_is_breaking():
    old = contract.helm_chart_entries("chart", {"name": "x"}, {"properties": {"name": {}}}, {"name"})
    new = contract.helm_chart_entries("chart", {"name": "x"}, {"properties": {"name": {"type": "string"}}}, {"name"})

    assert contract.breaking_changes(old, new) == ["helm/chart/name: now restricts the type"]
