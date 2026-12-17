# ruff: noqa: F811  (fixtures imported from test_ui_browser)
"""Browser tests: the run modal's Cancel button (ADR 0098, #166).

Clicking Cancel asks for confirmation (``run.cancelConfirm``) and posts ``/api/run/<id>/cancel``;
the waiting run is booked ``canceled`` and the modal re-renders with the canceled badge and no
cancel button.
"""

from __future__ import annotations

import pytest
from helpers import stored_run
from test_ui_browser import (  # noqa: F401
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
