#!/usr/bin/env python3
"""The names users depend on, as a committed list, and the check for breaking changes to them (issue #134).

``contract.py`` writes ``docs/public-contract.json``; ``--check`` fails if it is stale. ``--breaking OLD.json``
compares an older list with the committed one and, with ``--api-against REF``, the plugin API ``fabrikant.sdk``
with that git ref (Griffe, run through ``uvx``). It exits 1 if something broke and the PR title (``--title`` or
``PR_TITLE``) has no ``!``. Comparing needs only the standard library; generating needs the package.

Covered: CLI commands and arguments, MCP tools and their arguments, parameters of the bundled templates,
``FABRIKANT_*`` environment variables, runtime variables, step and trigger types, the spec JSON schema, the
signatures of ``fabrikant.sdk`` and the Helm charts' values: the paths their templates read (typed by their
defaults) and the paths their ``values.schema.json`` constrains (typed and required by it). Not covered:
changes in behaviour behind an unchanged name (including defaults that change), value keys a chart's templates
do not read and its schema does not constrain, value patterns and limits in the schema, and the server's HTTP
API. The chart templates are scanned statically (a heuristic, not a template parser; see
:func:`_scan_template`), so reads it does not see are not listed.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import re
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
VALUES_KEY = "Values"  # the only root whose paths are chart values
NOT_VALUES = ("Chart", "Release")  # roots that are not chart values
SCOPED_KEYS = ("define", "block")  # their dot is an include's argument, not this file's


@dataclass(frozen=True)
class Entry:
    """One public name and what it accepts. Keys are paths: ``cli/run/--loop`` belongs to ``cli/run``."""

    required: bool = False
    #: A rule on a name listed elsewhere (e.g. "a shell step needs cmd"): dropping it breaks nothing.
    constraint: bool = False
    types: tuple[str, ...] | None = None  # accepted JSON types; None = not restricted
    values: tuple[str, ...] | None = None  # accepted values; None = not restricted
    closed: bool = False  # an object that rejects unknown fields

    def to_json(self) -> dict[str, Any]:
        """Only what differs from the default, so the committed file stays readable."""
        defaults = Entry()
        return {k: v for k, v in asdict(self).items() if v != getattr(defaults, k)}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Entry:
        """Inverse of :meth:`to_json`; unknown keys (from a newer format) are ignored."""
        known = {f.name for f in fields(cls)}
        values: dict[str, Any] = {k: tuple(v) if isinstance(v, list) else v for k, v in data.items() if k in known}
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


def _type_rules(kind: str, node: dict, out: Contract) -> None:
    """``allOf`` rules of the form "if type is X": listed under that step or trigger type."""
    for rule in node.get("allOf", []):
        try:
            type_name = rule["if"]["properties"]["type"]["const"]
        except KeyError as e:
            raise ValueError(f"schema rule of an unknown form in {kind!r}; teach contract.py: {rule}") from e
        then = rule["then"]
        needed = set(then.get("required", []))
        for name in needed | set(then.get("properties", {})):
            out[f"spec/{kind}-type/{type_name}/{name}"] = Entry(
                required=name in needed,
                constraint=True,
                values=_values(then.get("properties", {}).get(name, {})),
            )


def schema_entries(schema: dict) -> Contract:
    """The spec format as entries under ``spec``."""
    out: Contract = {}
    _walk_schema("spec", schema, False, out)
    for name, node in schema.get("$defs", {}).items():
        _walk_schema(f"spec/$defs/{name}", node, False, out)
        _type_rules(name, node, out)
    return out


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


def _helm_type(value: Any) -> tuple[str, ...] | None:
    """The JSON type a Helm value of this default must keep, or ``None`` (no default, no restriction).

    An int default is reported as ``number``; a chart's ``values.schema.json`` may tighten such a key to
    ``integer``. That is intended, but similar keys can then carry different types (``integer`` where the
    schema says so, ``number`` where it does not).
    """
    if isinstance(value, bool):  # before int: bool is a subclass of it
        return ("boolean",)
    if isinstance(value, (int, float)):
        return ("number",)
    if isinstance(value, str):
        return ("string",)
    if isinstance(value, list):
        return ("array",)
    if isinstance(value, dict):
        return ("object",)
    return None


def _read_tokens(action: str) -> list[str]:
    """The value reads in one template action: ``.Values.a.b``, a relative ``.b`` or a bound variable ``$v.c``."""
    action = re.sub(r'"[^"]*"|`[^`]*`', "", action)  # string literals are not reads
    return re.findall(r"(?:\$\w+|\.\w+)(?:\.\w+)*", action)


def _resolve(token: str, variables: dict[str, str], dot: str | None) -> str | None:
    """The values path of one read token, or ``None`` (a variable the scanner does not track, ``.Chart``, ...)."""
    if token.startswith("$"):
        name, _, rest = token.partition(".")
        base = variables.get(name)
        return f"{base}/{rest.replace('.', '/')}" if base is not None and rest else base
    segments = token[1:].split(".")
    if segments[0] == VALUES_KEY:
        return "/".join(segments[1:]) or None
    if segments[0] in NOT_VALUES or dot is None:
        return None
    return f"{dot}/{'/'.join(segments)}"


@dataclass
class _Block:
    """One open block of a template: the dot it gives relative reads."""

    dot: str | None


@dataclass
class ScanState:
    """What the scanner tracks through one template file: ``$var`` bindings and the dot of each open block."""

    variables: dict[str, str]
    blocks: list[_Block]

    @property
    def dot(self) -> str | None:
        return self.blocks[-1].dot if self.blocks else None


def _bind_variable(state: ScanState, body: str) -> None:
    """A ``$var := expression``: track the variable if the expression resolves to a values path."""
    match = re.match(r"(\$[\w-]+)\s*(?::=|=)\s*(\S+)$", body)
    if match and (path := _resolve(match.group(2), state.variables, state.dot)) is not None:
        state.variables[match.group(1)] = path


def _dotted(expression: str, variables: dict[str, str], dot: str | None) -> str | None:
    """The values path a block's dot takes, or ``None`` (an expression the scanner does not track)."""
    return _resolve(expression, variables, dot) if not re.search(r"\s", expression) else None


