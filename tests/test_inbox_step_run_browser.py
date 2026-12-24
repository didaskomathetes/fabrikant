# ruff: noqa: F811  (fixtures imported from test_ui_browser)
"""Browser tests: deciding a run gate (a ``step_run`` request) in the approvals inbox (ADR 0078, "Stage 2:
``step_run``").

The gate's page shows the loop, the step, why the run pauses (the ``approval_when`` expression and the values that
matched it), the step's reason and permissions; approving there resumes the run; a rejection needs a note, which the
UI asks for and the run keeps. No other surface — the history list, the run modal, the chat — offers a one-click
approve or reject: each links to the gate's page. Runs are real: the engine pauses them and the server's waker resumes
or ends them.
"""

from __future__ import annotations

import time

import pytest
from test_ui_browser import _open_history, _select_project, fabrikant_home, fabrikant_url, page  # noqa: F401

from fabrikant import config
from fabrikant.decisions import service
from fabrikant.decisions.model import Actor
from fabrikant.engine import run_loop
from fabrikant.runmodel import DecisionStatus
from fabrikant.runs import get_run

pytestmark = pytest.mark.browser

XSS = "<img src=x onerror=window.__pwned=1>"
S = DecisionStatus
PROJECT = "uitest"
LOOP = "gated"


@pytest.fixture
def gated(fabrikant_home) -> tuple[dict, str]:
    """A real run of the browser project paused at an ``approval_when`` gate; its step_run request."""
    spec = config.PROJECTS_DIR / f"{PROJECT}.fabrikant.yaml"
    spec.write_text(
        spec.read_text()
        + f"""  {LOOP}:
    description: "Gated loop"
    worktree: false
    triggers:
      - {{type: manual}}
    steps:
      - {{type: shell, name: "plan", cmd: "echo plan"}}
      - type: shell
        name: "apply"
        cmd: "echo applied"
        approval_when: {{label: ["needs approval", "close proposed"]}}
        approval_reason: "{{why}}"
"""
    )
    rec = run_loop(PROJECT, LOOP, initial_vars={"label": "close proposed", "why": f"touches CI {XSS}"})
    assert rec["status"] == "needs_approval", rec
    return rec, rec["approval"]["decision_request"]


def _wait_for_run(run_id: str, status: str, timeout_s: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        rec = get_run(run_id, PROJECT) or {}
        if rec.get("status") == status:
            return rec
        time.sleep(0.1)
    raise AssertionError(f"run {run_id} did not reach {status}: {get_run(run_id, PROJECT)}")


def _goto(page, fabrikant_url, request_id: str) -> None:
    page.goto(f"{fabrikant_url}/#/requests/{request_id}")
    page.wait_for_selector("#inbox .srgate")


def test_the_gate_page_shows_why_the_run_waits_and_approving_resumes_it(page, fabrikant_url, gated):
    rec, request_id = gated
    _goto(page, fabrikant_url, request_id)

    text = page.inner_text("#inbox .srgate")
    assert (
        LOOP in text and "apply" in text and page.evaluate("t('inbox.kind.step_run')") in page.inner_text("#inbox h2")
    )
    assert "label ∈ needs approval | close proposed" in text and "label = close proposed" in text
    assert f"touches CI {XSS}" in text and page.evaluate("window.__pwned") is None  # agent text stays text
    assert page.locator("#inbox [data-act=dr-approve], #inbox [data-act=dr-reject], #inbox #dr-note").count() == 3

    page.once("dialog", lambda d: d.accept())
    page.click("#inbox [data-act=dr-approve]")
    page.wait_for_selector("#inbox .drdecision")

    assert service.get(request_id).status is S.APPLIED
    assert page.evaluate("t('inbox.status.step_run.applied')") in page.inner_text("#inbox .drdecision")
    final = _wait_for_run(rec["id"], "pass")
    assert [s["status"] for s in final["steps"]] == ["pass", "pass"]


def test_reject_needs_a_note_and_ends_the_run(page, fabrikant_url, gated):
    rec, request_id = gated
    _goto(page, fabrikant_url, request_id)
    dialogs: list[str] = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.accept()))

    page.click("#inbox [data-act=dr-reject]")  # no note: refused in the page, nothing is sent
    page.wait_for_function("document.querySelector('#inbox .proposal-err').textContent.length > 0")
    assert page.inner_text("#inbox .proposal-err") == page.evaluate("t('inbox.noteRequired')")
    assert dialogs == [] and service.get(request_id).status is S.PENDING

    page.fill("#dr-note", "keep the job timeout at 60 min")
    page.click("#inbox [data-act=dr-reject]")
    page.wait_for_selector("#inbox .drdecision .drnote")

    req = service.get(request_id)
    assert req.status is S.REJECTED and req.note == "keep the job timeout at 60 min" and len(dialogs) == 1
    final = _wait_for_run(rec["id"], "rejected")
    assert final["vars"]["decision_note"] == "keep the job timeout at 60 min"


