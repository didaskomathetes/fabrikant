"""The ``x-types`` annotations of the spec schema (issue #105) match what the code reads.

They drive the per-type key tables of ``docs/steps.md`` and ``docs/triggers.md``. The tests read the source: a key
read as ``step.get("k")``, ``step["k"]``, ``"k" in step`` or passed as ``f(step, "k")`` counts, constants included.
"""

import ast
import importlib
import re
import sys

import pytest

from fabrikant import config

sys.path.insert(0, str(config.PACKAGE_DIR.parents[1] / "scripts"))

import docgen  # noqa: E402  # pyright: ignore[reportMissingImports]  # a script, not part of the package

STEP = docgen.schema_definition("step")
TRIGGER = docgen.schema_definition("trigger")

#: Types that start an agent session and hand their step mapping to the backend.
SESSION_TYPES = ("agent", "review", "pr_review")
#: Step type → the modules that implement it. ``report`` is inline in the step dispatch.
STEP_MODULES = {
    **{t: (f"steps.{t}",) for t in config.STEP_TYPES if t not in ("report", "pr_review", "pr_merge")},
    # pr_merge is split across a facade and internal modules (see test_pr_merge_split.py).
    "pr_merge": (
        "steps.pr_merge",
        "steps.pr_merge_direct",
        "steps.pr_merge_queue",
        "steps.pr_merge_update",
    ),
    # pr_review is split across a facade and internal modules (see test_pr_review_split.py).
    "pr_review": ("steps.pr_review", "steps.pr_review_fix", "steps.pr_review_loop", "steps.pr_review_posting"),
}
#: Module that reads step keys on behalf of several types → those types.
SHARED_MODULES = {
    "steps.agent": SESSION_TYPES,
    "steps.agent_session": SESSION_TYPES,
    "steps.shell": ("agent",),  # the legacy `cmd` agent runs through the shell step
    "specs.validation": (
        "agent",
        "shell",
    ),  # _validate_step_common reads cross-type keys (sandboxed, github_identity, allow_agent_token)
    "steps.llm": ("human_gate",),  # human_gate hands some keys on to the llm step
    "steps.extra_context": ("llm", "agent", "review", "pr_review", "human_gate"),
    "context": ("shell", *SESSION_TYPES),
    "billing": ("llm", *SESSION_TYPES),
    "connections": SESSION_TYPES,
    "backends.claude_code": SESSION_TYPES,
    "backends.codex": SESSION_TYPES,
    "backends.copilot": SESSION_TYPES,
    "backends.opencode": SESSION_TYPES,
    "backends.opencode_cli": SESSION_TYPES,
}
#: Single keys a step type reads through another type's helper: (type, key) → where.
BORROWED_KEYS = {("human_gate", "pr"): "steps.pr_review._resolve_pr_number"}
TRIGGER_MODULES = (
    "alerts",
    "retry.chains",
    "retry.triggers",
    "scheduler",
    "scheduler_poll",
    "server.endpoints_decisions",
    "datadog",
    "slack",
    "specs.validation",
    "webhook",
)
_STEP_NAMES = {"step", "st"}  # st: the step-dict parameter name used in specs/validation.py validation
_TRIGGER_NAMES = {"trig", "trigger", "t"}


def _string_keys(value: object) -> set[str]:
    if isinstance(value, str):
        return {value}
    if isinstance(value, (tuple, list, set, frozenset)) and all(isinstance(v, str) for v in value):
        return set(value)
    return set()


def _resolved_keys(node: ast.expr, constants: dict) -> set[str]:
    """String keys named by a literal, a string constant or a constant sequence of strings."""
    if isinstance(node, ast.Constant):
        return _string_keys(node.value)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return set().union(*(_resolved_keys(elt, constants) for elt in node.elts))
    if isinstance(node, ast.Name):
        return _string_keys(constants.get(node.id))
    if isinstance(node, ast.Attribute):
        owner = constants.get(node.value.id) if isinstance(node.value, ast.Name) else None
        if owner is not None and hasattr(owner, node.attr):
            return _string_keys(getattr(owner, node.attr))
        return _string_keys(constants.get(node.attr))
    return set()


def _mapping_key_uses(root: ast.AST, names: set[str]) -> list[ast.expr]:
    """Expressions in ``root`` used as a key of a mapping called one of ``names``."""
    used: list[ast.expr] = []
    for node in ast.walk(root):
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id in names:
            used.append(node.slice)
        elif isinstance(node, ast.Compare) and isinstance(node.ops[0], ast.In | ast.NotIn):
            first = node.comparators[0]
            if isinstance(first, ast.Name) and first.id in names:
                used.append(node.left)
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in ("get", "pop") and node.args:
                if isinstance(func.value, ast.Name) and func.value.id in names:
                    used.append(node.args[0])
            elif len(node.args) > 1 and isinstance(node.args[0], ast.Name) and node.args[0].id in names:
                used.append(node.args[1])
    return used


