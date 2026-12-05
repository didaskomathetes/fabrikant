# ruff: noqa: F811  (fixtures imported from test_ui_browser)
"""Browser tests: the approvals inbox, a top-level page for every pending decision (ADR proposal 0078)."""

from __future__ import annotations

import pytest
from helpers import put_run, stored_run
from test_ui_browser import (  # noqa: F401
    RUN_ID_APPROVAL,
    RUN_ID_APPROVAL_OLD,
    fabrikant_home,
    fabrikant_url,
    page,
)

from fabrikant import auth, specs
from fabrikant import spec_proposals as sp

pytestmark = pytest.mark.browser

PUSH_RUN_ID = "20260103T000000Z-other-push"
SHA = "0123456789abcdef0123456789abcdef01234567"
XSS = "<img src=x onerror=window.__pwned=1>"
PUSH_DIFF = (
    "push of fix-7 (2 commits) touches protected paths: .github/workflows/ci.yml\n"
    "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n"
    "index 1111111..2222222 100644\n"
    "--- a/.github/workflows/ci.yml\n"
    "+++ b/.github/workflows/ci.yml\n"
    "@@ -1,2 +1,2 @@\n"
    "-old: 1\n"
    f"+new: {XSS}\n"
    "diff --git a/src/app.py b/src/app.py\n"
    "--- a/src/app.py\n"
    "+++ b/src/app.py\n"
    "@@ -1 +1,2 @@\n"
    " x = 1\n"
    "+y = '<script>window.__pwned=2</script>'\n"
)
OTHER_SPEC = (
    "name: other\nroot: {root}\nloops:\n  deliver:\n    triggers:\n      - {{type: manual}}\n"
    "    steps:\n      - {{type: git, name: push, action: push}}\n"
)
PASSWORD = "correct-horse-battery"


@pytest.fixture
def two_projects(fabrikant_home):
    """A second project ``other`` whose run waits at a push gate (agent text with markup in reason and diff)."""
    (fabrikant_home / "projects" / "other.fabrikant.yaml").write_text(OTHER_SPEC.format(root=fabrikant_home))
    put_run(
        "other",
        {
            "id": PUSH_RUN_ID,
            "project": "other",
            "loop": "deliver",
            "status": "needs_approval",
            "trigger": "on_issue:#7",
            "started": "2026-01-03T00:00:00Z",
            "waiting_step": "push",
            "approval": {
                "reason": "gate",
                "step": "push",
                "why": f"touches CI {XSS}",
                "push_branch": "fix-7",
                "push_sha": SHA,
                "diff": PUSH_DIFF,
            },
            "steps": [],
        },
    )
    return fabrikant_home


def _open_inbox(page):
    page.evaluate("refresh()")
    page.click("#inboxlink")
    page.wait_for_selector("#inbox .inboxrow")


def test_list_shows_items_of_two_projects_with_global_count(page, two_projects):
    """Header shows the instance-wide count; the list holds both projects' items, longest-waiting first."""
    page.evaluate("refresh()")
    page.wait_for_function("document.querySelector('#inboxcount').textContent === '3'")
    assert page.is_visible("#inboxcount")
    _open_inbox(page)
    page.wait_for_function("document.querySelectorAll('#inbox .inboxrow').length === 3")
    rows = page.locator("#inbox .inboxrow")
    assert [rows.nth(i).get_attribute("data-id") for i in range(3)] == [
        RUN_ID_APPROVAL_OLD,
        RUN_ID_APPROVAL,
        PUSH_RUN_ID,
    ]
    push = page.locator(f"#inbox .inboxrow[data-id='{PUSH_RUN_ID}']")
    assert push.get_attribute("data-kind") == "push_gate"
    text = push.inner_text()
    assert "other" in text and "deliver" in text and "push" in text and "on_issue:#7" in text
    assert f"fix-7 @ {SHA[:12]}" in text


