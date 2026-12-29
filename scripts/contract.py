#!/usr/bin/env python3
"""The names users depend on, as a committed list, and the check for breaking changes to them (issue #134).

``contract.py`` writes ``docs/public-contract.json``; ``--check`` fails if it is stale. ``--breaking OLD.json``
compares an older list with the committed one and, with ``--api-against REF``, the plugin API ``fabrikant.sdk``
with that git ref (Griffe, run through ``uvx``). It exits 1 if something broke and the PR title (``--title`` or
``PR_TITLE``) has no ``!``. Comparing needs only the standard library; generating needs the package.

Covered: CLI commands and arguments, MCP tools and their arguments, parameters of the bundled templates,
``FABRIKANT_*`` environment variables, runtime variables, step and trigger types, the spec JSON schema, the
signatures of ``fabrikant.sdk`` and the Helm charts' values (``helm/<chart>/<path>``): the properties of a chart's
``values.schema.json`` (path, ``type``, ``enum``, ``required``), or the keys of its ``values.yaml`` (path only) if
it has no schema. Not covered: changes in behaviour behind an unchanged name (including defaults that change and
what the templates do with a value), properties a schema does not list, other schema keywords, and the server's
HTTP API.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTRACT = REPO_ROOT / "docs" / "public-contract.json"
SCHEMA = REPO_ROOT / "src" / "fabrikant" / "fabrikant-spec.schema.json"
HELM_CHARTS = REPO_ROOT / "deploy" / "helm"
GRIFFE = "griffe@2.4.1"
PLUGIN_API = "fabrikant.sdk"  # the only Python module that follows semantic versioning (ADR 0069)
ARRAY = "[]"  # the path segment for items of a ranged list
HELM_PREFIX = "helm/"  # the entries of one chart's values


@dataclass(frozen=True)
class Entry:
    """One public name and what it accepts. Keys are paths: ``cli/run/--loop`` belongs to ``cli/run``."""

    required: bool = False
    #: A rule on a name listed elsewhere (e.g. "a shell step needs cmd"): dropping it breaks nothing.
    constraint: bool = False
    types: tuple[str, ...] | None = None  # accepted JSON types; None = not restricted
    values: tuple[str, ...] | None = None  # accepted values; None = not restricted
    closed: bool = False  # an object that rejects unknown fields
    #: Required only when these fields hold one of the listed JSON values, e.g. ``{"source": ['"sentry"', ...]}``.
    required_when: dict[str, tuple[str, ...]] | None = None

    def to_json(self) -> dict[str, Any]:
        """Only what differs from the default, so the committed file stays readable."""
        defaults = Entry()
        return {k: v for k, v in asdict(self).items() if v != getattr(defaults, k)}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Entry:
        """Inverse of :meth:`to_json`; unknown keys (from a newer format) are ignored."""
        known = {f.name for f in fields(cls)}
        values: dict[str, Any] = {k: v for k, v in data.items() if k in known}
        for name in ("types", "values"):
            if isinstance(values.get(name), list):
                values[name] = tuple(values[name])
        if isinstance(values.get("required_when"), dict):
            values["required_when"] = {
                str(name): tuple(field_values) for name, field_values in values["required_when"].items()
            }
        return cls(**values)


Contract = dict[str, Entry]


# --- Comparison ------------------------------------------------------------------------------------


def _parent(key: str) -> str:
    return key.rsplit("/", 1)[0]


def _narrowed(old: tuple[str, ...] | None, new: tuple[str, ...] | None) -> list[str] | None:
    """What is no longer accepted: ``None`` if nothing, ``[]`` if a restriction appeared where none was."""
    if new is None:
        return None
    if old is None:
        return []
    accepted = set(new) | ({"integer"} if "number" in new else set())
    return sorted(set(old) - accepted) or None


def _changes(old: Entry, new: Entry) -> Iterator[str]:
    if new.required and not old.required:
        yield "is now required"
    for label, before, after in (("type", old.types, new.types), ("value", old.values, new.values)):
        lost = _narrowed(before, after)
        if lost is not None:
            yield f"no longer accepts {label}: {', '.join(lost)}" if lost else f"now restricts the {label}"
    if new.closed and not old.closed:
        yield "no longer accepts unknown fields"


def breaking_changes(old: Contract, new: Contract) -> list[str]:
    """One line per change that can break a user of the old contract."""
    removed = {key for key, entry in old.items() if key not in new and not entry.constraint}
    found = [f"{key}: removed" for key in removed if _parent(key) not in removed]
    for key, entry in new.items():
        if key in old:
            found += [f"{key}: {change}" for change in _changes(old[key], entry)]
        elif _parent(key) in old:  # something new on a name that existed
            if entry.required:
                found.append(f"{key}: new and required")
            elif entry.constraint and (entry.values or entry.types):
                found.append(f"{key}: new restriction")
    return sorted(found)


# --- Collection ------------------------------------------------------------------------------------


def _segment(name: str) -> str:
    return name.replace("/", "%2F")


def _types(node: dict) -> tuple[str, ...] | None:
    alternatives = node.get("oneOf", [node])
    types: set[str] = set()
    for alternative in alternatives:
        kind = alternative.get("type")
        if kind is None:
            return None
        types.update([kind] if isinstance(kind, str) else kind)
    return tuple(sorted(types))


def _values(node: dict) -> tuple[str, ...] | None:
    values: set[str] = set()
    for alternative in node.get("oneOf", [node]):
        if "enum" in alternative or "const" in alternative:
            values.update(json.dumps(v) for v in alternative.get("enum", [alternative.get("const")]))
        elif alternative.get("type") != "boolean":
            return None  # one alternative takes any value
    return tuple(sorted(values)) or None


def _objects(node: dict) -> list[dict]:
    """The node and its ``oneOf`` alternatives that declare fields."""
    return [node, *(a for a in node.get("oneOf", []) if "properties" in a or "additionalProperties" in a)]


def _walk_schema(key: str, node: dict, required: bool, out: Contract) -> None:
    parts = _objects(node)
    out[key] = Entry(
        required=required,
        types=_types(node),
        values=_values(node),
        closed=any(p.get("additionalProperties") is False for p in parts),
    )
    for part in parts:
        needed = set(part.get("required", []))
        for group in ("properties", "patternProperties"):
            for name, child in part.get(group, {}).items():
                _walk_schema(f"{key}/{_segment(name)}", child, name in needed, out)
        if isinstance(part.get("additionalProperties"), dict):
            _walk_schema(f"{key}/*", part["additionalProperties"], False, out)
    if isinstance(node.get("items"), dict):
        _walk_schema(f"{key}/{ARRAY}", node["items"], False, out)


def _rule_condition(
    kind: str,
    rule: dict,
    base_type: str | None,
    parent_when: dict[str, tuple[str, ...]],
) -> tuple[str, dict[str, tuple[str, ...]]]:
    """Read one ``if`` of a schema rule: its type (inherited when nested) and any field conditions."""
    condition = rule.get("if")
    props = condition.get("properties") if isinstance(condition, dict) else None
    if not isinstance(props, dict):
        raise ValueError(f"schema rule of an unknown form in {kind!r}; teach contract.py: {rule}")
    type_name = base_type
    when = dict(parent_when)
    for name, child in props.items():
        values = _values(child) if isinstance(child, dict) else None
        if values is None:
            raise ValueError(f"schema rule of an unknown form in {kind!r}; teach contract.py: {rule}")
        if name == "type":
            if len(values) != 1:
                raise ValueError(f"schema rule of an unknown form in {kind!r}; teach contract.py: {rule}")
            type_name = json.loads(values[0])
        else:
            when[name] = values
    if type_name is None:
        raise ValueError(f"schema rule of an unknown form in {kind!r}; teach contract.py: {rule}")
    return type_name, when


def _else_condition(
    kind: str,
    node: dict,
    parent_when: dict[str, tuple[str, ...]],
    when: dict[str, tuple[str, ...]],
) -> dict[str, tuple[str, ...]]:
    """Complement of the single enum condition added in ``when`` (for the sibling ``else`` branch)."""
    added = {name: values for name, values in when.items() if name not in parent_when}
    if len(added) != 1:
        raise ValueError(
            f"schema rule of an unknown form in {kind!r}; teach contract.py (else needs one field): {node}"
        )
    name, values = next(iter(added.items()))
    enum = ((node.get("properties") or {}).get(name) or {}).get("enum")
    if not isinstance(enum, list):
        raise ValueError(f"schema rule of an unknown form in {kind!r}; teach contract.py (else needs an enum): {node}")
    complement = tuple(sorted({json.dumps(value) for value in enum} - set(values)))
    if not complement:
        raise ValueError(f"schema rule of an unknown form in {kind!r}; teach contract.py (empty else): {node}")
    return {**parent_when, name: complement}


def _add_type_fields(
    kind: str,
    type_name: str,
    fields: dict,
    when: dict[str, tuple[str, ...]],
    out: Contract,
) -> None:
    """Add the required/restricted fields of one rule branch under ``spec/<kind>-type/<type>``."""
    needed = set(fields.get("required", []))
    properties = fields.get("properties", {})
    for name in needed | set(properties):
        key = f"spec/{kind}-type/{type_name}/{name}"
        required = name in needed
        conditional = when if required and when else None
        out[key] = Entry(
            required=required and conditional is None,
            constraint=True,
            values=_values(properties.get(name, {})),
            required_when=conditional,
        )


def _add_branch(
    kind: str,
    node: dict,
    branch: object,
    type_name: str,
    when: dict[str, tuple[str, ...]],
    parent_when: dict[str, tuple[str, ...]],
    out: Contract,
) -> None:
    """Add the fields of a ``then``/``else`` branch, including a nested ``if``/``then``/``else`` inside it."""
    if not isinstance(branch, dict):
        raise ValueError(f"schema rule of an unknown form in {kind!r}; teach contract.py: {branch}")
    _add_type_fields(kind, type_name, branch, when, out)
    if "if" in branch:
        nested_type, nested_when = _rule_condition(kind, {"if": branch["if"]}, type_name, when)
        _add_branch(kind, node, branch.get("then"), nested_type, nested_when, when, out)
        if "else" in branch:
            else_when = _else_condition(kind, node, when, nested_when)
            _add_branch(kind, node, branch["else"], nested_type, else_when, when, out)


def _walk_rule(
    kind: str,
    node: dict,
    rule: dict,
    base_type: str | None,
    parent_when: dict[str, tuple[str, ...]],
    out: Contract,
) -> None:
    """Walk one ``allOf`` rule, including nested ``if``/``then``/``else`` branches."""
    type_name, when = _rule_condition(kind, rule, base_type, parent_when)
    _add_branch(kind, node, rule.get("then"), type_name, when, parent_when, out)
    if "else" in rule:
        _add_branch(
            kind, node, rule["else"], type_name, _else_condition(kind, node, parent_when, when), parent_when, out
        )


def _type_rules(kind: str, node: dict, out: Contract) -> None:
    """``allOf`` rules of the form "if type is X": listed under that step or trigger type."""
    for rule in node.get("allOf", []):
        _walk_rule(kind, node, rule, None, {}, out)


def schema_entries(schema: dict) -> Contract:
    """The spec format as entries under ``spec``."""
    out: Contract = {}
    _walk_schema("spec", schema, False, out)
    for name, node in schema.get("$defs", {}).items():
        _walk_schema(f"spec/$defs/{name}", node, False, out)
        _type_rules(name, node, out)
    return out


#: The positional ``project`` form predates its subcommands (#90): keep its names in the contract.
_CLI_PROJECT_COMPAT = {
    "cli/project": Entry(),
    "cli/project/--paused": Entry(types=("switch",)),
    "cli/project/<action>": Entry(required=True, values=("add", "remove")),
    "cli/project/<path>": Entry(required=True),
}


def _cli_entries() -> Contract:
    import docgen  # pyright: ignore[reportMissingImports]  # sibling script

    parser = docgen.cli_parser()
    out: Contract = {}
    for command, child in [("fabrikant", parser), *((name, p) for name, p, _ in docgen._commands(parser))]:
        out[f"cli/{command}"] = Entry()
        for action in docgen._arguments(child):
            values = None if action.choices is None else tuple(sorted(str(c) for c in action.choices))
            kind = ("switch",) if action.nargs == 0 else ("value",)
            if action.option_strings:
                for flag in action.option_strings:
                    out[f"cli/{command}/{flag}"] = Entry(required=action.required, types=kind, values=values)
            else:
                needed = action.nargs not in ("?", "*")
                out[f"cli/{command}/<{action.dest}>"] = Entry(required=needed, values=values)
    for key, entry in _CLI_PROJECT_COMPAT.items():
        out.setdefault(key, entry)
    return out


def _mcp_entries() -> Contract:
    from fabrikant import mcp_server

    out: Contract = {}
    for tool in mcp_server.TOOLS:
        out[f"mcp/{tool.name}"] = Entry()
        for name, parameter in inspect.signature(tool.fn).parameters.items():
            out[f"mcp/{tool.name}/{name}"] = Entry(required=parameter.default is inspect.Parameter.empty)
    return out


def _template_entries() -> Contract:
    import docgen  # pyright: ignore[reportMissingImports]  # sibling script

    out: Contract = {}
    for path in sorted(docgen.TEMPLATES_DIR.glob(f"*{docgen.TEMPLATE_SUFFIX}")):
        template = path.name.removesuffix(docgen.TEMPLATE_SUFFIX)
        out[f"template/{template}"] = Entry()
        for name, default, _ in docgen.template_params(path):
            out[f"template/{template}/{name}"] = Entry(required=default is None)
    return out


def _load_yaml(path: Path) -> Any:
    """A YAML file; imported lazily so that ``--breaking`` (run with the plain interpreter in CI) stays
    on the standard library."""
    import yaml  # type: ignore

    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _helm_type(node: dict) -> tuple[str, ...] | None:
    """The property's own ``type`` (``oneOf`` and the like are not read), sorted."""
    kind = node.get("type")
    if kind is None:
        return None
    return tuple(sorted([kind] if isinstance(kind, str) else kind))


