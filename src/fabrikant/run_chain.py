"""The planned step chain of a run, derived from its spec snapshot.

The UI shows every step of a loop from the start, including the ones still ahead.  The
chain is built from the run's stored spec snapshot (not the current project spec), so a
run keeps showing the chain it actually started with.  A step the engine repeats in one
record (``pr_review`` review/fix rounds, a shell gate with ``fix_round``) appears once,
marked as repeatable; the UI tracks its current round from the step's extra records.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ChainStep:
    """One planned step of a run's chain."""

    name: str
    type: str
    repeat: bool = False

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form returned by ``GET /api/run/<id>``."""
        return {"name": self.name, "type": self.type, "repeat": self.repeat}


def _step_repeats(step: Mapping[str, Any]) -> bool:
    """Whether the engine can run this step more than once as one chain element."""
    step_type = str(step.get("type") or "")
    if step_type == "pr_review":
        raw = step.get("max_rounds", 2)
        try:
            return int(raw) > 0
        except (TypeError, ValueError):
            return True
    return step_type == "shell" and isinstance(step.get("fix_round"), Mapping)


def build_chain(spec: Mapping[str, Any] | None, loop_name: str) -> list[ChainStep]:
    """The ordered steps of ``loop_name`` in ``spec`` (junk/missing data → empty list)."""
    if not isinstance(spec, Mapping):
        return []
    loops = spec.get("loops")
    if not isinstance(loops, Mapping):
        return []
    loop = loops.get(loop_name)
    if not isinstance(loop, Mapping):
        return []
    steps = loop.get("steps")
    if not isinstance(steps, list | tuple):
        return []
    out: list[ChainStep] = []
    for i, step in enumerate(steps, 1):  # the engine numbers unnamed steps from 1
        if not isinstance(step, Mapping):
            continue
        name = str(step.get("name") or f"step-{i}")
        step_type = str(step.get("type") or "?")
        out.append(ChainStep(name=name, type=step_type, repeat=_step_repeats(step)))
    return out


def chain_from_snapshot(snapshot: Mapping[str, Any] | None, loop_name: str) -> list[dict[str, Any]]:
    """The chain payload of a stored spec snapshot (empty without a usable snapshot/loop)."""
    spec = snapshot.get("spec") if isinstance(snapshot, Mapping) else None
    return [step.to_dict() for step in build_chain(spec if isinstance(spec, Mapping) else None, loop_name)]
