"""Warnings about settings a spec leaves unset although their default changed or will change.

They read the spec file, because an expanded loop no longer tells whether a value comes from the spec or from its
template. Only warnings: a file that cannot be read any more is reported by the next load."""

from __future__ import annotations

from pathlib import Path

import yaml

from .. import config
from ..i18n import t as _t
from ..retry.triggers import TEMPLATE_RETRY_KEY, template_default
from . import expand
from .validation import _walk_steps
from .yaml import load_yaml

#: Key of the ``pr_merge`` step, and the parameter of the same name in the bundled templates.
_MISMATCH = "breaking_mismatch"


def changing_default_warnings(spec: dict) -> list[str]:
    """All warnings of this module for a loaded spec; none for one that did not load."""
    raw = _declared(spec)
    return _hotfix_approval(spec, raw) + _breaking_mismatch(spec, raw) + _template_retry(spec)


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
    """``pr_merge`` steps that leave ``breaking_mismatch`` unset, themselves or as a parameter of the loop's template."""
    found: list[str] = []
    for name, loop in (spec.get("loops") or {}).items():
        for where, step in _walk_steps(loop.get("steps") if isinstance(loop, dict) else None, f"loop {name} step"):
            if step.get("type") == "pr_merge" and _MISMATCH not in step and _checks_breaking(step):
                found.append(where)
    found += [f"loop {name}" for name in _loops_with_unset_param(spec, raw, _MISMATCH)]
    return [
        _t("specs.breaking_mismatch_default_changes", where=where, release=config.NEXT_DEFAULTS_RELEASE)
        for where in found
    ]


def _checks_breaking(step: dict) -> bool:
    """A direct squash checks for breaking commits, and so does every method that can reach a merge queue."""
    method, queue = (
        str(step.get(k) or default).strip().lower() for k, default in (("method", "squash"), ("queue", "auto"))
    )
    return method == "squash" or queue != "never"


def _loops_with_unset_param(spec: dict, raw: dict, param: str) -> list[str]:
    """Loops whose bundled template declares ``param`` while neither ``with:`` nor ``vars:`` sets it. Own ``steps:``
    replace those of the template, so its parameter has no effect there."""
    names: list[str] = []
    for name, declared in _template_loops(raw).items():
        if "steps" in declared or param in (declared.get("with") or {}) or param in (raw.get("vars") or {}):
            continue
        try:
            path = expand.find_template(declared["use"], Path(spec["_path"]))
            if path is None or not expand.is_bundled(path):
                continue  # the default of an own template does not change
            template = expand.load_template(declared["use"], Path(spec["_path"]))
        except (OSError, ValueError, yaml.YAMLError):
            continue
        if param in (template.get("params") or {}):
            names.append(name)
    return names


def _template_retry(spec: dict) -> list[str]:
    """Loops of a bundled template that would retry failed runs if ``template_retry`` were set."""
    if TEMPLATE_RETRY_KEY in spec or spec.get("retry") is not None:
        return []
    loops = [
        name
        for name, loop in (spec.get("loops") or {}).items()
        if isinstance(loop, dict) and "retry" not in loop and template_default(spec, name) is not None
    ]
    if not loops:
        return []
    return [_t("specs.template_retry_default_changes", loops=", ".join(loops), release=config.NEXT_DEFAULTS_RELEASE)]
