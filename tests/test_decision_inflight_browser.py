# ruff: noqa: F811  (fixtures imported from the other browser test modules)
"""Browser tests: a decision being sent is shown and sent once (issue #377).

While a decision's POST runs, every response control of that request (or run) is disabled and the clicked one is busy
(``aria-busy``, a label saying what happens: "Pushing …" for a git_push approval); a second click sends nothing, even
when a re-render (``refresh()``) rebuilt the controls or one was re-enabled. On success the decided state follows as
before; on an error the controls come back and the error is shown.

The POSTs are held with a Playwright route until the test releases them (continue, or a 500).
"""

from __future__ import annotations

import re

import pytest
from helpers import stored_run
from test_inbox_browser import stub_kind, two_projects  # noqa: F401
from test_inbox_human_input_browser import question  # noqa: F401
from test_inbox_step_run_browser import PROJECT, _wait_for_run, gated  # noqa: F401
from test_ui_browser import RUN_ID_APPROVAL, fabrikant_home, fabrikant_url, page  # noqa: F401

from fabrikant.decisions import service, store
from fabrikant.decisions.model import Actor
from fabrikant.runmodel import DecisionStatus

pytestmark = pytest.mark.browser

ERROR = "push failed: remote hung up"


class Held:
    """POSTs matching ``pattern``, held until the test releases them."""

    def __init__(self, page, pattern: str) -> None:
        self.routes: list = []
        page.route(pattern, self._hold)

    def _hold(self, route) -> None:
        if route.request.method == "POST":
            self.routes.append(route)
        else:
            route.continue_()

    def release(self) -> None:
        self.routes[0].continue_()

    def fail(self) -> None:
        self.routes[0].fulfill(status=500, json={"error": ERROR})


def _accept_dialogs(page) -> list[str]:
    dialogs: list[str] = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.accept()))
    return dialogs


def _controls(page, scope: str) -> list[dict]:
    return page.eval_on_selector_all(
        f"{scope} button[data-decision]",
        "els => els.map((b) => ({act: b.dataset.act, choice: b.dataset.choice || '', disabled: b.disabled,"
        " busy: b.getAttribute('aria-busy'), text: b.textContent.trim()}))",
    )


def _wait_busy(page, selector: str) -> None:
    page.wait_for_function(f"document.querySelector({selector!r})?.getAttribute('aria-busy') === 'true'")


def _assert_busy(page, scope: str, act: str, label_key: str, choice: str = "") -> None:
    controls = _controls(page, scope)
    assert controls and all(c["disabled"] for c in controls), controls
    busy = [c for c in controls if c["busy"] == "true"]
    assert [(c["act"], c["choice"]) for c in busy] == [(act, choice)], controls
    assert busy[0]["text"] == page.evaluate(f"t({label_key!r})")


def _assert_idle(page, scope: str) -> None:
    controls = _controls(page, scope)
    assert controls and not any(c["disabled"] or c["busy"] for c in controls), controls


def _click_again_by_force(page, selector: str) -> None:
    """A control re-enabled behind the guard's back (as a stale render could) is clicked: nothing may be sent."""
    page.evaluate(f"(() => {{ const b = document.querySelector({selector!r}); b.disabled = false; b.click(); }})()")
    page.wait_for_timeout(300)


def test_a_failed_project_overview_is_not_requested_in_a_loop(page, fabrikant_url, two_projects):
    """Issue #642: the location line of a request says why it is empty, and one page view sends few requests."""
    sent = []

    def fail(route):
        sent.append(route.request.url)
        route.fulfill(status=404, json={"error": "boom"})

    page.route(re.compile(r"/api/projects/[^/?]+$"), fail)
    page.goto(f"{fabrikant_url}/#/requests/{two_projects.id}")
    page.wait_for_function("document.querySelector('#inbox .projectsummary')?.textContent.includes('boom')")
    page.wait_for_timeout(500)
    assert 1 <= len(sent) <= 3, len(sent)


def test_a_git_push_approval_is_sent_once_and_busy_until_it_is_decided(page, fabrikant_url, two_projects, stub_kind):
    held = Held(page, "**/api/decision-requests/*/respond")
    dialogs = _accept_dialogs(page)
    page.goto(f"{fabrikant_url}/#/requests/{two_projects.id}")
    approve = "#inbox [data-act=dr-approve]"
    page.wait_for_selector(approve)

    page.dblclick(approve)
    _wait_busy(page, approve)
    page.wait_for_timeout(300)
    assert len(held.routes) == 1 and len(dialogs) == 1
    _assert_busy(page, "#inbox", "dr-approve", "decision.pushing")

    page.evaluate("refresh(); renderInboxDetail()")  # the 5 s refresh re-renders the page during the request
    page.wait_for_timeout(300)
    _assert_busy(page, "#inbox", "dr-approve", "decision.pushing")
    _click_again_by_force(page, approve)
    assert len(held.routes) == 1 and len(dialogs) == 1

    held.release()
    page.wait_for_selector("#inbox .drdecision .drresult")
    assert stub_kind == [two_projects.id]
    assert page.locator("#inbox [data-act=dr-approve], #inbox [aria-busy]").count() == 0


