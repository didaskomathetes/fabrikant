"""Merge-gate check snapshots: resolving the gate's PR/repository and comparing the stored snapshot with the
current code-host state (issue #924).

The snapshot captured when a merge gate opens is never rewritten. A human viewing a still-pending gate gets a
display-only change marker computed from a fresh code-host read; an unreadable or unsupported read yields no marker
(unknown is never treated as a change). No function here stores anything or ends a run.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..specs import with_default_repo


def is_pr_merge_step(step: object) -> bool:
    """Whether a loop step is a ``pr_merge`` step (by type, or by the literal name)."""
    return isinstance(step, Mapping) and (step.get("type") == "pr_merge" or step.get("name") == "pr_merge")


def merge_step(spec: Mapping[str, Any], loop_name: str, step: str, step_index: object) -> Mapping[str, Any] | None:
    """The ``pr_merge`` step a run gate leads to: the waiting step itself or the next loop step."""
    loop = (spec.get("loops") or {}).get(loop_name)
    loop = loop if isinstance(loop, Mapping) else {}
    steps = [s for s in (loop.get("steps") or []) if isinstance(s, Mapping)]
    index = step_index if isinstance(step_index, int) and not isinstance(step_index, bool) else None
    if index is None or not 1 <= index <= len(steps):
        index = next((i for i, s in enumerate(steps, 1) if s.get("name") == step), None)
    if index is None:
        if step == "pr_merge":
            return {"name": "pr_merge", "type": "pr_merge"}
        return None
    if is_pr_merge_step(steps[index - 1]):
        return steps[index - 1]
    if index < len(steps) and is_pr_merge_step(steps[index]):
        return steps[index]
    return None


def gate_leads_to_merge(spec: Mapping[str, Any], loop_name: str, step: str, step_index: object) -> bool:
    """Whether a run gate leads to a merge: its step or next loop step is ``pr_merge``."""
    return merge_step(spec, loop_name, step, step_index) is not None


def gate_repo(spec: Mapping[str, Any], loop_name: str) -> str:
    """Repository a loop's PR gate belongs to: its trigger repo, else the project's ``github``, else a step repo.

    A loop whose trigger is not ``on_pr`` (e.g. ``on_issue`` or a manually triggered loop) can still open, review
    and merge a PR; the repo may only be configured on its triggers or repo-bearing steps (the develop template)."""
    loop = (spec.get("loops") or {}).get(loop_name)
    loop = loop if isinstance(loop, Mapping) else {}
    triggers = [t for t in loop.get("triggers") or [] if isinstance(t, Mapping)]
    for ttype in ("on_pr", ""):
        for trig in triggers:
            if (not ttype or trig.get("type") == ttype) and (repo := str(trig.get("repo") or "").strip()):
                return repo
    if repo := str(spec.get("github") or "").strip():
        return repo
    for step in loop.get("steps") or []:
        if isinstance(step, Mapping) and (
            repo := str(with_default_repo(dict(spec), dict(step)).get("repo") or "").strip()
        ):
            return repo
    return ""


def gate_pr_number(subject: Mapping[str, Any], repo: str = "") -> str:
    """PR number of a stored run gate: its ``pr`` link, else its ``trigger_key`` (an ``on_pr`` trigger)."""
    from ..engine_intent import _pr_number_from_url

    number = _pr_number_from_url(subject.get("pr"))
    if number:
        return number
    from ..retry_triggers import parse_trigger_key

    key = parse_trigger_key(str(subject.get("trigger_key") or ""))
    return str(key[2]) if key is not None and key[0] == "pr" and (not repo or key[1] == repo) else ""


def check_change(snapshot: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, Any] | None:
    """Display-only difference between a stored check snapshot and a fresh one (``None`` when unchanged).

    Both are normalized snapshots (``head_sha`` and a ``checks`` list). A differing head is named with both heads; a
    differing check names its snapshot and current state, with ``None`` for a check that appeared or disappeared."""
    old_head = str(snapshot.get("head_sha") or "")
    new_head = str(current.get("head_sha") or "")
    change: dict[str, Any] = {}
    if old_head != new_head:
        change["head"] = {"snapshot": old_head, "current": new_head}
    old_states = {str(c["name"]): str(c["state"]) for c in snapshot.get("checks") or []}
    new_states = {str(c["name"]): str(c["state"]) for c in current.get("checks") or []}
    checks: list[dict[str, Any]] = []
    for name in sorted(old_states.keys() | new_states.keys()):
        before, after = old_states.get(name), new_states.get(name)
        if before != after:
            checks.append({"name": name, "snapshot": before, "current": after})
    if checks:
        change["checks"] = checks
    return change or None
