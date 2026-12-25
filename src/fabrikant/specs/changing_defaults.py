"""Warnings about settings a spec leaves unset although their default changed or will change.

They read the spec file, because an expanded loop no longer tells whether a value comes from the spec or from its
template. Only warnings: a file that cannot be read any more is reported by the next load."""

from __future__ import annotations

from pathlib import Path

import yaml

from ..i18n import t as _t
from . import expand
from .validation import _walk_steps
from .yaml import load_yaml

#: The release that changes the defaults this module announces.
NEXT_DEFAULTS_RELEASE = "0.6.0"
#: Key of the ``pr_merge`` step, and the parameter of the same name in the bundled templates.
_MISMATCH = "breaking_mismatch"


def changing_default_warnings(spec: dict) -> list[str]:
    """All warnings of this module for a loaded spec; none for one that did not load."""
    raw = _declared(spec)
    return _hotfix_approval(spec, raw) + _breaking_mismatch(spec, raw)


def _declared(spec: dict) -> dict:
    """The spec as written in its file; ``{}`` without a readable file."""
    path = spec.get("_path")
    if spec.get("_error") or not isinstance(path, str) or not path:
        return {}
    try:
        raw = load_yaml(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _template_loops(raw: dict) -> dict[str, dict]:
    """The declared loops that use a template."""
    loops = raw.get("loops")
    declared = loops.items() if isinstance(loops, dict) else ()
    return {str(name): loop for name, loop in declared if isinstance(loop, dict) and "use" in loop}


def _merges_without_approval(loop: dict) -> bool:
    """A tier-1 loop with a ``human_gate`` where nothing asks for a non-critical change. A gate without ``always``
    asks only for a critical one. Like the tier gate, this does not look at the position of an approval."""
    steps = loop.get("steps") or []
    gates = [st for st in steps if st.get("type") == "human_gate"]
    asks = any(st.get("approval") is True for st in steps) or any(st.get("always") is True for st in gates)
    return loop.get("tier") == 1 and bool(gates) and not asks


def _hotfix_approval(spec: dict, raw: dict) -> list[str]:
    """Loops of the ``hotfix`` template with ``gate_always: false`` that do not set ``tier`` themselves: valid in
    0.4.2 with the template's tier 2, but tier 1 (the default since 0.5.0) leaves a non-critical merge unapproved."""
    loops = spec.get("loops") or {}
    return [
        _t("specs.hotfix_without_approval", loop=name)
        for name, declared in _template_loops(raw).items()
        if declared["use"] == "hotfix" and "tier" not in declared and _merges_without_approval(loops.get(name) or {})
    ]


def _breaking_mismatch(spec: dict, raw: dict) -> list[str]:
    """Squash merges that leave ``breaking_mismatch`` unset, on the step or as a parameter of the loop's template."""
    found: list[str] = []
    for name, loop in (spec.get("loops") or {}).items():
        for where, step in _walk_steps(loop.get("steps") if isinstance(loop, dict) else None, f"loop {name} step"):
            if step.get("type") == "pr_merge" and step.get("method", "squash") == "squash" and _MISMATCH not in step:
                found.append(where)
    found += [f"loop {name}" for name in _loops_with_unset_param(spec, raw, _MISMATCH)]
    return [
        _t("specs.breaking_mismatch_default_changes", where=where, release=NEXT_DEFAULTS_RELEASE) for where in found
    ]


def _loops_with_unset_param(spec: dict, raw: dict, param: str) -> list[str]:
    """Loops whose template declares ``param`` while neither ``with:`` nor ``vars:`` sets it."""
    names: list[str] = []
    for name, declared in _template_loops(raw).items():
        if param in (declared.get("with") or {}) or param in (raw.get("vars") or {}):
            continue
        try:
            template = expand.load_template(declared["use"], Path(spec["_path"]))
        except (OSError, ValueError, yaml.YAMLError):
            continue
        if param in (template.get("params") or {}):
            names.append(name)
    return names
