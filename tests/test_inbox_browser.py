# ruff: noqa: F811  (fixtures imported from test_ui_browser)
"""Browser tests: the approvals inbox, one top-level page for every decision (ADR proposal 0078).

Decision requests are stored directly (their git_push validation needs a repository, see test_git_push_requests);
the effect and the file view of the kind are stubbed where a test responds or expands a file.
"""

from __future__ import annotations

import pytest
from helpers import put_run, stored_run
from test_ui_browser import (  # noqa: F401
    RUN_ID_APPROVAL,
    RUN_ID_APPROVAL_OLD,
    RUN_RECORD_APPROVAL,
    RUN_RECORD_APPROVAL_OLD,
    fabrikant_home,
    fabrikant_url,
    page,
)

from fabrikant import auth
from fabrikant.decisions import git_push, model, store
from fabrikant.decisions.model import DecisionRequest
from fabrikant.runmodel import DecisionStatus

pytestmark = pytest.mark.browser

WAITING_RUN_ID = "20260103T000000Z-other-push"
WORKFLOW = ".github/workflows/ci.yml"
XSS = "<img src=x onerror=window.__pwned=1>"
PATCH = (
    f"diff --git a/{WORKFLOW} b/{WORKFLOW}\n"
    "index 1111111..2222222 100644\n"
    f"--- a/{WORKFLOW}\n"
    f"+++ b/{WORKFLOW}\n"
    "@@ -1,2 +1,2 @@\n"
    " name: ci\n"
    "-old: 1\n"
    f"+new: {XSS}\n"
    "diff --git a/src/app.py b/src/app.py\n"
    "index 3333333..4444444 100644\n"
    "--- a/src/app.py\n"
    "+++ b/src/app.py\n"
    "@@ -1 +1,2 @@\n"
    " x = 1\n"
    "+y = '<script>window.__pwned=2</script>'\n"
)
OTHER_SPEC = (
    "name: other\nroot: {root}\nloops:\n  deliver:\n    triggers:\n      - {{type: manual}}\n"
    "    steps:\n      - {{type: shell, name: push, cmd: 'true'}}\n"
)
PASSWORD = "correct-horse-battery"


def _request(at: str = "2026-01-03T00:00:00.000000Z", **kw) -> DecisionRequest:
    data = {
        "id": model.new_request_id(),
        "kind": "git_push",
        "source": f"run:{WAITING_RUN_ID}",
        "subject": {
            "branch": "fix-7",
            "base_sha": "a" * 40,
            "new_branch": False,
            "message": f"ci: update {XSS}",
            "patch": PATCH,
        },
        "requested_by": f"run:{WAITING_RUN_ID}",
        "requested_at": at,
        "project": "other",
        "run_id": WAITING_RUN_ID,
        "context": {"protected_paths": [WORKFLOW], "head_sha": "b" * 40},
    }
    return store.decision_store().insert(DecisionRequest(**{**data, **kw}))


@pytest.fixture
def stub_kind(monkeypatch):
    """The git_push effect, stale check and file view without a repository."""
    applied: list[str] = []
    monkeypatch.setattr(git_push.GitPush, "stale_reason", lambda self, req: "")
    monkeypatch.setattr(git_push.GitPush, "apply", lambda self, req: applied.append(req.id) or "pushed abc123 to fix-7")

    def file_view(self, req, path):
        return {"path": path, "deleted": False, "content": "name: ci\nnew: <b>1</b>\nlast\n", "changed_lines": [2]}

    monkeypatch.setattr(git_push.GitPush, "file_view", file_view)
    return applied


@pytest.fixture
def two_projects(fabrikant_home, stub_kind):
    """A second project ``other`` whose run waits on a git_push request (agent text with markup in it)."""
    (fabrikant_home / "projects" / "other.fabrikant.yaml").write_text(OTHER_SPEC.format(root=fabrikant_home))
    req = _request()
    put_run(
        "other",
        {
            "id": WAITING_RUN_ID,
            "project": "other",
            "loop": "deliver",
            "status": "needs_approval",
            "trigger": "on_issue:#7",
            "started": "2026-01-03T00:00:00Z",
            "waiting_step": "push",
            "approval": {"reason": "gate", "step": "push", "decision_request": req.id},
            "steps": [],
        },
    )
    return req


