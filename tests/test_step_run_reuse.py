"""A retry reuses an approved PR run gate while the reviewed head is unchanged (#745)."""

from __future__ import annotations

import pytest
from helpers import put_run

from fabrikant import chat
from fabrikant.cli import _wake_sync
from fabrikant.decisions import api as decision_api
from fabrikant.decisions import service, step_run, store
from fabrikant.decisions.model import Actor
from fabrikant.engine import run_loop
from fabrikant.runs import get_run
from fabrikant.steps.pr_merge import record_update_branch, update_branch_edges

PROJECT = "rr"
OPERATOR = Actor.human("ann", "operator")
A = "a" * 40
B = "b" * 40
C = "c" * 40


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.delenv("FABRIKANT_URL", raising=False)
    monkeypatch.setattr(chat, "wake_waiting_run", _wake_sync)


@pytest.fixture
def project(monkeypatch, runs_dir, projects_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / f"{PROJECT}.fabrikant.yaml").write_text(
        f"""name: {PROJECT}
root: {root}
github: o/r
loops:
  pr_gated:
    triggers: [{{type: on_pr, repo: o/r}}]
    steps:
      - {{name: check, type: shell, cmd: "echo check"}}
      - name: signoff
        type: shell
        cmd: "echo signed"
        approval: true
  issue_gated:
    triggers: [{{type: on_issue, repo: o/r}}]
    steps:
      - name: signoff
        type: shell
        cmd: "echo signed"
        approval: true
"""
    )


def _vars(head: str = A) -> dict:
    return {"pr_number": "42", "pr_url": "https://github.com/o/r/pull/42", "pr_title": "T", "pr_head_sha": head}


def _run(run_id: str, *, head: str = A, retry_of: str = "") -> dict:
    return run_loop(
        PROJECT,
        "pr_gated",
        trigger=f"on_pr:#42@{head}",
        initial_vars=_vars(head),
        run_id=run_id,
        attempt=1 if retry_of else 0,
        retry_of=retry_of,
        chain_key="pr:o/r#42",
    )


def _respond(request_id: str, response: str, note: str | None = None) -> None:
    decision_api.respond_payload(
        request_id, {"response": response, **({"note": note} if note else {})}, OPERATOR, _wake_sync
    )


def _requests() -> list:
    return store.decision_store().list(store.Query(kind=step_run.KIND, project=PROJECT, limit=50)).items


def test_an_approved_gate_is_reused_on_a_retry_for_the_same_head(project):
    first = _run("r1")
    assert first["status"] == "needs_approval"
    request_id = first["approval"]["decision_request"]
    assert service.get(request_id).subject["head_sha"] == A
    _respond(request_id, "approve", "keep it")
    assert get_run("r1", PROJECT)["status"] == "pass"

    retry = _run("r2", retry_of="r1")

    assert retry["status"] == "pass" and retry["approved_by"] == "ann"
    assert retry["vars"]["decision_note"] == "keep it"
    assert [r.id for r in _requests()] == [request_id]


def test_a_pushed_head_invalidates_the_approval_and_opens_a_new_request(project):
    first = _run("r1")
    _respond(first["approval"]["decision_request"], "approve")
    retry = _run("r2", head=B, retry_of="r1")

    assert retry["status"] == "needs_approval"
    ids = [r.id for r in _requests()]
    assert len(ids) == 2 and retry["approval"]["decision_request"] == ids[-1]
    assert service.get(ids[-1]).subject["head_sha"] == B


def test_a_head_created_by_update_branch_keeps_the_approval(project):
    first = _run("r1")
    _respond(first["approval"]["decision_request"], "approve")
    rec = get_run("r1", PROJECT)
    assert rec is not None
    rec["vars"]["pr_update_branch_edges"] = f"{A}>{B}"
    put_run(PROJECT, rec)

    retry = _run("r2", head=B, retry_of="r1")

    assert retry["status"] == "pass"
    assert len(_requests()) == 1


def test_a_foreign_commit_before_update_branch_still_invalidates_the_approval(project):
    first = _run("r1")
    _respond(first["approval"]["decision_request"], "approve")
    rec = get_run("r1", PROJECT)
    assert rec is not None
    rec["vars"]["pr_update_branch_edges"] = f"{C}>{B}"  # update-branch of someone else's head C, not the approved A
    put_run(PROJECT, rec)

    retry = _run("r2", head=B, retry_of="r1")

    assert retry["status"] == "needs_approval"
    assert len(_requests()) == 2


def test_a_rejected_gate_is_never_reused(project):
    first = _run("r1")
    _respond(first["approval"]["decision_request"], "reject", "not yet")
    retry = _run("r2", retry_of="r1")

    assert retry["status"] == "needs_approval"
    assert len(_requests()) == 2
    assert retry["vars"].get("decision_note") == "not yet"


def test_a_gate_not_bound_to_a_pr_keeps_opening_a_request_each_attempt(project):
    vars_ = {"issue_number": "7"}
    first = run_loop(PROJECT, "issue_gated", trigger="on_issue:#7", initial_vars=vars_, run_id="i1")
    _respond(first["approval"]["decision_request"], "approve")
    retry = run_loop(
        PROJECT,
        "issue_gated",
        trigger="on_issue:#7",
        initial_vars=vars_,
        run_id="i2",
        attempt=1,
        retry_of="i1",
        chain_key="issue:o/r#7",
    )

    assert retry["status"] == "needs_approval"
    assert len([r for r in _requests() if r.subject.get("loop") == "issue_gated"]) == 2


def test_update_branch_edges_round_trip():
    ctx: dict = {}
    record_update_branch(ctx, A, B)
    record_update_branch(ctx, A, B)
    record_update_branch(ctx, B, C)
    record_update_branch(ctx, C, C)
    assert update_branch_edges(ctx["pr_update_branch_edges"]) == [(A, B), (B, C)]
    assert update_branch_edges("") == []
    assert update_branch_edges("bad") == []
