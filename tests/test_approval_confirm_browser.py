# ruff: noqa: F811  (fixtures imported from test_ui_browser)
"""Browser tests: irreversible approvals ask for confirmation and contradicting notes warn (#661)."""

from __future__ import annotations

import pytest
from test_approval_guard import NEUTRAL_NOTES, REJECTING_NOTES
from test_ui_browser import fabrikant_home, fabrikant_url, page  # noqa: F401

from fabrikant.decisions import model, step_run, store
from fabrikant.decisions.model import DecisionRequest
from fabrikant.runmodel import DecisionStatus

pytestmark = pytest.mark.browser

PROJECT = "uitest"
HEAD = "a" * 40
ACTION = "Merge PR #640 into main (squash)"


@pytest.fixture(autouse=True)
def _stub_stale(monkeypatch):
    monkeypatch.setattr(step_run.StepRun, "stale_reason", lambda self, req: "")


def _make(*, step: str = "merge", irreversible: bool = True) -> str:
    subject = {
        "run_id": "20260103T000000Z-approve",
        "loop": "develop",
        "step": step,
        "step_index": 4,
        "gate": "approval",
        "head_sha": HEAD,
    }
    if irreversible:
        subject.update({"irreversible": True, "merge_action": ACTION})
    stored = step_run.StepRun().validate(subject, project=PROJECT, run_id="20260103T000000Z-approve")
    req = DecisionRequest(
        id=model.new_request_id(),
        kind="step_run",
        source="run:20260103T000000Z-approve",
        subject=stored,
        requested_by="run:20260103T000000Z-approve",
        requested_at="2026-01-03T00:00:00.000000Z",
        project=PROJECT,
        run_id="20260103T000000Z-approve",
    )
    return store.decision_store().insert(req).id


def _goto(page, fabrikant_url, request_id):
    page.goto(f"{fabrikant_url}/#/requests/{request_id}")
    page.wait_for_selector("#inbox .drrespond")


def test_merge_approval_confirms_naming_action_and_head_and_enter_does_not_submit(page, fabrikant_url):
    request_id = _make()
    _goto(page, fabrikant_url, request_id)

    buttons = page.locator("#inbox .drrespond .propactions button")
    assert buttons.count() == 2
    assert buttons.nth(0).get_attribute("data-act") == "dr-reject"
    assert buttons.nth(1).get_attribute("data-act") == "dr-approve"
    assert "decision-reject" in buttons.nth(0).get_attribute("class")
    assert "decision-approve" in buttons.nth(1).get_attribute("class")
    assert page.evaluate("document.activeElement?.dataset?.act") != "dr-approve"
    assert (
        page.eval_on_selector(
            "#inbox .drrespond .propactions",
            "el => getComputedStyle(el).columnGap",
        )
        == "16px"
    )
    assert page.evaluate(
        """() => getComputedStyle(document.querySelector('#inbox [data-act=dr-approve]')).backgroundColor
                 !== getComputedStyle(document.querySelector('#inbox [data-act=dr-reject]')).backgroundColor"""
    )

    dialogs: list[str] = []
    accept = {"value": False}
    page.on("dialog", lambda d: (dialogs.append(d.message), d.accept() if accept["value"] else d.dismiss()))
    page.fill("#dr-note", "looks good")
    page.press("#dr-note", "Enter")
    page.wait_for_timeout(200)
    assert dialogs == [] and store.decision_store().require(request_id).status is DecisionStatus.PENDING

    page.click("#inbox [data-act=dr-approve]")
    page.wait_for_timeout(200)
    assert len(dialogs) == 1
    assert ACTION in dialogs[0] and HEAD in dialogs[0]
    assert store.decision_store().require(request_id).status is DecisionStatus.PENDING

    accept["value"] = True
    page.click("#inbox [data-act=dr-approve]")
    page.wait_for_selector("#inbox .drdecision")
    assert store.decision_store().require(request_id).status is DecisionStatus.APPLIED


def test_approval_note_that_sounds_like_a_rejection_warns_first(page, fabrikant_url):
    request_id = _make(step="apply", irreversible=False)
    _goto(page, fabrikant_url, request_id)
    dialogs: list[str] = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss() if len(dialogs) == 1 else d.accept()))
    page.fill("#dr-note", "Rejected: Fix the reviewer's code quality issues before we merge.")
    page.click("#inbox [data-act=dr-approve]")
    page.wait_for_timeout(250)
    assert dialogs == [page.evaluate("t('inbox.noteSoundsRejection')")]
    assert store.decision_store().require(request_id).status is DecisionStatus.PENDING

    page.click("#inbox [data-act=dr-approve]")
    page.wait_for_selector("#inbox .drdecision")
    assert len(dialogs) == 3 and dialogs[1] == dialogs[0]
    assert store.decision_store().require(request_id).status is DecisionStatus.APPLIED
    assert page.evaluate("i18n.catalogs.de['inbox.noteSoundsRejection']") != page.evaluate(
        "i18n.catalogs.en['inbox.noteSoundsRejection']"
    )


def test_the_page_matches_the_same_notes_as_the_cli(page, fabrikant_url):
    page.goto(fabrikant_url)
    match = "notes => notes.map(n => soundsLikeRejection(n))"
    assert page.evaluate(match, REJECTING_NOTES) == [True] * len(REJECTING_NOTES)
    assert page.evaluate(match, NEUTRAL_NOTES) == [False] * len(NEUTRAL_NOTES)