def _open_inbox(page):
    page.evaluate("refresh()")
    page.click("#inboxlink")
    page.wait_for_selector("#inbox .inboxrow")


def _goto(page, fabrikant_url, route: str) -> None:
    page.goto(f"{fabrikant_url}/{route}")


def test_list_shows_requests_and_run_gates_with_global_count(page, two_projects):
    """Header count over the instance; the run waiting on the request is listed once, as the request."""
    page.evaluate("refresh()")
    page.wait_for_function("document.querySelector('#inboxcount').textContent === '3'")
    _open_inbox(page)
    page.wait_for_function("document.querySelectorAll('#inbox .inboxrow').length === 3")
    rows = page.locator("#inbox .inboxrow")
    assert [rows.nth(i).get_attribute("data-id") for i in range(3)] == [
        f"run:{RUN_ID_APPROVAL_OLD}",
        f"run:{RUN_ID_APPROVAL}",
        two_projects.id,
    ]
    req_row = page.locator(f"#inbox .inboxrow[data-id='{two_projects.id}']")
    assert req_row.get_attribute("data-kind") == "git_push"
    text = req_row.inner_text()
    assert "other" in text and WAITING_RUN_ID in text and "fix-7" in text
    assert page.evaluate("location.hash") == "#/requests"


def test_filter_by_project_kind_and_legacy_links(page, fabrikant_url, two_projects):
    _open_inbox(page)
    page.select_option("#inbox-project", "other")
    page.wait_for_function("document.querySelectorAll('#inbox .inboxrow').length === 1")
    assert page.evaluate("location.hash") == "#/requests?project=other"
    page.select_option("#inbox-project", "")
    page.select_option("#inbox-kind", "run_gate")
    page.wait_for_function("document.querySelectorAll('#inbox .inboxrow').length === 2")
    assert page.evaluate("location.hash") == "#/requests?kind=run_gate"
    _goto(page, fabrikant_url, f"#/approvals/run_gate/{RUN_ID_APPROVAL}?project=uitest")  # an older link
    page.wait_for_selector("#inbox [data-act=inbox-approve]")


def _kind_options(page) -> list[tuple[str, str, str]]:
    return page.evaluate(
        "[...document.querySelectorAll('#inbox-kind option')].map((o) => [o.value, o.textContent, o.title])"
    )


def _assert_unique_labels(options) -> None:
    labels = [label for _value, label, _title in options]
    assert len(labels) == len(set(labels)), labels


def test_kind_filter_offers_the_legacy_run_gate_only_when_one_is_listed(page, fabrikant_url, two_projects):
    """#395: without a legacy paused run there is no run_gate option; no two kind options share a label."""
    for record in (RUN_RECORD_APPROVAL, RUN_RECORD_APPROVAL_OLD):
        put_run("uitest", {**record, "status": "pass"})
    _open_inbox(page)
    page.wait_for_function("document.querySelectorAll('#inbox .inboxrow').length === 1")
    options = _kind_options(page)
    values = [v for v, _label, _title in options]
    assert "run_gate" not in values
    assert {"git_push", "human_input", "step_run", "spec_change"} <= set(values)
    _assert_unique_labels(options)
    _goto(page, fabrikant_url, "#/requests?kind=run_gate")  # a deep link keeps its filter selectable
    page.wait_for_function("document.querySelector('#inbox-kind').value === 'run_gate'")
    _assert_unique_labels(_kind_options(page))


def test_kind_filter_labels_the_legacy_run_gate_apart_from_step_run(page, fabrikant_url, two_projects):
    """#395: with a legacy paused run both run_gate and step_run are offered, with distinct labels."""
    _open_inbox(page)
    page.wait_for_function("document.querySelectorAll('#inbox .inboxrow').length === 3")
    options = {v: (label, title) for v, label, title in _kind_options(page)}
    assert options["run_gate"][0] != options["step_run"][0]
    assert options["run_gate"][1]  # the tooltip explains the legacy kind
    _assert_unique_labels(_kind_options(page))


