#!/usr/bin/env python3
"""Generate the reference tables inside the Markdown pages from the source code (issue #105).

    uv run python scripts/docgen.py          # rewrite the generated blocks
    uv run python scripts/docgen.py --check  # exit 1 (with a diff) if a page is stale

A generated block in a page is a cog marker holding exactly one call, ``gen.<name>()``, of a function
listed in ``BLOCKS``. Cog executes the code between its markers, so anything else is refused before it
runs. Only the block is generated; the text around it is written by hand.

The spec reference (``docs/spec-reference.md``) is a fully generated page of its own:
``scripts/generate-spec-reference.py``.
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
PAGES = (
    "docs/api.md",
    "docs/cli.md",
    "docs/configuration.md",
    "docs/helm-values.md",
    "docs/mcp.md",
    "docs/steps.md",
    "docs/templates.md",
    "docs/triggers.md",
)
TEMPLATES_DIR = REPO_ROOT / "src" / "fabrikant" / "templates"
TEMPLATE_SUFFIX = ".loop.yaml"
EMPTY = "—"

_BLOCK_START = re.compile(r"\[\[\[cog")
_VALID_BLOCK = re.compile(r"^<!-- \[\[\[cog gen\.([a-z_]+)\(\) \]\]\] -->$", re.MULTILINE)


class UnsafeBlockError(Exception):
    """A page holds cog code other than a single known generator call."""


@contextlib.contextmanager
def _environment(**values: str) -> Iterator[None]:
    """Set environment variables for the duration of the block, then restore the previous state."""
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _cell(text: str) -> str:
    """Text as the content of a Markdown table cell."""
    return " ".join(text.split()).replace("|", "\\|") or EMPTY


def _table(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


# --- CLI -------------------------------------------------------------------------------------------


def _subcommands(parser: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    return next((a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None)


def _arguments(parser: argparse.ArgumentParser) -> list[argparse.Action]:
    """Positionals and options of one command (without ``--help`` and the subcommand slot)."""
    skipped = (argparse._HelpAction, argparse._SubParsersAction)
    return [a for a in parser._actions if not isinstance(a, skipped)]


def _value_name(action: argparse.Action) -> str:
    if action.choices is not None:
        return "|".join(str(c) for c in action.choices)
    if isinstance(action.metavar, str):
        return action.metavar
    return action.dest if not action.option_strings else action.dest.upper()


def _notation(action: argparse.Action) -> str:
    """One argument as written on the command line, without the brackets that mark it optional."""
    name = _value_name(action)
    if not action.option_strings:
        # A fixed set of words is written as the words themselves, a value as <name>.
        word = name if action.choices is not None else f"<{name}>"
        return f"{word}..." if action.nargs in ("*", "+") else word
    flag = action.option_strings[0]
    return flag if action.nargs == 0 else f"{flag} <{name}>"


def _usage(action: argparse.Action) -> str:
    """:func:`_notation` in the usage line: optional arguments in brackets."""
    optional = not action.required if action.option_strings else action.nargs in ("?", "*")
    return f"[{_notation(action)}]" if optional else _notation(action)


def _commands(
    parser: argparse.ArgumentParser, prefix: tuple[str, ...] = (), summary: str = ""
) -> Iterator[tuple[str, argparse.ArgumentParser, str]]:
    """``(command, parser, help)`` for every command that can be run."""
    stack = [(parser, prefix, summary)]
    while stack:
        node, node_prefix, node_summary = stack.pop()
        subcommands = _subcommands(node)
        if node_prefix and (subcommands is None or not subcommands.required):
            yield " ".join(node_prefix), node, node_summary
        if subcommands is None:
            continue
        helps = {a.dest: a.help or "" for a in subcommands._choices_actions}
        for name, child in reversed(list(subcommands.choices.items())):
            stack.append((child, (*node_prefix, name), helps.get(name, "")))


def cli_parser() -> argparse.ArgumentParser:
    from fabrikant import cli

    return cli.build_parser()


def render_cli(parser: argparse.ArgumentParser | None = None) -> str:
    with _environment(FABRIKANT_LANG="en"):  # help texts in English, whatever the machine's language
        parser = parser or cli_parser()
        commands = list(_commands(parser))
    rows, details = [], []
    for command, child, summary in commands:
        usage = " ".join([command, *(_usage(a) for a in _arguments(child))])
        rows.append((f"`{_cell(usage)}`", _cell(summary)))
        details += [
            (f"`{command}`", f"`{_cell(_notation(a))}`", _cell(a.help or "")) for a in _arguments(child) if a.help
        ]
    parts = [
        "Global options, written before the command: "
        + ", ".join(f"`{_notation(a)}` ({_cell(a.help or '')})" for a in _arguments(parser))
        + ".",
        _table(("Command", "Purpose"), rows),
        "### Arguments and options",
        _table(("Command", "Argument", "Meaning"), details),
    ]
    return "\n\n".join(parts)


# --- HTTP API --------------------------------------------------------------------------------------


def render_api() -> str:
    """The route table of the server; the role column is what ``auth.required_role`` enforces."""
    from fabrikant import auth, server

    rows = []
    for route in server.ROUTES:
        if route.signed:
            role = "signature"
        elif route.docs_auth:
            role = route.docs_auth
        elif route.bearer:
            role = "API token (role per tool)"
        else:
            role = auth.required_role(route.method, route.path) or "public"
        path = f"{route.path}?{route.query}" if route.query else route.path
        body = f"`{_cell(route.body)}`" if route.body else EMPTY
        rows.append((f"`{_cell(path)}`", route.method, body, role, _cell(route.summary)))
    return _table(("Route", "Method", "JSON body", "Role", "Description"), rows)


# --- MCP -------------------------------------------------------------------------------------------


def render_mcp() -> str:
    from fabrikant import mcp_server

    offered = {
        mcp_server.Gate.READ: "always",
        mcp_server.Gate.MUTATING: "unless `--read-only`",
        mcp_server.Gate.SPEC_WRITE: "with `--allow-spec-write`",
    }
    rows = []
    for tool in mcp_server.TOOLS:
        description = tool.description or inspect.getdoc(tool.fn) or ""
        first_paragraph = description.strip().split("\n\n")[0].replace("``", "`")
        rows.append((f"`{tool.name}`", offered[tool.gate], f"`{tool.min_role}`", _cell(first_paragraph)))
    return _table(("Tool", "Offered (local)", "Role (hosted)", "What it does"), rows)


# --- Templates -------------------------------------------------------------------------------------


def template_params(path: Path) -> list[tuple[str, object, str]]:
    """``(name, default, comment)`` of the ``params:`` block of a template; a ``None`` default = required."""
    from ruamel.yaml import YAML

    params = YAML(typ="rt").load(path.read_text(encoding="utf-8"))["params"]
    result = []
    for name, default in params.items():
        tokens = params.ca.items.get(name)
        comment = tokens[2].value if tokens and tokens[2] else ""
        result.append((name, default, comment.split("\n")[0].lstrip("# ").strip()))
    return result


def _default(value: object) -> str:
    import json

    if value is None:
        return "**required**"
    plain = list(value) if isinstance(value, list) else value
    return f"`{_cell(json.dumps(plain, ensure_ascii=False))}`"


def render_templates() -> str:
    parts = []
    for path in sorted(TEMPLATES_DIR.glob(f"*{TEMPLATE_SUFFIX}")):
        rows = [(f"`{n}`", _default(d), _cell(c)) for n, d, c in template_params(path)]
        parts.append(
            f"### `{path.name.removesuffix(TEMPLATE_SUFFIX)}`\n\n{_table(('Parameter', 'Default', 'Meaning'), rows)}"
        )
    return "\n\n".join(parts)


# --- Step and trigger keys --------------------------------------------------------------------------

SCHEMA = REPO_ROOT / "src" / "fabrikant" / "fabrikant-spec.schema.json"
#: Schema annotation: the step or trigger types that read a property, or ``ALL_TYPES``.
TYPES_KEY = "x-types"
ALL_TYPES = "all"


@dataclass(frozen=True)
class TypeKeys:
    """The keys one step or trigger type reads, besides the common ones."""

    required: tuple[str, ...]
    optional: tuple[str, ...]


def common_keys(definition: dict) -> tuple[str, ...]:
    """Keys every step or trigger type takes."""
    return tuple(name for name, prop in definition["properties"].items() if prop[TYPES_KEY] == ALL_TYPES)


def type_keys(definition: dict, types: tuple[str, ...]) -> dict[str, TypeKeys]:
    """Keys per type of the schema definition ``step`` or ``trigger``, from the ``x-types`` annotations.

    Required means required by the schema's ``allOf`` rule for the type."""
    required = {
        rule["if"]["properties"]["type"]["const"]: tuple(rule["then"].get("required", ()))
        for rule in definition.get("allOf", [])
    }
    result = {}
    for type_name in types:
        keys = [
            n for n, p in definition["properties"].items() if p[TYPES_KEY] != ALL_TYPES and type_name in p[TYPES_KEY]
        ]
        needed = required.get(type_name, ())
        result[type_name] = TypeKeys(needed, tuple(k for k in keys if k not in needed))
    return result