def test_filter_by_project_and_kind(page, two_projects):
    pr = sp.propose(
        "uitest",
        {"loops": {"newloop": {"steps": [{"type": "shell", "cmd": "echo"}]}}},
        specs.spec_hash(two_projects / "projects" / "uitest.fabrikant.yaml"),
        "mcp-agent",
    )
    _open_inbox(page)
    page.wait_for_function("document.querySelectorAll('#inbox .inboxrow').length === 4")
    page.select_option("#inbox-project", "other")
    page.wait_for_function("document.querySelectorAll('#inbox .inboxrow').length === 1")
    assert page.evaluate("location.hash") == "#/approvals?project=other"
    page.select_option("#inbox-project", "")
    page.select_option("#inbox-kind", "spec_proposal")
    page.wait_for_function("document.querySelectorAll('#inbox .inboxrow').length === 1")
    row = page.locator("#inbox .inboxrow")
    assert row.get_attribute("data-id") == pr.id and "mcp-agent" in row.inner_text()
    assert page.evaluate("location.hash") == "#/approvals?kind=spec_proposal"


def test_deep_link_opens_push_detail_with_per_file_diff(page, fabrikant_url, two_projects):
    """A deep link opens the detail as its own page: context + the push diff, one section per file, full width."""
    page.goto(f"{fabrikant_url}/#/approvals/push_gate/{PUSH_RUN_ID}?project=other")
    page.wait_for_selector("#inbox .inboxdetail .appr-diffwrap")
    assert page.is_hidden("#projects") and page.is_hidden("#runpanel")
    assert page.locator("#inboxlink.active").count() == 1
    files = page.locator("#inbox .appr-diffwrap .pdfile")
    assert files.count() == 2
    assert ".github/workflows/ci.yml" in files.nth(0).locator("summary").inner_text()
    assert "src/app.py" in files.nth(1).locator("summary").inner_text()
    assert page.locator("#inbox .pdfile .propdiff .add").count() == 2
    # Overview lists both files; the protected one is marked and open, the other one starts closed.
    assert page.locator("#inbox .pdlist li").count() == 2
    assert page.locator("#inbox .pdlist li").nth(0).locator(".pdprot").count() == 1
    assert page.locator("#inbox .pdlist li").nth(1).locator(".pdprot").count() == 0
    assert files.nth(0).get_attribute("open") is not None and files.nth(1).get_attribute("open") is None
    page.click("#inbox .pdlist [data-act=pd-jump][data-i='1']")
    page.wait_for_function("document.querySelectorAll('#inbox .pdfile')[1].open")
    # Full width: the diff spans (nearly) the whole inbox column.
    widths = page.evaluate(
        "[document.querySelector('#inbox .appr-diffwrap').offsetWidth, document.querySelector('#inbox').clientWidth]"
    )
    assert widths[0] > 0.9 * widths[1] - 40
    page.click("#inbox .inboxback")
    page.wait_for_selector("#inbox .inboxfilters")


def test_approve_calls_endpoint_and_returns_to_list(page, two_projects, monkeypatch):
    import fabrikant.server as srv

    calls = []

    def fake_resume(project, run_id, approve, actor=None):
        calls.append((project, run_id, approve))
        return "▶ resuming", True

    monkeypatch.setattr(srv, "_chat_resume", fake_resume)
    page.goto(page.url.split("#")[0] + f"#/approvals/push_gate/{PUSH_RUN_ID}?project=other")
    page.wait_for_selector("#inbox [data-act=inbox-approve]")
    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=inbox-approve]")
    page.wait_for_selector("#inbox .inboxfilters")
    assert calls == [("other", PUSH_RUN_ID, True)]
    # The run still reads needs_approval (the fake did not resume it): the list hides the decided item anyway.
    page.wait_for_function("document.querySelectorAll('#inbox .inboxrow').length === 2")
    assert page.locator(f"#inbox .inboxrow[data-id='{PUSH_RUN_ID}']").count() == 0


