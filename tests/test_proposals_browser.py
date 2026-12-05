# ruff: noqa: F811  (fixtures imported from test_ui_browser)
"""Browser tests: spec-proposal badge, diff in the approvals inbox, apply/reject (ADR 0066)."""

from __future__ import annotations

import pytest
from test_ui_browser import fabrikant_home, fabrikant_url, page  # noqa: F401

from fabrikant import spec_proposals as sp
from fabrikant import specs

pytestmark = pytest.mark.browser

NEW_LOOP = {"steps": [{"type": "shell", "cmd": "echo hi", "env": {"API_TOKEN": "s3cret-value"}}]}


def _propose(fabrikant_home, patch):
    path = fabrikant_home / "projects" / "uitest.fabrikant.yaml"
    return sp.propose("uitest", patch, specs.spec_hash(path), "mcp")


def _open_detail(page):
    """Badge → approvals inbox filtered by project and kind → the proposal's detail page."""
    page.evaluate("refresh()")
    page.wait_for_selector("#projects .propbadge")
    page.click("#projects .propbadge")
    page.wait_for_selector("#inbox .inboxrow")
    assert page.eval_on_selector("#inbox-kind", "el => el.value") == "spec_proposal"
    page.click("#inbox .inboxrow")
    page.wait_for_selector("#inbox .inboxdetail .propmeta")


def _wait_back_in_list(page):
    page.wait_for_selector("#inbox .inboxfilters")
    page.wait_for_function("document.querySelector('#projects .propbadge') === null")
    assert page.locator("#inbox .inboxrow").count() == 0


def test_proposal_badge_opens_inbox_diff(page, fabrikant_home):
    _propose(fabrikant_home, {"loops": {"newloop": NEW_LOOP, "lint": {"description": "changed"}}})
    _open_detail(page)
    assert "1 Loop(s) hinzugefügt, 1 geändert, 0 entfernt" in page.inner_text("#inbox .inboxdetail .propsummary")
    assert page.locator("#inbox .inboxdetail .proploop").count() == 2
    page.click("#inbox .inboxdetail .proploop:has-text('lint') summary")
    assert page.locator("#inbox .inboxdetail .propdiff .add").count() >= 1
    assert page.locator("#inbox .inboxdetail .propdiff .del").count() >= 1
    assert "s3cret-value" not in page.inner_text("#inbox .inboxdetail")


def test_apply_from_inbox_updates_spec_and_badge(page, fabrikant_home):
    pr = _propose(fabrikant_home, {"loops": {"newloop": NEW_LOOP}})
    _open_detail(page)
    page.once("dialog", lambda d: d.accept())
    page.click("[data-act=prop-apply]")
    _wait_back_in_list(page)
    assert sp.get_proposal(pr.id).status is sp.ProposalStatus.APPLIED


def test_stale_proposal_disables_apply_and_reject_works(page, fabrikant_home):
    pr = _propose(fabrikant_home, {"loops": {"newloop": NEW_LOOP}})
    specs.save_spec("uitest", specs.SpecUpdate(project_fields={"description": "moved"}))
    _open_detail(page)
    assert page.locator(".proposal-warn").count() == 1
    assert page.is_disabled("[data-act=prop-apply]")
    page.once("dialog", lambda d: d.accept())
    page.click("[data-act=prop-reject]")
    _wait_back_in_list(page)
    assert sp.get_proposal(pr.id).status is sp.ProposalStatus.REJECTED