def _open_dotted_block(state: ScanState, expression: str) -> None:
    """A ``with``: the block's dot is the expression's path, or ``None`` if the scanner does not track it."""
    state.blocks.append(_Block(_dotted(expression, state.variables, state.dot)))


def _open_range(state: ScanState, expression: str, values: Any) -> None:
    """A ``range``: a ranged list gives its items a ``[]`` segment; any range is one open block."""
    item: list[str] = []
    if ":=" in expression or " =" in expression:
        split = re.split(r"\s*[:=]\s*", expression, maxsplit=1)
        item, expression = [name for name in split[0].split(",") if name.startswith("$")], split[1].strip()
    path = _resolve(expression, state.variables, state.dot) if not re.search(r"\s", expression) else None
    if path is not None and isinstance(_at(values, path), list):
        if item:
            state.variables[item[-1]] = f"{path}/{ARRAY}"
        else:
            state.blocks.append(_Block(f"{path}/{ARRAY}"))
            return
    state.blocks.append(_Block(None))


def _scan_template(text: str, values: Any, state: ScanState, paths: set[str]) -> None:
    """One template file: the values paths its actions read, following ``$var`` bindings and block dots.

    Heuristic, by design: it is a regex scan, not a template parser. Reads through ``include``/``tpl``,
    ``index .Values "x"`` and variables bound outside the scanned scope are not seen, and a variable
    assigned in a block stays visible after its ``end``.
    """
    for action in re.findall(r"\{\{.*?\}\}", text, re.DOTALL):
        body = action[2:-2].strip(" \t\n\r-")
        if body.startswith("/*"):  # a comment
            continue
        words = body.split()
        keyword = words[0] if words else ""
        if keyword in SCOPED_KEYS:
            state.variables = {}
            state.blocks.append(_Block(None))
        elif keyword == "end":
            if state.blocks:
                state.blocks.pop()
        elif keyword == "else":
            # The ``else`` belongs to the innermost open block (``if``, ``with`` or ``range``). Its branch
            # sees the dot that encloses the block, so an ``else with`` resolves against that dot.
            if state.blocks:
                index = len(state.blocks) - 1
                enclosing = state.blocks[index - 1].dot if index > 0 else None
                if len(words) > 1 and words[1] == "with":
                    expression = " ".join(words[2:]).strip()
                    for token in _read_tokens(expression):
                        if (path := _resolve(token, state.variables, enclosing)) is not None:
                            paths.add(path)
                    state.blocks[index] = _Block(_dotted(expression, state.variables, enclosing))
                else:
                    state.blocks[index] = _Block(enclosing)
        else:
            for token in _read_tokens(body):
                if (path := _resolve(token, state.variables, state.dot)) is not None:
                    paths.add(path)
            _bind_variable(state, body)
            if keyword == "if":  # it inherits the enclosing dot
                state.blocks.append(_Block(state.dot))
            elif keyword == "with":
                _open_dotted_block(state, body[len(keyword) :].strip())
            elif keyword == "range":
                _open_range(state, body[len(keyword) :].strip(), values)


