"""Branches a remote run needs from ``origin``, as far as they are known when it starts (ADR 0072)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..context import _substitute, missing_vars
from ..launcher.request import RunRequest
from ..validation import validate_branch_name

# Step types that name a branch the run must have: ``(step key, default)``.
_BRANCH_KEYS = {"git": ("branch", ""), "pr": ("base", "main")}


@dataclass(frozen=True)
class UnresolvedBranch:
    """A branch name with variables that only exist while the run executes."""

    step: str
    variables: tuple[str, ...]


@dataclass(frozen=True)
class LoopBranches:
    """``named`` branches of a loop (they need not exist on origin yet) and the ``unresolved`` ones."""

    named: tuple[str, ...] = ()
    unresolved: tuple[UnresolvedBranch, ...] = ()


def _start_variables(spec: Mapping[str, Any], request: RunRequest) -> dict[str, str]:
    """The variables of the run context that exist before the first step (see ``engine._build_ctx``)."""
    variables = {
        "project": request.project,
        "loop": request.loop,
        "trigger": request.trigger,
        "note": request.note,
        "run_id": request.run_id,
        "root": str(spec.get("root", "")),
        **{k: str(v) for k, v in (spec.get("env") or {}).items()},
        **{k: str(v) for k, v in (request.initial_vars or {}).items()},
    }
    if repo := spec.get("repo"):
        variables["branch"] = repo["branch"]
    return variables


def _usable(name: str) -> bool:
    """False for names that no step would accept; they never reach a git refspec."""
    try:
        validate_branch_name(name)
    except ValueError:
        return False
    return True


def loop_branches(spec: Mapping[str, Any], loop_name: str, request: RunRequest) -> LoopBranches:
    """Branches named by the ``git`` and ``pr`` steps of the loop."""
    variables = _start_variables(spec, request)
    named: dict[str, None] = {}
    unresolved: list[UnresolvedBranch] = []
    for step in spec["loops"][loop_name]["steps"]:
        key, default = _BRANCH_KEYS.get(step.get("type"), ("", ""))
        raw = step.get(key, default) if key else ""
        if not raw:
            continue
        if missing := missing_vars(str(raw), variables):
            unresolved.append(UnresolvedBranch(str(step.get("name", "")), tuple(missing)))
        elif _usable(name := _substitute(str(raw), variables)):
            named[name] = None
    return LoopBranches(tuple(named), tuple(unresolved))
