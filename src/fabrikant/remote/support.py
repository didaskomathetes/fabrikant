"""What a remote run cannot do yet: refused before dispatch instead of failing half-way (ADR 0073)."""

from __future__ import annotations

from .. import connections
from ..context import tier_policy
from ..i18n import t
from ..launcher.request import RunRequest
from .branches import loop_branches

# Step types that pause for a human, or need state that only the server has.
UNSUPPORTED_STEP_TYPES = ("human_gate", "escalation", "state", "alert_route")


def _approval_reasons(loop: dict) -> list[str]:
    gated = any(s.get("approval") or s.get("approval_when") for s in loop["steps"])
    if gated or tier_policy(loop.get("tier"))["requires_approval"]:
        return [t("remote.support.approval")]
    return []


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
    if request.resume_id:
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
    return reasons + _approval_reasons(loop) + _connection_reasons(loop)