def _at(values: Any, path: str) -> Any:
    """The default at a values path, or ``None`` (no default)."""
    node = values
    for segment in path.split("/"):
        if not isinstance(node, dict) or segment not in node:
            return None
        node = node[segment]
    return node


def _load_yaml(path: Path) -> Any:
    """A YAML file; imported lazily so that ``--breaking`` (run with the plain interpreter in CI) stays
    on the standard library."""
    import yaml  # type: ignore

    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _template_value_paths(chart: Path) -> set[str]:
    """The values paths the chart's templates read; fields of ranged list items carry a ``[]`` segment.

    A key the templates only pass through (e.g. ``toYaml .Values.resources``) is not listed here: its keys are
    the user's, not chart options, unless the chart's schema constrains them (see
    :func:`helm_chart_entries`).
    """
    values = _load_yaml(chart / "values.yaml")
    paths: set[str] = set()
    for template in sorted(chart.glob("templates/**/*")):
        if template.is_file():
            _scan_template(template.read_text(encoding="utf-8"), values, ScanState({}, []), paths)
    return paths


def _merged_properties(node: dict, parts: list[dict]) -> dict[str, dict]:
    """The property schemas of an object node: its own AND its ``oneOf`` alternatives' (which are OR-ed).

    A name every alternative declares gets ``oneOf`` over those schemas (so removing one alternative is
    seen); a name some alternative leaves open is unconstrained by the alternatives.
    """
    alternatives = parts[1:]
    names = {name for part in parts for name in part.get("properties", {})}
    merged: dict[str, dict] = {}
    for name in sorted(names):
        base = dict(node.get("properties", {}).get(name, {}))
        declared = [a["properties"][name] for a in alternatives if name in a.get("properties", {})]
        if declared and len(declared) == len(alternatives) and "oneOf" not in base:
            base["oneOf"] = declared
        merged[name] = base
    return merged


