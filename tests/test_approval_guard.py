"""Guards for irreversible approvals and contradicting notes (#661)."""

from __future__ import annotations

import pytest

from fabrikant import approval_guard
from fabrikant.decisions import step_run
from fabrikant.decisions.model import RequestInvalid

REJECTING_NOTES = [
    "Rejected: Fix the reviewer's code quality issues before we merge.",
    "please reject this",
    "Rejects this",
    "don't merge yet",
    "don’t merge",
    "Do not merge",
    "do not approve",
    "should not be merged",
    "abgelehnt",
    "Bitte nicht mergen",
    "nicht gemergt",
    "nicht freigeben",
    "nicht freigegeben",
    "nicht genehmigt",
    "can't merge",
    "cannot be merged",
    "never merge",
    "Ich lehne das ab",
    "Ablehnung wegen offener Fragen",
]
NEUTRAL_NOTES = ["", None, "looks good", "ship it", "merge after checks", "Ich lehne mich zurück. Ab dafür"]


@pytest.mark.parametrize("note", REJECTING_NOTES)
def test_sounds_like_rejection_matches_en_and_de(note):
    assert approval_guard.sounds_like_rejection(note)


@pytest.mark.parametrize("note", NEUTRAL_NOTES)
def test_sounds_like_rejection_ignores_neutral_notes(note):
    assert not approval_guard.sounds_like_rejection(note)


def test_irreversible_helpers_read_step_marker_action_and_head():
    merge = {"step": "pr_merge", "head_sha": "a" * 40, "merge_action": "Merge PR #7 into main (squash)"}
    assert approval_guard.is_irreversible(merge)
    assert approval_guard.is_irreversible({"irreversible": True})
    assert not approval_guard.is_irreversible({"step": "apply"})
    assert not approval_guard.is_irreversible(None)
    assert approval_guard.action_text(merge) == "Merge PR #7 into main (squash)"
    assert approval_guard.action_text({"what": "deploy"}) == "deploy"
    assert approval_guard.action_text({"step": "apply"}) == "apply"
    assert approval_guard.action_text(None) == ""
    assert approval_guard.head_sha(merge) == "a" * 40
    assert approval_guard.head_sha({}) == ""


def _subject(**extra):
    return {"run_id": "r1", "loop": "l", "step": "merge", "gate": "approval", **extra}


def test_step_run_accepts_and_normalizes_irreversible_and_merge_action():
    stored = step_run.StepRun().validate(
        _subject(irreversible=True, merge_action="Merge PR #7 into main (squash)"), project="p", run_id="r1"
    )
    assert stored["irreversible"] is True
    assert stored["merge_action"] == "Merge PR #7 into main (squash)"
    assert "irreversible" not in step_run.StepRun().validate(_subject(irreversible=False), project="p", run_id="r1")
    assert "irreversible" not in step_run.StepRun().validate(_subject(), project="p", run_id="r1")


def test_step_run_refuses_a_non_boolean_irreversible_marker():
    with pytest.raises(RequestInvalid, match="irreversible"):
        step_run.StepRun().validate(_subject(irreversible="yes"), project="p", run_id="r1")
