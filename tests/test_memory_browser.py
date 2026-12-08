# ruff: noqa: F811  (fixtures imported from test_ui_browser)
"""Browser tests: project memory in the web UI (ADR 0079 stage 1).

- the memory view (header nav): the list with its filters and a memory's page with every version, readable by every
  signed-in user; the admin's hard delete and no delete control for anyone else;
- a ``memory_change`` request in the approvals inbox: the entry as it would be stored, the diff against the current
  version, similar entries; approve stores it, reject needs a note. Agent-written text stays text.
"""

from __future__ import annotations

import pytest
from test_inbox_browser import PASSWORD
from test_ui_browser import fabrikant_home, fabrikant_url, page  # noqa: F401

from fabrikant import auth
from fabrikant.decisions import memory_change, service
from fabrikant.decisions.model import Actor
from fabrikant.memory import api as memory_api
from fabrikant.memory.store import memory_store
from fabrikant.runmodel import DecisionStatus

pytestmark = pytest.mark.browser

XSS = "<img src=x onerror=window.__pwned=1>"
AGENT = Actor.agent("mcp:4711")
ANN = Actor.human("ann", auth.OPERATOR)
CONTENT = {
    "kind": "decision",
    "title": "New endpoints use the v2 router",
    "body": "Every new endpoint goes to the v2 router module.",
    "scopes": [{"type": "paths", "value": "src/api/**"}],
    "tags": ["api"],
}


def _create(project: str | None = "uitest", **content) -> str:
    req = memory_change.propose(AGENT, op="create", project=project, memory={**CONTENT, **content}, reason="r")
    service.respond(req.id, "approve", actor=ANN)
    return req.subject["memory_id"]


def _update(memory_id: str, **content):
    cur = memory_api.detail_payload(memory_id)["memory"]
    return memory_change.propose(
        AGENT,
        op="update",
        memory_id=memory_id,
        base_version=cur["version"],
        base_hash=cur["content_hash"],
        memory=content,
        reason=f"reviewer said so {XSS}",
    )


def test_the_list_filters_and_opens_a_memory_with_its_versions(page, fabrikant_url, fabrikant_home):
    mid = _create()
    service.respond(
        _update(mid, body="Every new endpoint goes to the v2 router module. Never v1.").id, "approve", actor=ANN
    )
    _create(project=None, kind="fact", title=f"Global fact {XSS}")
    page.click("#navmemory")
    page.wait_for_selector("#memory .memorytable")
    assert page.locator("#memory .memoryrow").count() == 2
    assert f"Global fact {XSS}" in page.inner_text("#memory .memorytable")  # agent-written, shown as text
    page.select_option("#memory-project", "uitest")
    page.wait_for_function("document.querySelectorAll('#memory .memoryrow').length === 1")
    assert "v2" in page.inner_text("#memory .memoryrow") and page.url.endswith("#/memory?project=uitest")

    page.click("#memory .memoryrow")
    page.wait_for_selector("#memory .memversion")
    versions = page.locator("#memory .memversion")
    assert versions.count() == 2
    assert versions.nth(0).get_attribute("data-version") == "2" and versions.nth(0).get_attribute("open") is not None
    assert "Never v1." in versions.nth(0).inner_text() and "src/api/**" in versions.nth(0).inner_text()
    assert "ersetzt" in versions.nth(1).inner_text()  # superseded, in the UI language
    assert page.locator("#memory [data-act=memory-delete]").count() == 1  # no auth: the local admin
    assert page.evaluate("window.__pwned") is None
    page.click("#memory .inboxback")
    page.wait_for_selector("#memory .memorytable")
    assert page.url.endswith("#/memory?project=uitest")