def _loop_read_keys(tree: ast.AST, names: set[str], constants: dict) -> set[str]:
    """Keys read in a loop/comprehension iterating over a constant tuple (``for key in KEYS``)."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.For, ast.AsyncFor)):
            loop_specs = [(node.target, node.iter, ast.Module(body=node.body + node.orelse, type_ignores=[]))]
        elif isinstance(node, (ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp)):
            loop_specs = [(gen.target, gen.iter, node) for gen in node.generators]
        else:
            continue
        for target, iterable, subtree in loop_specs:
            if not isinstance(target, ast.Name):
                continue
            keys = _resolved_keys(iterable, constants)
            uses = _mapping_key_uses(subtree, names)
            if keys and any(isinstance(key, ast.Name) and key.id == target.id for key in uses):
                found |= keys
    return found


def keys_read(source: str, names: set[str], constants: dict | None = None) -> set[str]:
    """Literal keys (or string constants) that ``source`` reads from a mapping called one of ``names``."""
    constants = constants or {}
    tree = ast.parse(source)
    found: set[str] = set()
    for key_node in _mapping_key_uses(tree, names):
        found |= _resolved_keys(key_node, constants)
    return found | _loop_read_keys(tree, names, constants)


def module_keys(module_name: str, names: set[str]) -> set[str]:
    module = importlib.import_module(f"fabrikant.{module_name}")
    source = (config.PACKAGE_DIR / f"{module_name.replace('.', '/')}.py").read_text(encoding="utf-8")
    return keys_read(source, names, vars(module))


def _inline_report_keys() -> set[str]:
    source = (config.PACKAGE_DIR / "engine_step.py").read_text(encoding="utf-8")
    handler = next(
        n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef) and n.name == "_dispatch_report"
    )
    return keys_read(ast.unparse(handler), _STEP_NAMES) - {"type"}


def step_keys_by_type() -> dict[str, set[str]]:
    """Step type → schema keys the code reads for it."""
    read = {t: set() for t in config.STEP_TYPES}
    read["report"] = _inline_report_keys()
    for step_type, modules in STEP_MODULES.items():
        for module in modules:
            read[step_type] |= module_keys(module, _STEP_NAMES)
    for module, step_types in SHARED_MODULES.items():
        keys = module_keys(module, _STEP_NAMES)
        for step_type in step_types:
            read[step_type] |= keys
    return {t: keys & set(STEP["properties"]) for t, keys in read.items()}


def _types_of(definition: dict, key: str, all_types: tuple[str, ...]) -> set[str]:
    types = definition["properties"][key][docgen.TYPES_KEY]
    return set(all_types) if types == docgen.ALL_TYPES else set(types)


@pytest.mark.parametrize(("definition", "types"), [(STEP, config.STEP_TYPES), (TRIGGER, config.TRIGGER_TYPES)])
def test_every_property_names_known_types(definition, types):
    for key, prop in definition["properties"].items():
        annotated = prop.get(docgen.TYPES_KEY)
        assert annotated == docgen.ALL_TYPES or (annotated and set(annotated) <= set(types)), key


@pytest.mark.parametrize(("definition", "types"), [(STEP, config.STEP_TYPES), (TRIGGER, config.TRIGGER_TYPES)])
def test_required_keys_belong_to_their_type(definition, types):
    for type_name, keys in docgen.type_keys(definition, types).items():
        for key in keys.required:
            assert type_name in _types_of(definition, key, types), (type_name, key)


@pytest.mark.parametrize("step_type", config.STEP_TYPES)
def test_every_key_a_step_module_reads_is_annotated_for_its_type(step_type):
    """A step starting to read a key must list its type, or the docs table lacks it."""
    modules = STEP_MODULES.get(step_type)
    read = set().union(*(module_keys(module, _STEP_NAMES) for module in modules)) if modules else _inline_report_keys()
    for key in sorted(read & set(STEP["properties"])):
        assert step_type in _types_of(STEP, key, config.STEP_TYPES), key


def test_every_annotated_step_key_is_read_for_that_type():
    """The other direction: the table must not promise a key the type ignores."""
    read = step_keys_by_type()
    unread = [
        (step_type, key)
        for key, prop in STEP["properties"].items()
        if prop[docgen.TYPES_KEY] != docgen.ALL_TYPES and not prop.get("deprecated")  # deprecated: accepted, ignored
        for step_type in prop[docgen.TYPES_KEY]
        if key not in read[step_type] and (step_type, key) not in BORROWED_KEYS
    ]
    assert unread == []


def test_every_trigger_key_is_read():
    """Coarser than for steps: the scheduler and server read several trigger types in one module."""
    read = set().union(*(module_keys(module, _TRIGGER_NAMES) for module in TRIGGER_MODULES))
    assert set(TRIGGER["properties"]) - read == set()


def test_key_reader_sees_the_forms_used_in_the_code():
    source = "a = step['a']; step.get('b'); 'c' in step; _text(step, 'd', ctx); step.get(KEY); other.get('x')"

    assert keys_read(source, {"step"}, {"KEY": "e"}) == {"a", "b", "c", "d", "e"}


def _step_table_fields() -> list[tuple[str, str]]:
    """``(type, key)`` of the "Fields" column of the hand-written table in docs/steps.md."""
    page = (docgen.REPO_ROOT / "docs" / "steps.md").read_text(encoding="utf-8")
    table = page[page.index("| Type ") : page.index("\n\n", page.index("| Type "))]
    found = []
    for row in table.splitlines()[2:]:
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", row)[1:-1]]
        step_type, fields = cells[0].strip("`"), cells[1]
        # Only the key itself: not `emit: {var: ...}` details, defaults in brackets or alternatives.
        outside = re.sub(r"\([^()]*(\([^()]*\))?[^()]*\)", "", fields.split("legacy:")[0])
        found += [(step_type, m) for m in re.findall(r"`([a-z_]+)(?=[`:/])", outside)]
    return found


def test_hand_written_step_table_names_only_keys_of_the_type():
    fields = _step_table_fields()

    assert len(fields) > 60
    wrong = [
        (step_type, key)
        for step_type, key in fields
        if key not in STEP["properties"] or step_type not in _types_of(STEP, key, config.STEP_TYPES)
    ]
    assert wrong == []