def test_a_failed_response_re_enables_the_controls_and_shows_the_error(page, fabrikant_url, two_projects, stub_kind):
    held = Held(page, "**/api/decision-requests/*/respond")
    _accept_dialogs(page)
    page.goto(f"{fabrikant_url}/#/requests/{two_projects.id}")
    approve = "#inbox [data-act=dr-approve]"
    page.wait_for_selector(approve)
    page.click(approve)
    _wait_busy(page, approve)

    held.fail()
    page.wait_for_function(f"document.querySelector('#inbox .proposal-err').textContent.includes({ERROR!r})")
    _assert_idle(page, "#inbox")
    assert page.inner_text(approve) == page.evaluate("t('history.approve')")
    assert stub_kind == [] and store.decision_store().require(two_projects.id).status is DecisionStatus.PENDING


def test_a_choice_disables_every_answer_control_and_only_it_is_busy(page, fabrikant_url, question):
    held = Held(page, "**/api/decision-requests/*/respond")
    _accept_dialogs(page)
    page.goto(f"{fabrikant_url}/#/requests/{question.id}")
    choice = "#inbox [data-act=dr-choice][data-choice=staging]"
    page.wait_for_selector(choice)
    page.click(choice)
    _wait_busy(page, choice)
    _assert_busy(page, "#inbox", "dr-choice", "decision.sending", choice="staging")
    assert len(_controls(page, "#inbox")) == 4  # two choices, send, give up

    held.release()
    page.wait_for_selector("#inbox .drdecision .dranswer")
    assert store.decision_store().require(question.id).response == "staging"


def test_a_run_gate_approval_is_sent_once_and_busy(page, fabrikant_url):
    held = Held(page, "**/api/approve")
    dialogs = _accept_dialogs(page)
    page.goto(f"{fabrikant_url}/#/requests/run:{RUN_ID_APPROVAL}?project=uitest")
    approve = "#inbox [data-act=inbox-approve]"
    page.wait_for_selector(approve)

    page.dblclick(approve)
    _wait_busy(page, approve)
    page.wait_for_timeout(300)
    assert len(held.routes) == 1 and len(dialogs) == 1
    _assert_busy(page, "#inbox", "inbox-approve", "decision.sending")
    page.evaluate("refresh(); renderInboxDetail()")
    page.wait_for_timeout(300)
    _assert_busy(page, "#inbox", "inbox-approve", "decision.sending")
    _click_again_by_force(page, approve)
    assert len(held.routes) == 1 and len(dialogs) == 1

    held.release()
    page.wait_for_selector("#inbox .inboxfilters")  # decided: back to the list, as before
    page.wait_for_function(f"!document.querySelector(\"#inbox .inboxrow[data-id='run:{RUN_ID_APPROVAL}']\")")


def test_a_failed_run_gate_decision_re_enables_its_controls(page, fabrikant_url):
    held = Held(page, "**/api/approve")
    _accept_dialogs(page)
    page.goto(f"{fabrikant_url}/#/requests/run:{RUN_ID_APPROVAL}?project=uitest")
    approve = "#inbox [data-act=inbox-approve]"
    page.wait_for_selector(approve)
    page.click(approve)
    _wait_busy(page, approve)

    held.fail()
    page.wait_for_function(f"document.querySelector('#inbox .proposal-err').textContent.includes({ERROR!r})")
    _assert_idle(page, "#inbox")
    assert page.evaluate("location.hash").startswith(f"#/requests/run:{RUN_ID_APPROVAL}")
    assert stored_run(RUN_ID_APPROVAL, "uitest")["status"] == "needs_approval"


def _open_resume_in_modal(page, fabrikant_url, gated) -> str:
    rec, request_id = gated
    service.respond(request_id, "approve", None, actor=Actor.human("ann", "operator"))  # no waker: the wake is lost
    page.goto(fabrikant_url)
    page.wait_for_selector("#projects .project")
    page.evaluate(f"openRun('{rec['id']}', '{PROJECT}')")
    page.wait_for_selector("#runactions button[data-act=run-resume]")
    return rec["id"]


def test_resume_in_the_run_modal_is_sent_once_and_busy(page, fabrikant_url, gated):
    held = Held(page, "**/api/approve")
    run_id = _open_resume_in_modal(page, fabrikant_url, gated)
    resume = "#runactions [data-act=run-resume]"

    page.dblclick(resume)
    _wait_busy(page, resume)
    page.wait_for_timeout(300)
    assert len(held.routes) == 1
    _assert_busy(page, "#runactions", "run-resume", "decision.sending")
    page.evaluate("renderRunActions(runPanelRec.status)")  # the modal's live update re-renders its actions
    _assert_busy(page, "#runactions", "run-resume", "decision.sending")
    _click_again_by_force(page, resume)
    assert len(held.routes) == 1

    held.release()
    _wait_for_run(run_id, "pass")
    page.wait_for_function("!document.querySelector('#runactions [aria-busy]')")


def test_a_failed_resume_in_the_run_modal_re_enables_it_and_shows_the_error(page, fabrikant_url, gated):
    held = Held(page, "**/api/approve")
    run_id = _open_resume_in_modal(page, fabrikant_url, gated)
    resume = "#runactions [data-act=run-resume]"
    dialogs = _accept_dialogs(page)
    page.click(resume)
    _wait_busy(page, resume)

    held.fail()
    page.wait_for_function(f"document.querySelector({resume!r})?.getAttribute('aria-busy') === null")
    page.wait_for_timeout(200)
    assert any(ERROR in d for d in dialogs), dialogs
    _assert_idle(page, "#runactions")
    assert page.inner_text(resume) == page.evaluate("t('run.resume')")
    assert stored_run(run_id, PROJECT)["status"] == "needs_approval"
