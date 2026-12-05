# ruff: noqa: F811  (fixtures imported from test_server_api / test_auth)
"""Approvals inbox: the item model and GET /api/approvals (ADR proposal 0078, decision 10)."""

from __future__ import annotations

import json

import pytest
from helpers import put_run
from test_auth import _login, local_url  # noqa: F401
from test_server_api import APPROVAL_RUN_ID, _req, fabrikant_home, fabrikant_url  # noqa: F401

from fabrikant import auth, inbox, specs
from fabrikant import spec_proposals as sp
from fabrikant.decisions import model, store
from fabrikant.decisions.model import DecisionRequest
from fabrikant.runmodel import DecisionStatus

APPROVALS = "/api/approvals"
WAITING_RUN_ID = "20240103T000000Z-other-push"
NEW_LOOP = {"steps": [{"type": "shell", "cmd": "echo hi"}]}


def _request(project: str = "other", at: str = "2024-01-04T00:00:00.000000Z", **kw) -> DecisionRequest:
    """A git_push request stored as is (the kind's validation needs a repository: see test_git_push_requests)."""
    return store.decision_store().insert(
        DecisionRequest(
            id=model.new_request_id(),
            kind="git_push",
            source=f"run:{WAITING_RUN_ID}",
            subject={"branch": "fix-7", "message": "<b>ci</b>", "patch": "diff --git a/x b/x\n"},
            requested_by=f"run:{WAITING_RUN_ID}",
            requested_at=at,
            project=project,
            run_id=WAITING_RUN_ID,
            **kw,
        )
    )


@pytest.fixture
def two_projects(fabrikant_home):
    """A second project ``other`` with a run waiting on a decision request, next to ``uitest``'s run gate."""
    (fabrikant_home / "projects" / "other.fabrikant.yaml").write_text(
        f"name: other\nroot: {fabrikant_home}\nloops:\n  d:\n    triggers:\n      - {{type: manual}}\n"
        '    steps:\n      - {type: shell, name: a, cmd: "true"}\n'
    )
    req = _request()
    put_run(
        "other",
        {
            "id": WAITING_RUN_ID,
            "project": "other",
            "loop": "d",
            "status": "needs_approval",
            "trigger": "on_issue:#7",
            "started": "2024-01-03T00:00:00Z",
            "waiting_step": "push",
            "approval": {"reason": "gate", "step": "push", "decision_request": req.id},
        },
    )
    return req


def _propose(home, project="uitest"):
    path = home / "projects" / f"{project}.fabrikant.yaml"
    return sp.propose(project, {"loops": {"newloop": NEW_LOOP}}, specs.spec_hash(path), "mcp-agent")


# ------------------------------------------------------------------ model
def test_run_item_run_gate_summary_and_fields():
    item = inbox.run_item(
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "started": "2024-01-01T00:00:00Z",
            "trigger": "manual",
            "approval": {"reason": "step", "step": "pr", "condition": "label = x", "why": "because", "what": "w"},
            "approval_queued": "2024-01-01T00:01:00Z",
        }
    )
    assert (item.id, item.kind, item.link) == ("run:r1", "run_gate", "#/requests/run:r1")
    assert (item.project, item.loop, item.step, item.reason, item.run_id) == ("p", "l", "pr", "step", "r1")
    assert item.summary == "label = x · because"  # why wins over what, like the project view
    assert item.requested_by == "manual" and item.queued is True and item.stale is None
    assert item.actions == ("approve", "reject")


def test_run_item_tolerates_broken_approval():
    item = inbox.run_item({"id": "r", "approval": "garbage", "started": 42, "waiting_step": None})
    assert item.kind == "run_gate"
    assert (item.project, item.requested_at, item.step, item.summary) == (None, "", "", "")


def test_proposal_item_stale_and_unknown(tmp_path):
    spec = tmp_path / "s.yaml"
    spec.write_text("a")
    pr = sp.SpecProposal(id="x", project="p", base_hash=specs.spec_hash(spec), patch={}, proposed_by="m", created="c")
    assert inbox.proposal_item(pr, spec).stale is False
    assert inbox.proposal_item(pr, spec).id == "proposal:x"
    spec.write_text("b")
    assert inbox.proposal_item(pr, spec).stale is True
    assert inbox.proposal_item(pr, None).stale is None
    assert inbox.proposal_item(pr, tmp_path / "gone.yaml").stale is None


