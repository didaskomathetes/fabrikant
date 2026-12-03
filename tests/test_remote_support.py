"""Remote run refusals: approval gates and gate resumption are supported (ADR 0073 §6, #302)."""

from __future__ import annotations

from fabrikant.launcher import RunRequest
from fabrikant.remote.support import unsupported_reasons


def _spec(*steps: dict, **loop_extra) -> dict:
    return {"loops": {"build": {"steps": list(steps), **loop_extra}}}


def test_human_gate_and_approval_loops_are_supported():
    spec = _spec({"name": "gate", "type": "human_gate"}, {"name": "ship", "type": "shell", "approval": True}, tier=2)
    assert unsupported_reasons(spec, "build", RunRequest("demo", "build")) == []


def test_a_resume_with_the_delivered_bundle_is_not_refused():
    """The approve dispatch carries the parked run's worktree bundle (#302)."""
    reasons = unsupported_reasons(
        _spec({"name": "gate", "type": "human_gate"}),
        "build",
        RunRequest("demo", "build", resume_id="r-1", resume_bundle=True),
    )
    assert reasons == []


def test_a_resume_without_a_bundle_is_still_refused():
    """Attached/recovered requests carry no bundle: resuming would lose the parked work."""
    reasons = unsupported_reasons(
        _spec({"name": "gate", "type": "human_gate"}), "build", RunRequest("demo", "build", resume_id="r-1")
    )
    assert len(reasons) == 1


def test_state_and_escalation_stay_unsupported():
    reasons = unsupported_reasons(
        _spec({"name": "s", "type": "state"}, {"name": "e", "type": "escalation"}), "build", RunRequest("demo", "build")
    )
    assert len(reasons) == 2
    assert any("s" in r and "state" in r for r in reasons)
    assert any("e" in r and "escalation" in r for r in reasons)