def test_request_page_shows_per_file_diff_protected_first(page, fabrikant_url, two_projects):
    _goto(page, fabrikant_url, f"#/requests/{two_projects.id}")
    page.wait_for_selector("#inbox .inboxdetail .appr-diffwrap")
    assert page.is_hidden("#projects") and page.locator("#inboxlink.active").count() == 1
    files = page.locator("#inbox .appr-diffwrap .pdfile")
    assert files.count() == 2
    assert WORKFLOW in files.nth(0).locator("summary").inner_text()
    assert files.nth(0).locator(".pdprot").count() == 1 and files.nth(1).locator(".pdprot").count() == 0
    assert files.nth(0).get_attribute("open") is not None and files.nth(1).get_attribute("open") is None
    assert page.locator("#inbox .pdlist li").count() == 2
    page.click("#inbox .pdlist [data-act=pd-jump][data-i='1']")
    page.wait_for_function("document.querySelectorAll('#inbox .pdfile')[1].open")
    widths = page.evaluate(
        "[document.querySelector('#inbox .appr-diffwrap').offsetWidth, document.querySelector('#inbox').clientWidth]"
    )
    assert widths[0] > 0.9 * widths[1] - 40
    assert "fix-7" in page.inner_text("#inbox .inboxdetail")


def test_expand_a_file_to_its_full_content(page, fabrikant_url, two_projects):
    _goto(page, fabrikant_url, f"#/requests/{two_projects.id}")
    page.wait_for_selector("#inbox .pdfile [data-act=pd-file]")
    page.click(f"#inbox .pdfile[data-path='{WORKFLOW}'] [data-act=pd-file]")
    page.wait_for_selector("#inbox .pdfullfile")
    lines = page.locator("#inbox .pdfullfile > span")
    assert lines.count() == 3
    assert lines.nth(1).get_attribute("class") == "add" and "<b>1</b>" in lines.nth(1).inner_text()
    assert page.locator("#inbox .pdfullfile b").count() == 0  # file content is text, never markup
    page.click(f"#inbox .pdfile[data-path='{WORKFLOW}'] [data-act=pd-file]")  # back to the diff
    page.wait_for_function("!document.querySelector('#inbox .pdfullfile')")


def test_reject_needs_a_note_then_shows_the_decision(page, fabrikant_url, two_projects):
    _goto(page, fabrikant_url, f"#/requests/{two_projects.id}")
    page.wait_for_selector("#inbox [data-act=dr-reject]")
    page.click("#inbox [data-act=dr-reject]")
    page.wait_for_function("document.querySelector('#inbox .proposal-err').textContent.trim() !== ''")
    assert store.decision_store().require(two_projects.id).status is DecisionStatus.PENDING
    page.fill("#dr-note", "keep the job timeout at 60 min")
    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=dr-reject]")
    page.wait_for_selector("#inbox .drdecision")
    decided = store.decision_store().require(two_projects.id)
    assert decided.status is DecisionStatus.REJECTED and decided.note == "keep the job timeout at 60 min"
    assert "keep the job timeout at 60 min" in page.inner_text("#inbox .drdecision")
    assert page.locator("#inbox [data-act=dr-approve], #inbox #dr-note").count() == 0


def test_approve_applies_and_shows_the_result(page, fabrikant_url, two_projects, stub_kind):
    _goto(page, fabrikant_url, f"#/requests/{two_projects.id}")
    page.wait_for_selector("#inbox [data-act=dr-approve]")
    page.fill("#dr-note", "expected CI change")
    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=dr-approve]")
    page.wait_for_selector("#inbox .drdecision .drresult")
    assert stub_kind == [two_projects.id]
    text = page.inner_text("#inbox .drdecision")
    assert "pushed abc123 to fix-7" in text and "expected CI change" in text