def schema_definition(name: str) -> dict:
    """The ``$defs`` entry ``name`` of the spec schema."""
    return json.loads(SCHEMA.read_text(encoding="utf-8"))["$defs"][name]


def _keys_cell(keys: tuple[str, ...]) -> str:
    return ", ".join(f"`{k}`" for k in keys) or EMPTY


def _render_type_keys(name: str, types: tuple[str, ...], lead: str) -> str:
    definition = schema_definition(name)
    rows = [
        (f"`{type_name}`", _keys_cell(keys.required), _keys_cell(keys.optional))
        for type_name, keys in type_keys(definition, types).items()
    ]
    return f"{lead} {_keys_cell(common_keys(definition))}.\n\n{_table(('Type', 'Required', 'Optional'), rows)}"


def render_step_keys() -> str:
    from fabrikant import config

    return _render_type_keys("step", config.STEP_TYPES, "Every step type takes")


def render_trigger_keys() -> str:
    from fabrikant import config

    return _render_type_keys("trigger", config.TRIGGER_TYPES, "Every trigger type takes")


# --- Environment variables -------------------------------------------------------------------------


def render_env_vars() -> str:
    """One table per area; variables an operator doesn't set come last."""
    from fabrikant import config

    def name(var: config.EnvVar) -> str:
        return f"`{var.name}`" + (" (secret)" if var.secret else "")

    parts = []
    for area in config.EnvArea:
        rows = [
            (name(v), _cell(v.default), _cell(v.description))
            for v in config.ENV_VARS
            if v.area is area and not v.internal
        ]
        parts.append(f"### {area.value}\n\n{_table(('Variable', 'Default', 'Meaning'), rows)}")
    internal = [(name(v), _cell(v.description)) for v in config.ENV_VARS if v.internal]
    parts.append(f"### Set by fabrikant or its tests\n\n{_table(('Variable', 'Meaning'), internal)}")
    return "\n\n".join(parts)