def test_reject_from_detail_rejects_run(page, two_projects):
    page.goto(page.url.split("#")[0] + f"#/approvals/run_gate/{RUN_ID_APPROVAL}?project=uitest")
    page.wait_for_selector("#inbox [data-act=inbox-reject]")
    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=inbox-reject]")
    page.wait_for_selector("#inbox .inboxfilters")
    page.wait_for_function(f"!document.querySelector(\"#inbox .inboxrow[data-id='{RUN_ID_APPROVAL}']\")")
    assert stored_run(RUN_ID_APPROVAL, "uitest")["status"] == "rejected"


def test_agent_text_is_rendered_escaped(page, two_projects):
    """Markup in reason and diff (agent-made) shows as text and never runs."""
    _open_inbox(page)
    assert XSS in page.inner_text(f"#inbox .inboxrow[data-id='{PUSH_RUN_ID}']")
    page.click(f"#inbox .inboxrow[data-id='{PUSH_RUN_ID}']")
    page.wait_for_selector("#inbox .appr-diffwrap")
    body = page.text_content("#inbox .inboxdetail")  # includes closed file sections
    assert f"touches CI {XSS}" in body and "<script>window.__pwned=2</script>" in body
    assert page.locator("#inbox img, #inbox .inboxdetail script").count() == 0
    assert page.evaluate("window.__pwned") is None


def test_viewer_sees_decisions_without_buttons(fabrikant_url, two_projects, monkeypatch):
    """A viewer can read the inbox and the details but gets no approve/reject (the server refuses it too)."""
    from playwright.sync_api import sync_playwright

    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    auth._sessions.clear()
    auth.add_user("vera", PASSWORD, auth.VIEWER)
    pr = sp.propose(
        "uitest",
        {"loops": {"newloop": {"steps": [{"type": "shell", "cmd": "echo"}]}}},
        specs.spec_hash(two_projects / "projects" / "uitest.fabrikant.yaml"),
        "mcp-agent",
    )
    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 720})
        pg.goto(f"{fabrikant_url}/#/approvals/push_gate/{PUSH_RUN_ID}?project=other")
        pg.fill("#login-user", "vera")
        pg.fill("#login-pass", PASSWORD)
        pg.click("#loginform button[type=submit]")
        pg.wait_for_selector("#inbox .inboxdetail .appr-diffwrap")
        assert pg.locator("#inbox [data-act=inbox-approve], #inbox [data-act=inbox-reject]").count() == 0
        assert pg.locator("#inbox [data-act=inbox-run]").count() == 1
        pg.goto(f"{fabrikant_url}/#/approvals/spec_proposal/{pr.id}?project=uitest")
        pg.wait_for_selector("#inbox .inboxdetail .propmeta")
        assert pg.locator("#inbox [data-act=prop-apply], #inbox [data-act=prop-reject]").count() == 0
        browser.close()


def test_run_modal_links_its_inbox_entry(page, fabrikant_url, two_projects):
    """The run modal of a waiting run links its entry in the inbox; following it closes the modal."""
    page.goto(f"{fabrikant_url}/#/approvals/push_gate/{PUSH_RUN_ID}?project=other")
    page.wait_for_selector("#inbox .inboxdetail [data-act=inbox-run]")
    page.click("#inbox [data-act=inbox-run]")
    link = page.wait_for_selector("#runpanel a[data-act=run-to-inbox]")
    assert f"#/approvals/push_gate/{PUSH_RUN_ID}" in (link.get_attribute("href") or "")
    page.goto(f"{fabrikant_url}/#/approvals")  # leave the detail, so following the link is a real route change
    page.wait_for_selector("#inbox .inboxfilters")
    page.evaluate(f"openRun({PUSH_RUN_ID!r}, 'other')")
    page.click("#runpanel a[data-act=run-to-inbox]")
    page.wait_for_selector("#inbox .inboxdetail .appr-diffwrap")
    assert page.is_hidden("#runpanel")
