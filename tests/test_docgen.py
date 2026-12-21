"""Generated reference tables (``scripts/docgen.py``, issue #105): up to date, complete and safe to run."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import pytest

from fabrikant import cli, mcp_server

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import docgen  # noqa: E402  # pyright: ignore[reportMissingImports]  # a script, not part of the package

CLI_PAGE = REPO / "docs" / "cli.md"
TEMPLATES = sorted(docgen.TEMPLATES_DIR.glob(f"*{docgen.TEMPLATE_SUFFIX}"))


def test_pages_are_up_to_date():
    assert docgen.main(["--check"]) == 0


def test_check_does_not_depend_on_the_machine_settings(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "de")
    monkeypatch.setenv("FABRIKANT_PROFILE", "cloud")
    monkeypatch.setenv("FABRIKANT_PORT", "9999")

    assert docgen.main(["--check"]) == 0


def test_a_code_change_without_the_docs_fails_the_check(monkeypatch, capsys):
    original = cli.build_parser

    def with_new_command() -> argparse.ArgumentParser:
        parser = original()
        subcommands = docgen._subcommands(parser)
        assert subcommands is not None
        subcommands.add_parser("brand-new", help="Not documented yet")
        return parser

    monkeypatch.setattr(cli, "build_parser", with_new_command)

    assert docgen.main(["--check"]) != 0
    assert "brand-new" in capsys.readouterr().out


def test_rewriting_restores_a_hand_edited_block(tmp_path):
    page = tmp_path / "cli.md"
    shutil.copy(CLI_PAGE, page)
    generated = page.read_text(encoding="utf-8")
    page.write_text(
        generated.replace("| `list [--json]` | Show projects + loops |", "| `list [--json]` | edited by hand |"),
        "utf-8",
    )
    assert docgen.main(["--check"], pages=[page]) != 0

    assert docgen.main([], pages=[page]) == 0

    assert page.read_text(encoding="utf-8") == generated


@pytest.mark.parametrize(
    "block",
    [
        "<!-- [[[cog import pathlib ]]] -->",
        "<!-- [[[cog gen.cli_commands(); open('pwned', 'w') ]]] -->",
        "<!-- [[[cog gen.unknown_block() ]]] -->",
        "<!-- [[[cog\nopen('pwned', 'w')\n]]] -->",
        "text <!-- [[[cog gen.cli_commands() ]]] -->",
    ],
)
def test_other_code_between_markers_is_refused_and_not_run(tmp_path, monkeypatch, capsys, block):
    monkeypatch.chdir(tmp_path)
    page = tmp_path / "page.md"
    page.write_text(f"{block}\n<!-- [[[end]]] -->\n", encoding="utf-8")

    assert docgen.main(["--check"], pages=[page]) == 1

    assert "page.md" in capsys.readouterr().err
    assert not (tmp_path / "pwned").exists()


def test_every_page_with_a_block_is_checked():
    pages = [*REPO.glob("*.md"), *REPO.glob("docs/**/*.md")]
    # Marker lines only: prose may quote a marker.
    with_blocks = {p.relative_to(REPO).as_posix() for p in pages if docgen._VALID_BLOCK.search(p.read_text("utf-8"))}

    assert with_blocks == set(docgen.PAGES)
    assert sorted(name for page in docgen.PAGES for name in docgen.verify_blocks(REPO / page)) == sorted(docgen.BLOCKS)


def test_every_command_has_a_purpose():
    assert [name for name, _, summary in docgen._commands(cli.build_parser()) if not summary] == []


def test_every_mcp_tool_is_listed_with_a_description():
    table = docgen.render_mcp()

    assert all(f"| `{tool.name}` |" in table for tool in mcp_server.TOOLS)
    assert f"| {docgen.EMPTY} |" not in table


@pytest.mark.parametrize("path", TEMPLATES, ids=[p.name for p in TEMPLATES])
def test_every_template_parameter_is_described(path):
    assert [name for name, _, comment in docgen.template_params(path) if not comment] == []


def test_argument_notation():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("start", "stop"))
    parser.add_argument("name")
    parser.add_argument("loop", nargs="?")
    parser.add_argument("files", nargs="*")
    parser.add_argument("words", nargs="+")
    parser.add_argument("--flag", action="store_true")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--need", required=True, metavar="ID")

    assert [docgen._usage(a) for a in docgen._arguments(parser)] == [
        "start|stop",
        "<name>",
        "[<loop>]",
        "[<files>...]",
        "<words>...",
        "[--flag]",
        "[--limit <LIMIT>]",
        "--need <ID>",
    ]


VALUES = """\
# header

