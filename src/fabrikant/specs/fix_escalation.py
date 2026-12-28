"""Warning for ``escalate_on_fix_failure`` when no escalation loop would start for the pull request."""

from __future__ import annotations

from collections.abc import Mapping

from .. import config
from ..flowmap import EffectOp, ItemKind, ItemState, consumers_of, step_effects
from ..i18n import t
from ..steps.escalation import escalation_label
from .core import with_default_repo
from .validation import _walk_steps


def _loops(spec: Mapping) -> dict[str, dict]:
    return {str(name): ldef for name, ldef in (spec.get("loops") or {}).items() if isinstance(ldef, dict)}


def _steps(ldef: dict) -> list[dict]:
    steps = ldef.get("steps")
    return [st for st in steps if isinstance(st, dict)] if isinstance(steps, list) else []


def _repo(spec: dict, step: dict) -> str:
    return str(with_default_repo(spec, step).get("repo") or "").strip()


def _pr_label_sets(spec: dict, ldef: dict, repo: str) -> list[frozenset[str]]:
    """The labels a pull request of this loop can have, one set per way it gets into the loop.

    A loop that creates its pull request knows one set; otherwise every ``on_pr`` trigger for ``repo`` is its own case.
    Approximations: a loop with neither (e.g. started by ``cron``) counts as having no labels, label steps after the
    review count too, and removed labels are ignored."""
    effects = [e for st in _steps(ldef) for e in step_effects(st) if e.item is ItemKind.PR]
    added = frozenset(label for e in effects if e.op in (EffectOp.CREATE, EffectOp.LABEL) for label in e.labels)
    if any(e.op is EffectOp.CREATE for e in effects):
        return [added]
    triggers = consumers_of("", ldef, str(spec.get("github") or ""))
    return [c.labels | added for c in triggers if c.item is ItemKind.PR and c.repo == repo.lower()] or [added]


def _escalation_starts(spec: dict, repo: str, labels: frozenset[str], escalation: str) -> bool:
    """Whether an escalation loop for ``repo`` starts for an open pull request with ``labels``.

    Its trigger must wait for the ``escalation`` label itself: with ``reconcile: head`` a loop runs once per head, so a
    trigger without that label already ran when the pull request was opened and does not start again when the label
    arrives. This is stricter than needed for other ``reconcile`` modes, which is acceptable for a warning."""
    for name, ldef in _loops(spec).items():
        waits_for = {
            str(st.get("label") or config.HUMAN_LABEL)
            for st in _steps(ldef)
            if st.get("type") == "escalation" and _repo(spec, st).lower() == repo.lower()
        }
        if escalation not in waits_for:
            continue
        for c in consumers_of(name, ldef, str(spec.get("github") or "")):
            if (
                c.item is ItemKind.PR
                and c.repo == repo.lower()
                and c.accepts_state(ItemState.OPEN)
                and escalation in c.labels
                and c.labels <= labels
                and not c.exclude & labels
            ):
                return True
    return False


def fix_escalation_warnings(spec: dict) -> list[str]:
    """``pr_review`` steps with ``escalate_on_fix_failure`` whose escalation comment no escalation loop would turn into a
    ``human_input`` request. The message says what the loop must look like (warning only, never an error)."""
    found: list[str] = []
    for lname, ldef in _loops(spec).items():
        for where, st in _walk_steps(ldef.get("steps"), f"loop {lname} step"):
            if st.get("type") != "pr_review" or st.get("escalate_on_fix_failure") is not True:
                continue
            repo = _repo(spec, st)
            escalation = escalation_label(spec, repo)
            for pr_labels in _pr_label_sets(spec, ldef, repo):
                labels = pr_labels | {escalation}
                if not _escalation_starts(spec, repo, labels, escalation):
                    found.append(
                        t(
                            "specs.escalate_on_fix_failure_needs_escalation",
                            where=where,
                            repo=repo,
                            labels=", ".join(f"'{label}'" for label in sorted(labels)),
                            escalation=escalation,
                        )
                    )
    return found