def test_the_server_refuses_a_rejection_without_a_note_even_if_the_page_skipped_its_check(page, fabrikant_url, gated):
    _rec, request_id = gated
    _goto(page, fabrikant_url, request_id)
    status = page.evaluate(
        """async (id) => {
            try { await postJson(`/api/decision-requests/${id}/respond`, {response: "reject"}); return 200; }
            catch (e) { return e.status || e.message; }
        }""",
        request_id,
    )
    assert status != 200 and service.get(request_id).status is S.PENDING


def test_no_surface_offers_a_one_click_approve_or_reject(page, fabrikant_url, gated):
    rec, request_id = gated
    page.goto(fabrikant_url)
    page.wait_for_selector("#projects .project")

    # History list: a link to the gate's page, no buttons.
    _open_history(page)
    row = page.locator(f".histrow[data-run='{rec['id']}']")
    assert row.locator("button").count() == 0
    assert row.locator("a[data-act=decide]").get_attribute("href") == f"#/requests/{request_id}?project={PROJECT}"

    # Run modal: the waiting state and the link, no one-click approve/reject (only cancel, ADR 0098).
    row.locator(".histmain").click()
    page.wait_for_selector("#runpanel:not(.hidden) #runactions a")
    assert page.locator("#runactions button:not([data-act=run-cancel])").count() == 0
    assert (
        page.locator("#runactions a[data-act=run-to-inbox]")
        .get_attribute("href")
        .startswith(f"#/requests/{request_id}")
    )
    page.click("#runclose") if page.locator("#runclose").count() else page.keyboard.press("Escape")

    # Chat: "reject <run>" decides nothing; the reply links the request.
    page.click("#chattoggle")
    page.wait_for_selector("#chatpanel:not(.hidden)")
    page.fill("#chatinput", f"reject {rec['id']}")
    page.press("#chatinput", "Enter")
    page.wait_for_function(f"document.querySelector('#chatlog').textContent.includes('{request_id}')")

    assert service.get(request_id).status is S.PENDING
    assert get_run(rec["id"], PROJECT)["status"] == "needs_approval"
    assert page.locator("button:has-text('ablehnen'), button:has-text('reject')").count() == 0
    _select_project(page)


def test_a_step_name_with_markup_is_shown_as_text(page, fabrikant_url, fabrikant_home):
    """The step name comes from the spec (or a proposal an agent wrote): the gate page escapes it."""
    spec = config.PROJECTS_DIR / f"{PROJECT}.fabrikant.yaml"
    name = "<img src=x onerror=window.__pwned=1>"
    spec.write_text(
        spec.read_text()
        + f"""  marked:
    worktree: false
    triggers:
      - {{type: manual}}
    steps:
      - type: shell
        name: "{name}"
        cmd: "echo applied"
        approval: true
"""
    )
    rec = run_loop(PROJECT, "marked")
    assert rec["status"] == "needs_approval", rec
    _goto(page, fabrikant_url, rec["approval"]["decision_request"])

    assert page.evaluate("window.__pwned") is None
    assert page.locator("#inbox .srgate img").count() == 0
    assert name in page.inner_text("#inbox .srgate")


def test_resume_wakes_a_run_whose_approved_request_was_not_woken(page, fabrikant_url, gated):
    """Approved while its wake was dropped (the loop was disabled, the worker did not start): the request page and
    the run view offer Resume, which wakes the run into the decision."""
    rec, request_id = gated
    service.respond(request_id, "approve", None, actor=Actor.human("ann", "operator"))  # no waker: the wake is lost
    assert get_run(rec["id"], PROJECT)["status"] == "needs_approval"

    page.goto(fabrikant_url)
    page.wait_for_selector("#projects .project")
    page.evaluate(f"openRun('{rec['id']}', '{PROJECT}')")
    page.wait_for_selector("#runactions button[data-act=run-resume]")
    assert page.inner_text("#runactions button[data-act=run-resume]") == page.evaluate("t('run.resume')")
    page.click("#runclose") if page.locator("#runclose").count() else page.keyboard.press("Escape")
    page.wait_for_selector("#runpanel", state="hidden")

    _goto(page, fabrikant_url, request_id)
    page.on("dialog", lambda d: d.accept())
    page.click("#inbox .drresume button[data-act=run-resume]")

    _wait_for_run(rec["id"], "pass")
    page.wait_for_function("!document.querySelector('#inbox .drresume')")


def test_no_resume_while_the_request_is_pending_and_the_note_label_warns(page, fabrikant_url, gated):
    _rec, request_id = gated
    _goto(page, fabrikant_url, request_id)
    assert page.locator("#inbox .drresume").count() == 0
    assert page.inner_text("#inbox label[for=dr-note]") == page.evaluate("t('inbox.noteLabel')")
    assert "next attempt" in page.evaluate("i18n.catalogs.en['inbox.noteLabel']")


