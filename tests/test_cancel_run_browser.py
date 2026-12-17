# ruff: noqa: F811  (fixtures imported from test_ui_browser)
"""Browser tests: the run modal's Cancel button (ADR 0098, #166).

Clicking Cancel asks for confirmation (``run.cancelConfirm``) and posts ``/api/run/<id>/cancel``;
a waiting run is booked ``canceled`` (and the modal re-renders with the canceled badge and no
cancel button), a running run records only the request, and a finished run offers no Cancel.
"""

from __future__ import annotations

import pytest
from helpers import put_run, stored_run
from test_ui_browser import (  # noqa: F401
    RUN_ID,
    RUN_ID_APPROVAL,
    _open_run,
    _select_project,
    fabrikant_home,
    fabrikant_url,
    page,
)

pytestmark = pytest.mark.browser


def test_cancel_button_asks_and_cancels_the_waiting_run(page):
    """A waiting run's modal offers Cancel; confirmation accepts, posts the cancel and shows canceled."""
    dialogs: list[str] = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.accept()))
    _select_project(page)
    _open_run(page, RUN_ID_APPROVAL)
    cancel = page.locator("#runactions button[data-act=run-cancel]")
    cancel.wait_for()
    assert cancel.inner_text() == page.evaluate("t('run.cancel')")

    cancel.click()
    page.wait_for_function("document.querySelector('#runstatus').dataset.status === 'canceled'")
    expected = page.evaluate("(id) => t('run.cancelConfirm', {runId: id})", RUN_ID_APPROVAL)
    assert dialogs == [expected]
    assert page.locator("#runactions button[data-act=run-cancel]").count() == 0
    stored = stored_run(RUN_ID_APPROVAL, "uitest")
    assert stored["status"] == "canceled" and stored["cancel_requested_at"]


def test_cancel_button_asks_and_records_a_request_on_a_running_run(page):
    """A running run's modal offers Cancel; confirmation accepts and records only the cancel request."""
    rid = "20260105T000000Z-uitest-running-cancel"
    put_run("uitest", {"id": rid, "project": "uitest", "loop": "lint", "status": "running", "steps": []})
    dialogs: list[str] = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.accept()))
    _select_project(page)
    _open_run(page, rid)
    cancel = page.locator("#runactions button[data-act=run-cancel]")
    cancel.wait_for()
    assert cancel.inner_text() == page.evaluate("t('run.cancel')")

    with page.expect_response(
        lambda r: r.url.endswith(f"/api/run/{rid}/cancel") and r.request.method == "POST"
    ) as response:
        cancel.click()
    assert response.value.status == 200
    expected = page.evaluate("(id) => t('run.cancelConfirm', {runId: id})", rid)
    assert dialogs == [expected]
    stored = stored_run(rid, "uitest")
    assert stored["status"] == "running" and stored["cancel_requested_at"]


def test_finished_run_offers_no_cancel_button(page):
    """A finished run's modal offers no Cancel action."""
    _select_project(page)
    _open_run(page, RUN_ID)
    page.wait_for_selector("#runpanel:not(.hidden) #runstatus[data-status='pass']")
    assert page.locator("#runactions a, #runactions button").count() == 0
