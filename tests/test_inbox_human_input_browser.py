# ruff: noqa: F811  (fixtures imported from test_ui_browser)
"""Browser tests: answering a ``human_input`` request in the approvals inbox (ADR 0078, "Stage 2: ``human_input``").

The question, why it is asked, the options and the links; choices as buttons, a free-text answer (the text "Reject"
too), a note, give up (an explicit action, with a note); the decided request shows the answer and the kind's status
label ("answered", "given up"); the history filter finds it; agent-made text stays text.
Requests are stored directly (validated by the kind); the stale check, which asks the code host, is stubbed.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from test_ui_browser import fabrikant_home, fabrikant_url, page  # noqa: F401

from fabrikant import auth, config
from fabrikant.decisions import human_input, model, store
from fabrikant.decisions.model import DecisionRequest
from fabrikant.runmodel import DecisionStatus

pytestmark = pytest.mark.browser

XSS = "<img src=x onerror=window.__pwned=1>"
S = DecisionStatus


@pytest.fixture
def question(fabrikant_home, monkeypatch) -> DecisionRequest:
    monkeypatch.setenv("FABRIKANT_LANG", "en")  # server texts (the effect's result); UI labels are checked via t()
    monkeypatch.setattr(human_input.HumanInput, "stale_reason", lambda self, req: "")
    monkeypatch.setattr(human_input, "project_repos", lambda project: {"o/r"})  # the project's repository
    subject = human_input.HumanInput().validate(
        {
            "question": "Which environment should the fix be verified against?",
            "why": f"done: tests / open: staging access {XSS}",
            "what": "pick one, or answer in your own words",
            "kind": "blocked",
            "item": {"type": "pr", "number": 7, "url": "https://host.example/o/r/pull/7", "title": f"Fix {XSS}"},
            "repo": "o/r",
            "links": ["https://host.example/o/r/pull/7#issuecomment-3"],
            "choices": ["staging", f"fixture {XSS}"],
        },
        project="uitest",
    )
    req = DecisionRequest(
        id=model.new_request_id(),
        kind="human_input",
        source="run:20260103T000000Z-escalation",
        subject=subject,
        requested_by="run:20260103T000000Z-escalation",
        requested_at="2026-01-03T00:00:00.000000Z",
        project="uitest",
        blocks=False,  # no run waits in this test: nothing to wake
    )
    return store.decision_store().insert(req)


def _goto(page, fabrikant_url, req: DecisionRequest) -> None:
    page.goto(f"{fabrikant_url}/#/requests/{req.id}")
    page.wait_for_selector("#inbox .hiquestion")


def test_the_question_page_shows_question_why_options_links_and_answer_controls(page, fabrikant_url, question):
    _goto(page, fabrikant_url, question)
    text = page.inner_text("#inbox .hiquestion")
    assert "Which environment should the fix be verified against?" in text
    assert "staging access" in text and "pick one, or answer in your own words" in text
    assert page.get_attribute("#inbox .hiquestion a[href$='#issuecomment-3']", "rel") == "noopener noreferrer"
    assert page.locator("#inbox [data-act=dr-choice]").all_inner_texts() == ["staging", f"fixture {XSS}"]
    assert page.locator("#inbox #dr-answer, #inbox #dr-note, #inbox [data-act=dr-answer]").count() == 3
    assert page.inner_text("#inbox [data-act=dr-reject]") == page.evaluate("t('inbox.giveUp')")
    assert page.locator("#inbox [data-act=dr-approve]").count() == 0  # a question is not approved


def test_a_choice_button_answers(page, fabrikant_url, question):
    _goto(page, fabrikant_url, question)
    page.fill("#dr-note", "staging has the fixture data")
    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=dr-choice][data-choice=staging]")
    page.wait_for_selector("#inbox .drdecision .dranswer")
    done = store.decision_store().require(question.id)
    assert (done.status, done.response, done.note) == (S.APPLIED, "staging", "staging has the fixture data")
    assert page.inner_text("#inbox .drdecision .dranswer") == "staging"
    assert page.locator("#inbox [data-act=dr-choice], #inbox #dr-answer").count() == 0
    answered = page.evaluate("t('inbox.status.human_input.applied')")
    assert answered != page.evaluate("t('inbox.status.applied')")  # the kind's own label
    assert answered in page.inner_text("#inbox .drdecision")


def test_a_free_text_answer_needs_text(page, fabrikant_url, question):
    _goto(page, fabrikant_url, question)
    page.click("#inbox [data-act=dr-answer]")
    page.wait_for_function("document.querySelector('#inbox .proposal-err').textContent.trim() !== ''")
    assert store.decision_store().require(question.id).status is S.PENDING
    page.fill("#dr-answer", "Use the fixture shop; staging is down this week.")
    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=dr-answer]")
    page.wait_for_selector("#inbox .drdecision .dranswer")
    done = store.decision_store().require(question.id)
    assert done.status is S.APPLIED and done.response == "Use the fixture shop; staging is down this week."
    assert "answered with a text" in page.inner_text("#inbox .drdecision")


def test_the_text_reject_is_an_answer_not_a_give_up(page, fabrikant_url, question):
    _goto(page, fabrikant_url, question)
    page.fill("#dr-answer", "Reject")
    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=dr-answer]")
    page.wait_for_selector("#inbox .drdecision .dranswer")
    done = store.decision_store().require(question.id)
    assert (done.status, done.response) == (S.APPLIED, "Reject")


def test_give_up_needs_a_note(page, fabrikant_url, question):
    _goto(page, fabrikant_url, question)
    page.click("#inbox [data-act=dr-reject]")
    page.wait_for_function("document.querySelector('#inbox .proposal-err').textContent.trim() !== ''")
    assert store.decision_store().require(question.id).status is S.PENDING
    page.fill("#dr-note", "not worth it, close the PR")
    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=dr-reject]")
    page.wait_for_selector("#inbox .drdecision")
    done = store.decision_store().require(question.id)
    assert done.status is S.REJECTED and done.note == "not worth it, close the PR"
    assert done.response == human_input.GIVE_UP  # sent as the give-up action, not as an answer text
    assert page.locator("#inbox .drdecision .dranswer").count() == 0
    assert page.evaluate("t('inbox.status.human_input.rejected')") in page.inner_text("#inbox .drdecision")


def test_the_history_filter_finds_answered_questions(page, fabrikant_url, question):
    store.decision_store().transition(  # an internal kind: pending → applied in one step
        question.id, S.APPLIED, decided_by="ann", response="staging", result="answered with a choice"
    )
    page.goto(f"{fabrikant_url}/#/requests?status=applied&kind=human_input")
    page.wait_for_selector("#inbox .inboxpast .inboxrow")
    row = page.locator("#inbox .inboxpast .inboxrow")
    assert row.count() == 1 and row.get_attribute("data-id") == question.id
    assert page.evaluate("t('inbox.kind.human_input')") in row.inner_text() and "ann" in row.inner_text()
    assert page.evaluate("t('inbox.status.human_input.applied')") in row.inner_text()
    assert page.locator("#inbox-kind option[value=human_input]").count() == 1


def test_agent_text_is_escaped(page, fabrikant_url, question):
    _goto(page, fabrikant_url, question)
    body = page.text_content("#inbox .inboxdetail")
    assert XSS in body and f"Fix {XSS}" in body
    assert page.locator("#inbox img").count() == 0 and page.evaluate("window.__pwned") is None


def test_a_viewer_sees_the_question_without_controls(fabrikant_url, question, monkeypatch):
    """A viewer reads the question but gets no answer controls (the server refuses too)."""
    from playwright.sync_api import sync_playwright

    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    auth._sessions.clear()
    auth.add_user("vera", "correct-horse-battery", auth.VIEWER)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 720})
        pg.goto(f"{fabrikant_url}/#/requests/{question.id}")
        pg.fill("#login-user", "vera")
        pg.fill("#login-pass", "correct-horse-battery")
        pg.click("#loginform button[type=submit]")
        pg.wait_for_selector("#inbox .hiquestion")
        controls = "#inbox [data-act=dr-choice], #inbox #dr-answer, #inbox #dr-note, #inbox [data-act=dr-reject]"
        assert pg.locator(controls).count() == 0
        browser.close()


def test_an_escalations_answer_form_says_the_answer_is_posted_and_the_note_is_not(page, fabrikant_url, question):
    """The answer is quoted as a comment on the escalated PR (public on a public repository); the note stays
    internal. A question that is not an escalation is not posted, so no warning."""
    _goto(page, fabrikant_url, question)
    assert page.locator("#inbox .hipublic").count() == 0
    assert page.inner_text("#inbox label[for=dr-note]") == page.evaluate("t('inbox.answerNoteLabel')")
    en = json.loads((config.WEB_DIR / "i18n" / "en.json").read_text())
    assert "stays internal" in en["inbox.answerNoteLabel"]
    assert "quoted as a comment" in en["inbox.answerPublic"] and "note stays internal" in en["inbox.answerPublic"]
    marker = {human_input.ESCALATION_CONTEXT: {"marker": "https://host.example/o/r/pull/7#c-1"}}
    escalated = store.decision_store().insert(replace(question, id=model.new_request_id(), context=marker))
    _goto(page, fabrikant_url, escalated)
    assert page.inner_text("#inbox .hipublic") == page.evaluate("t('inbox.answerPublic')")
    assert page.get_attribute("#dr-answer", "placeholder") == page.evaluate("t('inbox.answerPlaceholderPosted')")