@pytest.fixture
def checked_gate(fabrikant_home, monkeypatch):
    """A merge-gate request stored with a check snapshot; the stale check is stubbed."""
    from fabrikant.decisions import model, step_run, store
    from fabrikant.decisions.model import DecisionRequest

    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.setattr(step_run.StepRun, "stale_reason", lambda self, req: "")
    head = "a" * 40

    def make(head_checks: dict) -> str:
        subject = step_run.StepRun().validate(
            {
                "run_id": "20260103T000000Z-merge",
                "loop": "develop",
                "step": "merge",
                "step_index": 4,
                "gate": "approval",
                "head_sha": head,
                "head_checks": head_checks,
            },
            project=PROJECT,
            run_id="20260103T000000Z-merge",
        )
        req = DecisionRequest(
            id=model.new_request_id(),
            kind="step_run",
            source="run:20260103T000000Z-merge",
            subject=subject,
            requested_by="run:20260103T000000Z-merge",
            requested_at="2026-01-03T00:00:00.000000Z",
            project=PROJECT,
            run_id="20260103T000000Z-merge",
        )
        return store.decision_store().insert(req).id

    return make, head


def test_a_merge_gate_page_shows_the_stored_check_snapshot_and_head(page, fabrikant_url, checked_gate):
    make, head = checked_gate
    request_id = make(
        {
            "head_sha": head,
            "checks": [
                {"name": "build", "state": "green"},
                {"name": "lint", "state": "pending"},
                {"name": "test", "state": "red"},
                {"name": "deploy", "state": "not_started"},
                {"name": "skipped", "state": "neutral"},
            ],
        }
    )
    _goto(page, fabrikant_url, request_id)
    text = page.inner_text("#inbox .srchecks")
    assert head in text
    assert "build" in text and page.evaluate("t('inbox.checkState.green')") in text
    assert "test" in text and page.evaluate("t('inbox.checkState.red')") in text
    assert "lint" in text and page.evaluate("t('inbox.checkState.pending')") in text
    assert "deploy" in text and page.evaluate("t('inbox.checkState.not_started')") in text
    assert "skipped" in text and page.evaluate("t('inbox.checkState.neutral')") in text


def test_a_merge_gate_page_says_when_the_check_state_is_unavailable(page, fabrikant_url, checked_gate):
    make, head = checked_gate
    request_id = make({"head_sha": head, "unavailable": True})
    _goto(page, fabrikant_url, request_id)
    text = page.inner_text("#inbox .srchecks")
    assert head in text and page.evaluate("t('inbox.headChecksUnavailable')") in text


def test_a_merge_gate_page_says_when_no_required_checks_are_reported(page, fabrikant_url, checked_gate):
    make, head = checked_gate
    request_id = make({"head_sha": head, "checks": []})
    _goto(page, fabrikant_url, request_id)
    text = page.inner_text("#inbox .srchecks")
    assert head in text and page.evaluate("t('inbox.headChecksNone')") in text


def test_a_merge_gate_page_marks_a_changed_head_and_checks(page, fabrikant_url, checked_gate, monkeypatch):
    from fabrikant.decisions import step_run as step_run_mod

    make, head = checked_gate
    new_head = "b" * 40
    request_id = make({"head_sha": head, "checks": [{"name": "build", "state": "red"}]})
    monkeypatch.setattr(
        step_run_mod,
        "live_check_change",
        lambda _req: {
            "head": {"snapshot": head, "current": new_head},
            "checks": [
                {"name": "build", "snapshot": "red", "current": "green"},
                {"name": "new", "snapshot": None, "current": "pending"},
                {"name": "old", "snapshot": "neutral", "current": None},
            ],
        },
    )
    _goto(page, fabrikant_url, request_id)
    text = page.inner_text("#inbox .srchecks")
    js = f"t('inbox.headChecksChangedHead', {{snapshot: {head!r}, current: {new_head!r}}})"
    assert page.evaluate("t('inbox.headChecksChangedTitle')") in text
    assert page.evaluate(js) in text
    assert (
        page.evaluate(
            "t('inbox.headChecksChangedCheck', {name: 'build', snapshot: t('inbox.checkState.red'), current: t('inbox.checkState.green')})"
        )
        in text
    )
    assert (
        page.evaluate("t('inbox.headChecksChangedAppeared', {name: 'new', current: t('inbox.checkState.pending')})")
        in text
    )
    assert (
        page.evaluate("t('inbox.headChecksChangedDisappeared', {name: 'old', snapshot: t('inbox.checkState.neutral')})")
        in text
    )
    assert page.evaluate("i18n.catalogs.en['inbox.headChecksChangedTitle']") == "Changed since this request was made:"
    assert page.evaluate("i18n.catalogs.de['inbox.headChecksChangedTitle']") == "Seit dieser Anfrage geändert:"
