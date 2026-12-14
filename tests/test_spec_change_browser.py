# ruff: noqa: F811  (fixtures imported from test_ui_browser)
"""Browser tests: reviewing a ``spec_change`` request in the approvals inbox (ADR 0078, "Stage 3: ``spec_change``").

The review shows the whole diff of the spec file and the complete new spec beside it (decision 3); a secret the
spec keeps is masked; reject needs a note; approve writes exactly the reviewed spec. A target-repository request has
no response controls: it links its pull request, where the decision happens.
"""

from __future__ import annotations

import pytest
from test_ui_browser import fabrikant_home, fabrikant_url, page  # noqa: F401

from fabrikant import specs
from fabrikant.decisions import model, service, store
from fabrikant.decisions.model import DecisionRequest
from fabrikant.runmodel import DecisionStatus

pytestmark = pytest.mark.browser

SECRET = "ghp_" + "K9j8H7g6F5d4S3a2P1o0I9u8Y7t6R5e4W3q2"
XSS = "<img src=x onerror=window.__pwned=1>"


@pytest.fixture
def spec_request(fabrikant_home):
    """A pending spec_change for ``uitest`` (a PROJECTS_DIR spec with a secret it keeps)."""
    path = fabrikant_home / "projects" / "uitest.fabrikant.yaml"
    path.write_text(path.read_text() + f"vars:\n  api_token: {SECRET}\n")
    subject = {
        "base_hash": specs.spec_hash(path),
        "patch": {"loops": {"typecheck": {"steps": [{"type": "shell", "cmd": "pyright"}]}}},
        "reason": f"typecheck first {XSS}",
    }
    req = service.create("spec_change", subject, actor=model.Actor.agent("chat:ada"), project="uitest")
    return req, path


def _goto(page, fabrikant_url, request_id: str) -> None:
    page.goto(f"{fabrikant_url}/#/requests/{request_id}")
    page.wait_for_selector("#inbox .scgrid")


def test_review_shows_the_diff_and_the_complete_new_spec(page, fabrikant_url, spec_request):
    req, _ = spec_request
    _goto(page, fabrikant_url, req.id)

    added = page.locator("#inbox .scdiff .add").all_inner_texts()
    assert any("typecheck:" in line for line in added) and any("pyright" in line for line in added)
    new_spec = page.inner_text("#inbox .scnew")
    assert "name: uitest" in new_spec and "pyright" in new_spec  # the whole spec, not only the hunks
    assert SECRET not in page.content() and "api_token: ***redacted#" in new_spec
    assert "Loop typecheck hinzugef" in page.inner_text("#inbox .scmeta")  # the summary, in the server language
    assert XSS in page.inner_text("#inbox .screason")  # the agent's reason, escaped
    assert page.evaluate("window.__pwned") is None
    assert page.locator("#inbox [data-act=dr-approve]").count() == 1


def test_reject_needs_a_note(page, fabrikant_url, spec_request):
    req, path = spec_request
    before = path.read_text()
    _goto(page, fabrikant_url, req.id)
    page.click("#inbox [data-act=dr-reject]")
    page.wait_for_function("document.querySelector('#inbox .proposal-err').textContent.trim() !== ''")
    assert store.decision_store().require(req.id).status is DecisionStatus.PENDING
    page.fill("#dr-note", "CI lints already")
    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=dr-reject]")
    page.wait_for_selector("#inbox .drdecision")
    decided = store.decision_store().require(req.id)
    assert decided.status is DecisionStatus.REJECTED and decided.note == "CI lints already"
    assert path.read_text() == before


def test_approve_writes_the_reviewed_spec(page, fabrikant_url, spec_request):
    req, path = spec_request
    _goto(page, fabrikant_url, req.id)
    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=dr-approve]")
    page.wait_for_selector("#inbox .drdecision .drresult")
    assert store.decision_store().require(req.id).status is DecisionStatus.APPLIED
    assert path.read_text() == req.subject["content"] and SECRET in path.read_text()


def test_a_target_repository_request_links_its_pull_request_without_controls(page, fabrikant_url, fabrikant_home):
    base = "name: t\nloops:\n  a:\n    steps: []\n"
    content = base + "description: new\n"
    req = store.decision_store().insert(
        DecisionRequest(
            id=model.new_request_id(),
            kind="spec_change",
            source="chat:ada",
            subject={
                "spec": {
                    "project": "uitest",
                    "source": "target_repo",
                    "path": ".fabrikant/fabrikant.yaml",
                    "repo": "o/r",
                },
                "source_revision": "a" * 40,
                "base_hash": "b" * 64,
                "base": base,
                "content": content,
                "result_hash": "c" * 64,
                "changes": ["field description changed"],
                "reason": "",
            },
            requested_by="chat:ada",
            requested_at=store.utc_now(),
            project="uitest",
            context={"pull_request": {"number": 12, "url": "https://host.example/o/r/pull/12", "branch": "b"}},
        )
    )
    _goto(page, fabrikant_url, req.id)

    assert page.get_attribute("#inbox a.scpr", "href") == "https://host.example/o/r/pull/12"
    assert "pull/12" in page.inner_text("#inbox .drelsewhere")
    assert page.locator("#inbox [data-act=dr-approve], #inbox [data-act=dr-reject], #inbox #dr-note").count() == 0
    assert "+description: new" in page.inner_text("#inbox .scdiff")
