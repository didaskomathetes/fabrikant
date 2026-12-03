"""What a remote run cannot do yet: refused before dispatch instead of failing half-way (ADR 0073).

Approval gates are supported since ADR 0073 §6 is implemented (#302): the pod runs the
`human_gate` step, delivers a `needs_approval` record with its worktree bundle, and an
approval dispatches a resume job whose input carries that bundle. Still unsupported: step
types that need server-side state (escalation, state, alert_route), and resumes whose input
does not carry the delivered bundle (the server-restart attach path)."""

from __future__ import annotations

from .. import connections
from ..i18n import t
from ..launcher.request import RunRequest
from .branches import loop_branches

# Step types that need state that only the server has. `human_gate` and the approval
# mechanisms (approval/approval_when/tier) are supported: the gate parks the run
# (needs_approval + worktree bundle) and an approval resumes it from the bundle.
UNSUPPORTED_STEP_TYPES = ("escalation", "state", "alert_route")


def _connection_reasons(loop: dict) -> list[str]:
    agent_steps = [s for s in loop["steps"] if s.get("type") in connections.AGENT_STEP_TYPES]
    if any(s.get("connection") for s in agent_steps):
        return [t("remote.support.named_connection")]
    if agent_steps and connections.default_connection(connections.ConnectionKind.AGENT, with_secret=False):
        return [t("remote.support.default_connection")]
    return []


def _branch_reasons(spec: dict, loop_name: str, request: RunRequest) -> list[str]:
    """The pod only has the branches shipped with the input: their names must be known at the start."""
    if not spec.get("repo"):
        return []
    return [
        t("remote.support.branch", step=b.step, variables=", ".join(b.variables))
        for b in loop_branches(spec, loop_name, request).unresolved
    ]


def unsupported_reasons(spec: dict, loop_name: str, request: RunRequest) -> list[str]:
    """Why this run cannot execute remotely; empty if it can."""
    if request.resume_id and not request.resume_bundle:
        # A resume without the delivered worktree bundle would start from the branch base
        # and lose the parked run's work. (Attached/recovered requests carry no bundle.)
        return [t("remote.support.resume")]
    loop = spec["loops"][loop_name]
    reasons = [
        t("remote.support.step_type", step=s.get("name", ""), type=s["type"])
        for s in loop["steps"]
        if s.get("type") in UNSUPPORTED_STEP_TYPES
    ]
    if spec.get("relay"):
        reasons.append(t("remote.support.relay"))
    reasons += _branch_reasons(spec, loop_name, request)
    return reasons + _connection_reasons(loop)