def test_request_item_open_and_decided(fabrikant_home):
    req = _request()
    item = inbox.request_item(req)
    assert (item.id, item.kind, item.status, item.link) == (req.id, "git_push", "pending", f"#/requests/{req.id}")
    assert item.actions == ("approve", "reject") and "fix-7" in item.summary
    decided = store.decision_store().transition(req.id, DecisionStatus.REJECTED, decided_by="ann", note="why not")
    past = inbox.request_item(decided)
    assert past.actions == () and (past.decided_by, past.note, past.status) == ("ann", "why not", "rejected")


def test_open_items_kinds_projects_and_order(fabrikant_home, two_projects):
    pr = _propose(fabrikant_home)
    items = inbox.open_items()
    # The run that waits on the request is listed as the request, not as a run gate.
    assert [(i.kind, i.id) for i in items] == [
        ("run_gate", f"run:{APPROVAL_RUN_ID}"),
        ("git_push", two_projects.id),
        ("spec_proposal", f"proposal:{pr.id}"),
    ]  # longest-waiting first, across the time formats
    assert items[2].stale is False and items[2].requested_by == "mcp-agent"
    assert [i.id for i in inbox.open_items("other")] == [two_projects.id]
    assert [i.id for i in inbox.open_items(kind="git_push")] == [two_projects.id]
    assert [i.id for i in inbox.open_items(kind="spec_proposal")] == [f"proposal:{pr.id}"]
    assert inbox.open_items("other", "spec_proposal") == []


# ------------------------------------------------------------------ endpoint
def test_get_approvals_lists_all_kinds(fabrikant_url, fabrikant_home, two_projects):
    _propose(fabrikant_home)
    status, body, _ = _req(fabrikant_url + APPROVALS)
    assert status == 200
    data = json.loads(body)
    assert data["count"] == 3 and data["next_cursor"] is None
    assert [i["kind"] for i in data["items"]] == ["run_gate", "git_push", "spec_proposal"]
    assert {i["project"] for i in data["items"]} == {"uitest", "other"}
    assert "<b>ci</b>" in body and "diff --git" not in body  # the subject stays out of the list


def test_get_approvals_filters_and_rejects_unknown_kind(fabrikant_url, two_projects):
    data = json.loads(_req(f"{fabrikant_url}{APPROVALS}?project=other&kind=git_push")[1])
    assert [i["id"] for i in data["items"]] == [two_projects.id]
    status, body, _ = _req(f"{fabrikant_url}{APPROVALS}?kind=nope")
    assert status == 400 and "nope" in json.loads(body)["error"]


def test_get_approvals_past_decisions_newest_first_paged(fabrikant_url, two_projects):
    older = _request(at="2024-01-05T00:00:00.000000Z")
    ds = store.decision_store()
    ds.transition(two_projects.id, DecisionStatus.REJECTED, decided_by="ann", note="no", decided_at="t1")
    ds.transition(older.id, DecisionStatus.WITHDRAWN, decided_by="run:x")

    data = json.loads(_req(f"{fabrikant_url}{APPROVALS}?status=rejected,withdrawn&limit=1")[1])
    assert [i["id"] for i in data["items"]] == [older.id] and data["next_cursor"]
    rest = json.loads(_req(f"{fabrikant_url}{APPROVALS}?status=rejected,withdrawn&cursor={data['next_cursor']}")[1])
    item = rest["items"][0]
    assert (item["id"], item["decided_by"], item["note"], item["actions"]) == (two_projects.id, "ann", "no", [])
    assert json.loads(_req(f"{fabrikant_url}{APPROVALS}")[1])["count"] == 1  # only uitest's run gate is open
    assert _req(f"{fabrikant_url}{APPROVALS}?status=nope")[0] == 400


def test_get_approvals_needs_a_session(local_url):
    assert _req(local_url + APPROVALS)[0] == 401
    viewer = _login(local_url, auth.VIEWER)
    status, body, _ = _req(local_url + APPROVALS, headers=viewer)
    assert status == 200 and json.loads(body)["count"] == 1


@pytest.mark.run_stores("json")
def test_json_store_still_lists_run_gates(fabrikant_url):
    data = json.loads(_req(fabrikant_url + APPROVALS)[1])
    assert [i["id"] for i in data["items"]] == [f"run:{APPROVAL_RUN_ID}"]