top: 1  # inline note
# Block
# note
nested:
  leaf: ""
  other: [a]
  empty: {}
"""


def test_values_comments_take_block_and_inline_notes():
    assert docgen.values_comments(VALUES) == {("top",): "inline note", ("nested",): "Block note"}


def test_values_tree_helpers_handle_nesting_and_empty_containers():
    tree = {"a": 1, "nested": {"b": {"c": 2}, "empty": {}}}
    assert docgen._flatten(tree) == [
        (("a",), 1),
        (("nested", "b", "c"), 2),
        (("nested", "empty"), {}),
    ]
    assert docgen._parents(tree) == [(), ("nested",), ("nested", "b")]
    assert docgen._schema_paths({"properties": {"a": {"properties": {"b": {}}}}}) == [("a",), ("a", "b")]


def test_helm_values_table_inherits_parent_notes_and_types(tmp_path, monkeypatch):
    chart = tmp_path / "c"
    chart.mkdir()
    (chart / "values.yaml").write_text(VALUES, encoding="utf-8")
    monkeypatch.setattr(docgen, "HELM_DIR", tmp_path)

    table = docgen.render_helm_values("c")

    assert "| `top` | integer | `1` | — | inline note |" in table
    assert '| `nested.leaf` | string | `""` | — | Block note |' in table
    assert '| `nested.other` | list | `["a"]` | — | Block note |' in table
    assert "| `nested.empty` | object | `{}` | — | Block note |" in table


def test_a_changed_chart_value_fails_the_check(tmp_path, monkeypatch):
    chart = tmp_path / "fabrikant"
    chart.mkdir()
    values = chart / "values.yaml"
    values.write_text("a: 1\n", encoding="utf-8")
    monkeypatch.setattr(docgen, "HELM_DIR", tmp_path)
    page = tmp_path / "p.md"
    page.write_text("<!-- [[[cog gen.helm_values_server() ]]] -->\n<!-- [[[end]]] -->\n", encoding="utf-8")
    assert docgen.main([], pages=[page]) == 0
    assert docgen.main(["--check"], pages=[page]) == 0

    values.write_text("a: 2\n", encoding="utf-8")

    assert docgen.main(["--check"], pages=[page]) != 0


def test_helm_path_escapes_dots_in_keys():
    assert docgen.helm_path(("a", "kubernetes.io/metadata.name")) == "a.kubernetes\\.io/metadata\\.name"


def test_a_schema_only_change_fails_the_check(tmp_path, monkeypatch):
    chart = tmp_path / "fabrikant"
    chart.mkdir()
    (chart / "values.yaml").write_text("mode: local\n", encoding="utf-8")
    schema = chart / "values.schema.json"
    schema.write_text('{"properties": {"mode": {"enum": ["local", "oidc"]}}}', encoding="utf-8")
    monkeypatch.setattr(docgen, "HELM_DIR", tmp_path)
    page = tmp_path / "p.md"
    page.write_text("<!-- [[[cog gen.helm_values_server() ]]] -->\n<!-- [[[end]]] -->\n", encoding="utf-8")
    assert docgen.main([], pages=[page]) == 0
    assert 'one of `"local"`, `"oidc"`' in page.read_text(encoding="utf-8")

    schema.write_text('{"properties": {"mode": {"enum": ["local"]}}}', encoding="utf-8")

    assert docgen.main(["--check"], pages=[page]) != 0


def test_schema_constraints_cover_nested_keywords_and_type_mismatch():
    schema = {
        "properties": {"env": {"type": "object", "additionalProperties": {"type": "string"}}, "n": {"type": "string"}}
    }

    assert docgen.schema_constraints(schema, ("env",)) == 'type `"object"`; additionalProperties `{"type": "string"}`'
    assert docgen.schema_constraints(schema, ("n",)) == 'type `"string"`'
    schema["properties"]["env"]["additionalProperties"]["type"] = "integer"
    assert docgen.schema_constraints(schema, ("env",)) == 'type `"object"`; additionalProperties `{"type": "integer"}`'


def test_schema_constraints_accept_union_types():
    schema = {"properties": {"s": {"type": ["string", "null"]}}}

    assert docgen.schema_constraints(schema, ("s",)) == 'type `["string", "null"]`'


def test_helm_values_table_shows_constraints_of_parent_objects_and_root(tmp_path, monkeypatch):
    chart = tmp_path / "c"
    chart.mkdir()
    (chart / "values.yaml").write_text("# Auth\nauth:\n  user: x\n", encoding="utf-8")
    schema = {"required": ["auth"], "properties": {"auth": {"type": "object", "required": ["user"]}}}
    (chart / "values.schema.json").write_text(json.dumps(schema), encoding="utf-8")
    monkeypatch.setattr(docgen, "HELM_DIR", tmp_path)

    table = docgen.render_helm_values("c")
    assert '| *(root)* | object |  | required `["auth"]` |' in table
    assert '| `auth` | object |  | type `"object"`; required `["user"]` | Auth |' in table

    schema["properties"]["auth"]["required"] = ["user", "pw"]
    (chart / "values.schema.json").write_text(json.dumps(schema), encoding="utf-8")
    assert docgen.render_helm_values("c") != table


def test_schema_type_removal_and_schema_only_properties_change_output(tmp_path, monkeypatch):
    chart = tmp_path / "c"
    chart.mkdir()
    (chart / "values.yaml").write_text("s: x\n", encoding="utf-8")
    schema = {"properties": {"s": {"type": "string"}}}
    (chart / "values.schema.json").write_text(json.dumps(schema), encoding="utf-8")
    monkeypatch.setattr(docgen, "HELM_DIR", tmp_path)
    table = docgen.render_helm_values("c")

    schema["properties"]["s"] = {}
    (chart / "values.schema.json").write_text(json.dumps(schema), encoding="utf-8")
    assert docgen.render_helm_values("c") != table

    schema["properties"]["extra"] = {"type": "integer"}
    (chart / "values.schema.json").write_text(json.dumps(schema), encoding="utf-8")
    assert "`extra`" in docgen.render_helm_values("c")


def test_schema_dialect_change_is_rendered():
    old = {"$schema": "http://json-schema.org/draft-07/schema#"}
    new = {"$schema": "https://json-schema.org/draft/2020-12/schema"}

    assert docgen.schema_constraints(old, ()) != docgen.schema_constraints(new, ())


def test_whitespace_in_a_default_is_kept_and_objects_without_constraints_get_rows(tmp_path, monkeypatch):
    chart = tmp_path / "c"
    chart.mkdir()
    values = chart / "values.yaml"
    values.write_text('obj:\n  s: "a  b"\n', encoding="utf-8")
    monkeypatch.setattr(docgen, "HELM_DIR", tmp_path)

    table = docgen.render_helm_values("c")
    assert "| `obj` | object |" in table
    assert '`"a  b"`' in table

    values.write_text('obj:\n  s: "a b"\n', encoding="utf-8")
    assert docgen.render_helm_values("c") != table