def test_past_decisions_filter_and_load_more(page, fabrikant_url, two_projects):
    ds = store.decision_store()
    ds.transition(
        two_projects.id,
        DecisionStatus.REJECTED,
        decided_by="ann",
        note="not this way",
        decided_at="2026-01-04T00:00:00Z",
    )
    for i in range(51):  # one more than a page
        old = _request(at=f"2025-12-01T00:00:{i:02d}.000000Z")
        ds.transition(old.id, DecisionStatus.WITHDRAWN, decided_by="run:x")
    _goto(page, fabrikant_url, "#/requests")
    page.wait_for_selector("#inbox-status")
    page.select_option("#inbox-status", "rejected")
    page.wait_for_selector("#inbox .inboxpast .inboxrow")
    assert page.evaluate("location.hash") == "#/requests?status=rejected"
    row = page.locator("#inbox .inboxpast .inboxrow")
    assert row.count() == 1 and "ann" in row.inner_text() and "not this way" in row.inner_text()
    page.select_option("#inbox-status", "all")
    page.wait_for_function("document.querySelectorAll('#inbox .inboxpast .inboxrow').length === 50")
    assert page.locator("#inbox .inboxpast .inboxrow").first.get_attribute("data-id") == two_projects.id  # newest
    page.click("#inbox [data-act=inbox-more]")
    page.wait_for_function("document.querySelectorAll('#inbox .inboxpast .inboxrow').length === 52")
    assert page.locator("#inbox [data-act=inbox-more]").count() == 0
    page.click(f"#inbox .inboxpast .inboxrow[data-id='{two_projects.id}']")
    page.wait_for_selector("#inbox .drdecision")
    assert page.locator("#inbox [data-act=dr-approve], #inbox [data-act=dr-reject]").count() == 0


def test_reject_a_run_gate_from_its_page(page, fabrikant_url, two_projects):
    """A run gate without a request (before the stage-2 migration): a rejection needs a note too (ADR 0078)."""
    _goto(page, fabrikant_url, f"#/requests/run:{RUN_ID_APPROVAL}?project=uitest")
    page.wait_for_selector("#inbox [data-act=inbox-reject]")
    page.click("#inbox [data-act=inbox-reject]")  # without a note: refused before any confirmation or request
    page.wait_for_function("document.querySelector('#inbox .proposal-err').textContent.length > 0")
    assert stored_run(RUN_ID_APPROVAL, "uitest")["status"] == "needs_approval"
    page.fill("#dr-note", "wrong PR, start over")
    dialogs: list[str] = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.accept()))
    page.click("#inbox [data-act=inbox-reject]")
    page.wait_for_selector("#inbox .inboxfilters")
    page.wait_for_function(f"!document.querySelector(\"#inbox .inboxrow[data-id='run:{RUN_ID_APPROVAL}']\")")
    final = stored_run(RUN_ID_APPROVAL, "uitest")
    assert dialogs == []
    assert final["status"] == "rejected" and final["vars"]["decision_note"] == "wrong PR, start over"


def test_agent_text_is_rendered_escaped(page, two_projects):
    """Markup in the message and the patch (agent-made) shows as text and never runs."""
    _open_inbox(page)
    page.click(f"#inbox .inboxrow[data-id='{two_projects.id}']")
    page.wait_for_selector("#inbox .appr-diffwrap")
    body = page.text_content("#inbox .inboxdetail")  # includes closed file sections
    assert f"ci: update {XSS}" in body and "<script>window.__pwned=2</script>" in body
    assert page.locator("#inbox img, #inbox .inboxdetail script").count() == 0
    assert page.evaluate("window.__pwned") is None