# --- Helm chart values -----------------------------------------------------------------------------

HELM_DIR = REPO_ROOT / "deploy" / "helm"
_VALUES_KEY = re.compile(r"^(?P<indent> *)(?P<key>[A-Za-z0-9_.\-]+):(?P<rest>.*)$")
_INLINE_COMMENT = re.compile(r"\s#\s?(?P<text>.*)$")


def _comment_text(line: str) -> str:
    return line.strip().removeprefix("#").strip()


def values_comments(text: str) -> dict[tuple[str, ...], str]:
    """Description per key path (tuple of keys) of a commented ``values.yaml``.

    A description is the comment block directly above a key (a blank line ends it) or the key's inline comment.
    """
    comments: dict[tuple[str, ...], str] = {}
    stack: list[tuple[int, str]] = []
    pending: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            pending.append(_comment_text(line))
            continue
        match = _VALUES_KEY.match(line)
        if not match:
            pending = []
            continue
        indent = len(match["indent"])
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, match["key"]))
        path = tuple(key for _, key in stack)
        inline = _INLINE_COMMENT.search(match["rest"])
        note = " ".join(pending + ([inline["text"]] if inline else []))
        if note:
            comments.setdefault(path, note)
        pending = []
    return comments


KeyPath = tuple[str, ...]