def _helm_schema_entries(key: str, node: dict | bool, required: bool, out: Contract) -> None:
    """The ``properties`` of a values schema, recursively: path, ``type``, ``enum`` and ``required``.
    A boolean schema (``true``) is an unrestricted entry."""
    if not isinstance(node, dict):
        out[key] = Entry(required=required)
        return
    values = node.get("enum")
    out[key] = Entry(
        required=required,
        types=_helm_type(node),
        values=tuple(sorted(json.dumps(v, sort_keys=True) for v in values)) if values else None,
    )
    needed = set(node.get("required", []))
    for name, child in node.get("properties", {}).items():
        _helm_schema_entries(f"{key}/{_segment(name)}", child, name in needed, out)


def _helm_key_entries(key: str, node: Any, out: Contract) -> None:
    """The keys of a values.yaml, recursively; only the paths count, not the types."""
    out[key] = Entry()
    if isinstance(node, dict):
        for name, child in node.items():
            _helm_key_entries(f"{key}/{_segment(str(name))}", child, out)


def helm_chart_entries(chart: str, values: Any, schema: dict | None) -> Contract:
    """One chart's values as entries under ``helm/<chart>``: the properties of its values.schema.json if it
    has one (and nothing else), else the keys of its values.yaml."""
    out: Contract = {}
    root = f"{HELM_PREFIX}{chart}"
    if schema is not None:
        _helm_schema_entries(root, schema, False, out)
    else:
        _helm_key_entries(root, values, out)
    return out