def _helm_schema_paths(
    path: str, node: dict[str, Any], required: bool, out: dict[str, Entry], constraint: bool = False
) -> None:
    """One chart's values.schema.json: path → the constraints ``helm install`` enforces on that key.

    Collected independently of the defaults and the templates' reads: a key the schema constrains is a
    chart value even when no template reads it, and making one ``required`` shows up in the contract. A
    required name with no (nonempty) property schema, a typed ``additionalProperties`` wildcard and
    ``additionalProperties: false`` are constraints too, so they are recorded.
    """
    if not isinstance(node, dict):
        return
    parts = _objects(node)  # the node and its ``oneOf`` object alternatives, as in the spec schema walker
    entry = Entry(
        required=required,
        types=_types(node) or (("object",) if "properties" in node else None),
        values=_values(node),
        closed=any(p.get("additionalProperties") is False for p in parts),
        constraint=constraint,
    )
    out[path] = entry  # parents too, so a child added later is compared against an existing parent
    needed_all = {name for part in parts for name in part.get("required", [])}
    for name, child in _merged_properties(node, parts).items():
        _helm_schema_paths(f"{path}/{_segment(name)}" if path else _segment(name), child, name in needed_all, out)
    for part in parts:
        needed = set(part.get("required", []))
        for name in sorted(needed):  # a required name with no property schema is a constraint too
            key = f"{path}/{_segment(name)}" if path else _segment(name)
            if key not in out:
                out[key] = Entry(required=True)
        if isinstance(part.get("additionalProperties"), dict):
            _helm_schema_paths(f"{path}/*", part["additionalProperties"], False, out, constraint=True)
    if isinstance(node.get("items"), dict):
        _helm_schema_paths(f"{path}/{ARRAY}", node["items"], False, out)


def _helm_defaults(key: str, path: str, node: Any, constrained: dict[str, Entry], out: Contract) -> None:
    """The defaults of one chart: an entry per key of its values.yaml (the source of truth)."""
    entry = Entry(types=_helm_type(node))
    if path in constrained:  # the schema is the stricter source: it wins over the default
        schema = constrained[path]
        entry = Entry(
            required=schema.required,
            types=schema.types,  # an unconstrained schema accepts any type, whatever the default is
            values=schema.values,
            closed=schema.closed,
        )
    out[key] = entry
    if isinstance(node, dict):
        for name, child in node.items():
            _helm_defaults(
                f"{key}/{_segment(name)}",
                f"{path}/{_segment(name)}" if path else _segment(name),
                child,
                constrained,
                out,
            )


def helm_chart_entries(chart: str, values: Any, schema: dict | None, reads: set[str]) -> Contract:
    """One chart's values as entries under ``helm/<chart>``: one per path its templates read (typed by the
    default) and one per path its values.schema.json constrains (typed and required by it), the schema
    winning where both cover a path.

    Fields of ranged list items get their type only from the schema: without one, the entry is untyped
    (``{}``) and a type change there is not caught.
    """
    root = f"{HELM_PREFIX}{chart}"
    constrained: dict[str, Entry] = {}
    if schema:
        _helm_schema_paths("", schema, False, constrained)
    out: Contract = {root: Entry(types=_helm_type(values))}
    root_schema = constrained.get("")
    if root_schema is not None:  # the schema's own constraints on the values object (e.g. closed)
        out[root] = Entry(
            required=root_schema.required,
            types=root_schema.types,
            values=root_schema.values,
            closed=root_schema.closed,
        )
    _helm_defaults(root, "", values, constrained, out)
    for path, entry in constrained.items():
        if path and f"{root}/{path}" not in out:  # schema paths the defaults did not list; the root is set above
            out[f"{root}/{path}"] = entry
    for read in reads:  # ranged list items: the object and the fields its templates read on it
        if f"/{ARRAY}/" in read:
            out.setdefault(f"{root}/{read.rsplit(f'/{ARRAY}/', 1)[0]}/{ARRAY}", Entry(types=("object",)))
            out.setdefault(f"{root}/{read}", constrained.get(read, Entry()))
    for read in sorted(reads):  # template reads and their ancestors, even where no default or schema lists them
        parts = read.split("/")
        for depth in range(1, len(parts) + 1):
            ancestor = "/".join(parts[:depth])
            out.setdefault(f"{root}/{ancestor}", constrained.get(ancestor, Entry()))
    return out


def _helm_entries() -> Contract:
    """The values of the shipped charts, as entries under ``helm/<chart>``."""
    out: Contract = {}
    for values_path in sorted(HELM_CHARTS.glob("*/values.yaml")):
        chart = values_path.parent
        values = _load_yaml(values_path) or {}
        schema_path = chart / "values.schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8")) if schema_path.exists() else None
        out.update(helm_chart_entries(chart.name, values, schema, _template_value_paths(chart)))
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