def _flatten(values: object, prefix: KeyPath = ()) -> list[tuple[KeyPath, object]]:
    """Leaves of a values tree as ``(key path, default)``; empty mappings and lists are leaves."""
    leaves: list[tuple[KeyPath, object]] = []
    stack: list[tuple[KeyPath, object]] = [(prefix, values)]
    while stack:
        path, node = stack.pop()
        if isinstance(node, dict) and node:
            stack.extend(((*path, str(key)), value) for key, value in reversed(list(node.items())))
        else:
            leaves.append((path, node))
    return leaves


def _parents(values: object, prefix: KeyPath = ()) -> list[KeyPath]:
    """Key paths of the non-empty mappings of a values tree, the root (``()``) first."""
    if not (isinstance(values, dict) and values):
        return []
    parents: list[KeyPath] = []
    stack: list[tuple[KeyPath, dict]] = [(prefix, values)]
    while stack:
        path, node = stack.pop()
        parents.append(path)
        stack.extend(
            ((*path, str(key)), value)
            for key, value in reversed(list(node.items()))
            if isinstance(value, dict) and value
        )
    return parents


def helm_path(path: KeyPath) -> str:
    """The path as Helm ``--set`` takes it: dots inside a key are escaped (``a\\.b``)."""
    return ".".join(key.replace(".", "\\.") for key in path)


def _value_type(value: object) -> str:
    if value is None:
        return "null"
    return {bool: "boolean", int: "integer", float: "number", str: "string", list: "list", dict: "object"}.get(
        type(value), type(value).__name__
    )


def _shown(value: object) -> str:
    if isinstance(value, str):
        return f"`{json.dumps(value, ensure_ascii=False)}`"
    return f"`{json.dumps(value)}`"


_SCHEMA_LIMITS = (("minimum", "min"), ("maximum", "max"), ("minLength", "min length"), ("pattern", "pattern"))


_SCHEMA_SKIPPED = {"properties", "description", "title", "default", "enum", "type", *dict(_SCHEMA_LIMITS)}


def schema_constraints(schema: dict, path: KeyPath) -> str:
    """Constraints of ``values.schema.json`` for a key path: declared type, allowed values, bounds, pattern and any
    other keyword (e.g. ``additionalProperties``, ``items``), so no schema change goes unnoticed."""
    node = schema
    for key in path:
        node = node.get("properties", {}).get(key)
        if node is None:
            return ""
    parts = []
    if "type" in node:
        parts.append(f"type `{json.dumps(node['type'])}`")
    if "enum" in node:
        parts.append("one of " + ", ".join(f"`{json.dumps(v)}`" for v in node["enum"]))
    parts += [f"{label} `{node[key]}`" for key, label in _SCHEMA_LIMITS if key in node]
    parts += [f"{key} `{json.dumps(node[key], sort_keys=True)}`" for key in sorted(node) if key not in _SCHEMA_SKIPPED]
    return "; ".join(parts)


def _schema_paths(schema: dict, prefix: KeyPath = ()) -> list[KeyPath]:
    """Key paths of all schema properties, parents first."""
    paths: list[KeyPath] = []
    stack: list[tuple[KeyPath, dict, bool]] = [(prefix, schema, False)]
    while stack:
        path, node, emit = stack.pop()
        if emit:
            paths.append(path)
            continue
        for key, child in reversed(list(node.get("properties", {}).items())):
            child_path = (*path, key)
            stack.append((child_path, child, False))
            stack.append((child_path, child, True))
    return paths