def _helm_entries() -> Contract:
    """The values of the shipped charts, as entries under ``helm/<chart>``."""
    out: Contract = {}
    for values_path in sorted(HELM_CHARTS.glob("*/values.yaml")):
        chart = values_path.parent
        schema_path = chart / "values.schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8")) if schema_path.exists() else None
        values = None if schema is not None else _load_yaml(values_path) or {}
        out.update(helm_chart_entries(chart.name, values, schema))
    return out


def collect() -> Contract:
    """The contract of the code in this checkout."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fabrikant import config, spec_expand

    out = schema_entries(json.loads(SCHEMA.read_text(encoding="utf-8")))
    out.update({f"spec/step-type/{name}": Entry() for name in config.STEP_TYPES})
    out.update({f"spec/trigger-type/{name}": Entry() for name in config.TRIGGER_TYPES})
    out.update({f"variable/{name}": Entry() for name in spec_expand.RESERVED_VARS})
    out.update({f"env/{variable.name}": Entry() for variable in config.ENV_VARS})
    out.update(_cli_entries())
    out.update(_mcp_entries())
    out.update(_template_entries())
    out.update(_helm_entries())
    return out


# --- Command line ----------------------------------------------------------------------------------


def render(contract: Contract) -> str:
    """One sorted line per name, so a change shows up as a readable diff."""
    lines = [f"  {json.dumps(key)}: {json.dumps(contract[key].to_json(), sort_keys=True)}" for key in sorted(contract)]
    return "{\n" + ",\n".join(lines) + "\n}\n"


def load(path: Path) -> Contract:
    """A contract file written by :func:`render`."""
    return {key: Entry.from_json(data) for key, data in json.loads(path.read_text(encoding="utf-8")).items()}


def marks_breaking(title: str) -> bool:
    """True for a Conventional Commits subject with ``!`` before the colon (format: check-commit-subject.py)."""
    head, colon, _ = title.partition(":")
    return bool(colon) and head.endswith("!")


def api_changes(ref: str) -> list[str]:
    """Breaking changes of the plugin API's signatures since git ``ref``, as Griffe reports them."""
    done = subprocess.run(  # noqa: S603 - fixed command; the ref comes from the caller
        ["uvx", GRIFFE, "check", "--search", "src", "--against", ref, PLUGIN_API],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    found = [line for line in f"{done.stdout}\n{done.stderr}".splitlines() if line.startswith("src/")]
    if done.returncode != 0 and not found:  # Griffe itself failed: that is not "something broke"
        raise RuntimeError(f"griffe check failed (exit {done.returncode}):\n{done.stderr}")
    return found


def report(found: list[str], title: str) -> int:
    """Print the breaking changes; exit code 1 if there are some and the title does not say so."""
    if not found:
        print("No breaking changes to public names.")
        return 0
    print("Breaking changes to public names:\n  " + "\n  ".join(found))
    if marks_breaking(title):
        print("The title marks the change as breaking.")
        return 0
    print(
        "Mark it with '!' before the colon of the PR title (see CONTRIBUTING.md), or keep the old name working.",
        file=sys.stderr,
    )
    return 1


def _compare(old: Path, api_ref: str | None, title: str) -> int:
    found: list[str] = []
    if old.exists():
        found += breaking_changes(load(old), load(CONTRACT))
    else:
        print(f"{old} does not exist: no earlier list of names to compare with.")
    if api_ref:
        found += api_changes(api_ref)
    return report(found, title)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Maintain and compare the list of public names.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="exit 1 if the committed list is stale")
    mode.add_argument("--breaking", type=Path, metavar="OLD", help="compare OLD with the committed list")
    parser.add_argument("--api-against", metavar="REF", help="with --breaking: also compare the plugin API with REF")
    parser.add_argument("--title", help="PR title; default: the PR_TITLE environment variable")
    args = parser.parse_args(argv)

    if args.breaking:
        title = args.title if args.title is not None else os.environ.get("PR_TITLE", "")
        return _compare(args.breaking, args.api_against, title)
    current = render(collect())
    if not args.check:
        CONTRACT.write_text(current, encoding="utf-8")
        return 0
    if CONTRACT.exists() and CONTRACT.read_text(encoding="utf-8") == current:
        return 0
    print(f"{CONTRACT.relative_to(REPO_ROOT)} is stale: run `uv run python scripts/contract.py`.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