def test_the_admin_deletes_a_memory_for_good(page, fabrikant_url, fabrikant_home):
    mid = _create()
    page.goto(f"{fabrikant_url}/#/memory/{mid}")
    page.wait_for_selector("#memory [data-act=memory-delete]")
    page.once("dialog", lambda d: d.accept())
    page.click("#memory [data-act=memory-delete]")
    page.wait_for_selector("#memory .memorytable, #memory .histempty")
    assert memory_store().current(mid) is None


def test_a_viewer_reads_memories_without_a_delete_control(fabrikant_url, fabrikant_home, monkeypatch):
    from playwright.sync_api import sync_playwright

    mid = _create()
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    auth._sessions.clear()
    auth.add_user("vera", PASSWORD, auth.VIEWER)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 720})
        pg.goto(f"{fabrikant_url}/#/memory/{mid}")
        pg.fill("#login-user", "vera")
        pg.fill("#login-pass", PASSWORD)
        pg.click("#loginform button[type=submit]")
        pg.wait_for_selector("#memory .memversion")
        assert CONTENT["body"] in pg.inner_text("#memory .membody")
        assert pg.locator("#memory [data-act=memory-delete]").count() == 0
        browser.close()


def test_the_review_shows_the_diff_and_similar_entries_and_approve_stores_it(page, fabrikant_url, fabrikant_home):
    mid = _create()
    near = _create(title="Router module layout", body="The v2 router module lives in src/api/v2.")
    req = _update(mid, body="Every new endpoint goes to the v2 router module. Never v1.", tags=["api", "v2"])
    page.goto(f"{fabrikant_url}/#/requests/{req.id}")
    page.wait_for_selector("#inbox .mcgrid")
    assert "Never v1." in page.inner_text("#inbox .mcnew")
    assert "aktuelle Version (v1)" in page.inner_text("#inbox .mcbase")
    assert any("Never v1." in line for line in page.locator("#inbox .mcdiff .add").all_inner_texts())
    assert "body, tags" in page.inner_text("#inbox .mcmeta")
    assert f"reviewer said so {XSS}" in page.inner_text("#inbox .mcreason")
    assert page.get_attribute("#inbox .mcsimilar a", "href") == f"#/memory/{near}"
    assert page.evaluate("window.__pwned") is None

    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=dr-approve]")
    page.wait_for_selector("#inbox .drdecision .drresult")
    assert service.get(req.id).status is DecisionStatus.APPLIED
    assert memory_store().current(mid).version == 2
    page.click("#inbox a.mcmemory")
    page.wait_for_selector("#memory .memversion")
    assert page.locator("#memory .memversion").count() == 2


def test_reject_needs_a_note_and_stores_nothing(page, fabrikant_url, fabrikant_home):
    req = memory_change.propose(AGENT, op="create", project="uitest", memory=CONTENT)
    page.goto(f"{fabrikant_url}/#/requests/{req.id}")
    page.wait_for_selector("#inbox .mcgrid")
    assert "neues Memory" in page.inner_text("#inbox .mcmeta")
    page.click("#inbox [data-act=dr-reject]")
    page.wait_for_function("document.querySelector('#inbox .proposal-err').textContent.trim() !== ''")
    assert service.get(req.id).status is DecisionStatus.PENDING
    page.fill("#dr-note", "already in AGENTS.md")
    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=dr-reject]")
    page.wait_for_selector("#inbox .drdecision")
    assert service.get(req.id).status is DecisionStatus.REJECTED
    assert memory_store().current(req.subject["memory_id"]) is None


def test_the_inbox_lists_memory_changes_as_their_own_kind(page, fabrikant_url, fabrikant_home):
    memory_change.propose(AGENT, op="create", project="uitest", memory=CONTENT)
    page.goto(f"{fabrikant_url}/#/requests?kind=memory_change")
    page.wait_for_selector("#inbox .inboxrow")
    assert "Memory-Änderung" in page.inner_text("#inbox .inboxrow .inboxkind")
    assert "neues Memory: New endpoints use the v2 router" in page.inner_text("#inbox .inboxrow")