def render_helm_values(chart: str) -> str:
    """A table (path, type, default, constraints, description) of ``deploy/helm/<chart>/values.yaml``.

    Constraints come from the chart's ``values.schema.json``, if it has one.
    """
    import yaml

    chart_dir = HELM_DIR / chart
    text = (chart_dir / "values.yaml").read_text(encoding="utf-8")
    schema_file = chart_dir / "values.schema.json"
    schema = json.loads(schema_file.read_text(encoding="utf-8")) if schema_file.exists() else {}
    comments = values_comments(text)
    data = yaml.safe_load(text)
    rows = []
    # Every object gets a row too: its own schema constraints (``required``, ``additionalProperties``) must show.
    for path in _parents(data):
        label = f"`{helm_path(path)}`" if path else "*(root)*"
        rows.append((label, "object", "", _cell(schema_constraints(schema, path)), _cell(comments.get(path, ""))))
    for path, value in _flatten(data):
        # A key without a comment of its own takes the nearest commented parent's.
        note = next((comments[path[:n]] for n in range(len(path), 0, -1) if path[:n] in comments), "")
        rows.append(
            (
                f"`{helm_path(path)}`",
                _value_type(value),
                _shown(value).replace("|", "\\|"),
                _cell(schema_constraints(schema, path)),
                _cell(note),
            )
        )
    # Schema properties that values.yaml does not set: they would otherwise escape the check.
    known = {path for path, _ in _flatten(data)} | set(_parents(data))
    for path in _schema_paths(schema):
        if path not in known:
            rows.append((f"`{helm_path(path)}`", "", "", _cell(schema_constraints(schema, path)), "(schema only)"))
    return _table(("Value", "Type", "Default", "Constraints", "Description"), rows)


# --- Blocks and pages ------------------------------------------------------------------------------


def _emit(text: str) -> None:
    import cog  # pyright: ignore[reportMissingImports]  # injected by cog while it runs a block

    cog.outl(f"\n{text}\n")


def api_routes() -> None:
    _emit(render_api())


def cli_commands() -> None:
    _emit(render_cli())


def mcp_tools() -> None:
    _emit(render_mcp())


def template_parameters() -> None:
    _emit(render_templates())


def environment_variables() -> None:
    _emit(render_env_vars())


def step_keys() -> None:
    _emit(render_step_keys())


def trigger_keys() -> None:
    _emit(render_trigger_keys())


def helm_values_server() -> None:
    _emit(render_helm_values("fabrikant"))


def helm_values_steps() -> None:
    _emit(render_helm_values("fabrikant-steps"))


BLOCKS: dict[str, Callable[[], None]] = {
    f.__name__: f
    for f in (
        api_routes,
        cli_commands,
        environment_variables,
        helm_values_server,
        helm_values_steps,
        mcp_tools,
        step_keys,
        template_parameters,
        trigger_keys,
    )
}


def verify_blocks(page: Path) -> list[str]:
    """Names of the generator calls in ``page``; raises if the page holds any other cog code."""
    text = page.read_text(encoding="utf-8")
    names = _VALID_BLOCK.findall(text)
    if len(names) != len(_BLOCK_START.findall(text)) or any(name not in BLOCKS for name in names):
        allowed = ", ".join(f"gen.{name}()" for name in BLOCKS)
        raise UnsafeBlockError(f"{page}: a cog block must be a line `<!-- [[[cog X ]]] -->` with X one of {allowed}")
    return names


def main(argv: list[str] | None = None, pages: list[Path] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate the reference tables of the docs from the code.")
    ap.add_argument("--check", action="store_true", help="do not write; exit 1 with a diff if a page is stale")
    args = ap.parse_args(argv)
    pages = pages if pages is not None else [REPO_ROOT / page for page in PAGES]
    try:
        for page in pages:
            verify_blocks(page)
    except UnsafeBlockError as e:
        print(e, file=sys.stderr)
        return 1

    from cogapp import Cog

    mode = ["--check", "--diff", "--check-fail-msg", "Run: uv run python scripts/docgen.py"] if args.check else ["-r"]
    # The operator's `fabrikant.env` and data directory must not influence the output.
    with (
        tempfile.TemporaryDirectory(prefix="fabrikant-docgen-") as home,
        _environment(FABRIKANT_NO_ENV_FILE="1", FABRIKANT_HOME=home),
    ):
        options = [*mode, "-U", "-I", str(SCRIPTS_DIR), "-p", "import docgen as gen", "--verbosity=1"]
        return Cog().main(["cog", *options, *(str(page) for page in pages)])


if __name__ == "__main__":
    sys.exit(main())