def test_viewer_sees_requests_without_controls(fabrikant_url, two_projects, monkeypatch):
    """A viewer reads the inbox and the request page but gets no note box and no buttons (the server refuses too)."""
    from playwright.sync_api import sync_playwright

    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    auth._sessions.clear()
    auth.add_user("vera", PASSWORD, auth.VIEWER)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 720})
        pg.goto(f"{fabrikant_url}/#/requests/{two_projects.id}")
        pg.fill("#login-user", "vera")
        pg.fill("#login-pass", PASSWORD)
        pg.click("#loginform button[type=submit]")
        pg.wait_for_selector("#inbox .inboxdetail .appr-diffwrap")
        assert pg.locator("#inbox [data-act=dr-approve], #inbox [data-act=dr-reject], #inbox #dr-note").count() == 0
        pg.wait_for_function("document.querySelector('#login-pass').value === ''")
        browser.close()


def test_run_modal_links_the_request_it_waits_on(page, fabrikant_url, two_projects):
    _goto(page, fabrikant_url, "#/requests")
    page.wait_for_selector("#inbox .inboxfilters")
    page.evaluate(f"openRun({WAITING_RUN_ID!r}, 'other')")
    link = page.wait_for_selector("#runpanel .appr-inbox a[data-act=run-to-inbox]")
    assert (link.get_attribute("href") or "").endswith(f"#/requests/{two_projects.id}?project=other")
    assert (
        page.get_attribute("#runpanel .runapproval a[data-act=run-to-inbox]", "href") == f"#/requests/{two_projects.id}"
    )
    page.click("#runpanel .appr-inbox a[data-act=run-to-inbox]")
    page.wait_for_selector("#inbox .inboxdetail .appr-diffwrap")
    assert page.is_hidden("#runpanel")


def test_a_request_found_stale_on_its_page_is_stored_listed_under_stale_and_has_no_controls(
    page, fabrikant_url, two_projects, monkeypatch
):
    """#378: opening a pending request whose branch moved stores it ``stale`` — the page shows the reason without
    response controls, and the inbox's "stale" filter lists it with the reason. (That its run ends:
    test_git_push_requests.)"""
    reason = "the remote branch fix-7 moved (aaaaaaaaaaaa → cccccccccccc)"
    monkeypatch.setattr(git_push.GitPush, "stale_reason", lambda self, req: reason)
    _goto(page, fabrikant_url, f"#/requests/{two_projects.id}")
    page.wait_for_selector("#inbox .drdecision")
    assert reason in page.inner_text("#inbox .inboxdetail .proposal-warn")
    assert page.locator("#inbox [data-act=dr-approve], #inbox [data-act=dr-reject], #inbox #dr-note").count() == 0
    stored = store.decision_store().require(two_projects.id)
    assert stored.status is DecisionStatus.STALE and stored.result == reason and stored.decided_at

    _goto(page, fabrikant_url, "#/requests")
    page.wait_for_selector("#inbox-status")
    page.select_option("#inbox-status", "stale")
    page.wait_for_selector(f"#inbox .inboxpast .inboxrow[data-id='{two_projects.id}']")
    assert page.evaluate("location.hash") == "#/requests?status=stale"
    row = page.locator("#inbox .inboxpast .inboxrow")
    assert row.count() == 1 and reason in row.inner_text()


def test_a_stale_check_that_cannot_be_made_disables_approval_and_changes_nothing(
    page, fabrikant_url, two_projects, monkeypatch
):
    """A host error is unknown, never stale: the request stays pending, approve is disabled, reject stays possible."""

    def unreachable(self, req):
        raise RuntimeError("git ls-remote failed: Could not resolve host")

    monkeypatch.setattr(git_push.GitPush, "stale_reason", unreachable)
    _goto(page, fabrikant_url, f"#/requests/{two_projects.id}")
    page.wait_for_selector("#inbox [data-act=dr-approve]")
    assert page.is_disabled("#inbox [data-act=dr-approve]")
    assert page.is_enabled("#inbox [data-act=dr-reject]")
    assert "Could not resolve host" in page.inner_text("#inbox .inboxdetail .proposal-warn")
    assert store.decision_store().require(two_projects.id).status is DecisionStatus.PENDING
    assert stored_run(WAITING_RUN_ID, "other")["status"] == "needs_approval"
