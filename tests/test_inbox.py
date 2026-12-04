# ruff: noqa: F811  (fixtures imported from test_server_api / test_auth)
"""Approvals inbox: the item model and GET /api/approvals (ADR proposal 0078)."""

from __future__ import annotations

import json

import pytest
from helpers import put_run
from test_auth import _login, local_url  # noqa: F401
from test_server_api import APPROVAL_RUN_ID, _req, fabrikant_home, fabrikant_url  # noqa: F401

from fabrikant import auth, inbox, specs
from fabrikant import spec_proposals as sp

# Run records live in the run store: every test runs on each backend (see conftest).
pytestmark = pytest.mark.run_stores

APPROVALS = "/api/approvals"
PUSH_RUN_ID = "20240103T000000Z-other-push"
SHA = "0123456789abcdef0123456789abcdef01234567"
DIFF = "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n+<script>x</script>\n"
NEW_LOOP = {"steps": [{"type": "shell", "cmd": "echo hi"}]}


@pytest.fixture
def two_projects(fabrikant_home):
    """A second project ``other`` with a push gate, next to ``uitest``'s run gate."""
    (fabrikant_home / "projects" / "other.fabrikant.yaml").write_text(
        f"name: other\nroot: {fabrikant_home}\nloops:\n  d:\n    triggers:\n      - {{type: manual}}\n"
        '    steps:\n      - {type: shell, name: a, cmd: "true"}\n'
    )
    put_run(
        "other",
        {
            "id": PUSH_RUN_ID,
            "project": "other",
            "loop": "d",
            "status": "needs_approval",
            "trigger": "on_issue:#7",
            "started": "2024-01-03T00:00:00Z",
            "waiting_step": "push",
            "approval": {"reason": "gate", "step": "push", "push_branch": "fix-7", "push_sha": SHA, "diff": DIFF},
        },
    )
    return fabrikant_home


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
    assert item.kind is inbox.InboxKind.RUN_GATE
    assert (item.project, item.loop, item.step, item.reason) == ("p", "l", "pr", "step")
    assert item.summary == "label = x · because"  # why wins over what, like the project view
    assert item.requested_by == "manual" and item.queued is True and item.stale is None


def test_run_item_push_gate_without_diff():
    item = inbox.run_item({"id": "r", "project": "p", "approval": {"push_branch": "b", "push_sha": SHA, "diff": DIFF}})
    assert item.kind is inbox.InboxKind.PUSH_GATE
    assert item.summary == f"b @ {SHA[:12]}"
    assert "diff" not in json.dumps(item.to_dict())


def test_run_item_tolerates_broken_approval():
    item = inbox.run_item({"id": "r", "approval": "garbage", "started": 42, "waiting_step": None})
    assert item.kind is inbox.InboxKind.RUN_GATE
    assert (item.project, item.created, item.step, item.summary) == (None, "", "", "")


def test_proposal_item_stale_and_unknown(tmp_path):
    spec = tmp_path / "s.yaml"
    spec.write_text("a")
    pr = sp.SpecProposal(id="x", project="p", base_hash=specs.spec_hash(spec), patch={}, proposed_by="m", created="c")
    assert inbox.proposal_item(pr, spec).stale is False
    spec.write_text("b")
    assert inbox.proposal_item(pr, spec).stale is True
    assert inbox.proposal_item(pr, None).stale is None
    assert inbox.proposal_item(pr, tmp_path / "gone.yaml").stale is None


def test_pending_items_kinds_projects_and_order(two_projects):
    pr = _propose(two_projects)
    items = inbox.pending_items()
    assert [(i.kind, i.id) for i in items] == [
        (inbox.InboxKind.RUN_GATE, APPROVAL_RUN_ID),
        (inbox.InboxKind.PUSH_GATE, PUSH_RUN_ID),
        (inbox.InboxKind.SPEC_PROPOSAL, pr.id),
    ]  # longest-waiting first
    assert items[2].stale is False and items[2].requested_by == "mcp-agent"
    assert [i.id for i in inbox.pending_items("other")] == [PUSH_RUN_ID]
    assert [i.id for i in inbox.pending_items(kind=inbox.InboxKind.PUSH_GATE)] == [PUSH_RUN_ID]
    assert [i.id for i in inbox.pending_items(kind=inbox.InboxKind.SPEC_PROPOSAL)] == [pr.id]
    assert inbox.pending_items("other", inbox.InboxKind.SPEC_PROPOSAL) == []


# ------------------------------------------------------------------ endpoint
def test_get_approvals_lists_all_kinds(fabrikant_url, two_projects):
    _propose(two_projects)
    status, body, _ = _req(fabrikant_url + APPROVALS)
    assert status == 200
    data = json.loads(body)
    assert data["count"] == 3
    assert [i["kind"] for i in data["items"]] == ["run_gate", "push_gate", "spec_proposal"]
    assert {i["project"] for i in data["items"]} == {"uitest", "other"}
    assert "<script>" not in body  # the push diff stays out of the list


def test_get_approvals_filters_and_rejects_unknown_kind(fabrikant_url, two_projects):
    data = json.loads(_req(f"{fabrikant_url}{APPROVALS}?project=other&kind=push_gate")[1])
    assert [i["id"] for i in data["items"]] == [PUSH_RUN_ID]
    status, body, _ = _req(f"{fabrikant_url}{APPROVALS}?kind=nope")
    assert status == 400 and "nope" in json.loads(body)["error"]


def test_get_approvals_needs_a_session(local_url):
    assert _req(local_url + APPROVALS)[0] == 401
    viewer = _login(local_url, auth.VIEWER)
    status, body, _ = _req(local_url + APPROVALS, headers=viewer)
    assert status == 200 and json.loads(body)["count"] == 1
