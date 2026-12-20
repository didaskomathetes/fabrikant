"""A retry reuses an approved PR run gate while the reviewed head is unchanged (#745)."""

from __future__ import annotations

import pytest
from helpers import put_run

from fabrikant import cancellation, chat, engine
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
  dynamic_gated:
    triggers: [{{type: on_pr, repo: o/r}}]
    steps:
      - {{name: gate, type: human_gate, repo: o/r}}
      - {{name: merge, type: shell, cmd: "echo merged"}}
  tiered:
    tier: 2
    triggers: [{{type: on_pr, repo: o/r}}]
    steps:
      - {{name: work, type: shell, cmd: "echo work"}}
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
    assert retry["vars"]["pr_approved_head_sha"] == B  # the edge-reached head, not the pre-update head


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


def test_a_head_reached_by_chained_update_branch_merges_keeps_the_approval(project):
    first = _run("r1")
    _respond(first["approval"]["decision_request"], "approve")
    rec = get_run("r1", PROJECT)
    assert rec is not None
    rec["vars"]["pr_update_branch_edges"] = f"{A}>{B},{B}>{C}"
    put_run(PROJECT, rec)

    retry = _run("r2", head=C, retry_of="r1")

    assert retry["status"] == "pass"
    assert len(_requests()) == 1
    assert retry["vars"]["pr_approved_head_sha"] == C


def test_a_retry_without_a_predecessor_record_opens_a_fresh_request(project):
    retry = _run("r2", retry_of="missing")

    assert retry["status"] == "needs_approval"
    assert len(_requests()) == 1


def test_an_unreadable_predecessor_record_keeps_the_same_head_approval(project, monkeypatch):
    first = _run("r1")
    _respond(first["approval"]["decision_request"], "approve")
    real = engine.get_run

    def flaky(run_id: str, project: str | None = None):
        if run_id == "r1":
            raise RuntimeError("store down")
        return real(run_id, project)

    monkeypatch.setattr(engine, "get_run", flaky)
    retry = _run("r2", retry_of="r1")

    assert retry["status"] == "pass"
    assert len(_requests()) == 1


def test_a_failed_approval_lookup_opens_a_fresh_gate_request(project, monkeypatch):
    first = _run("r1")
    _respond(first["approval"]["decision_request"], "approve")

    def boom(*args, **kwargs):
        raise RuntimeError("decision store down")

    monkeypatch.setattr(step_run, "reusable_approval", boom)
    retry = _run("r2", retry_of="r1")

    assert retry["status"] == "needs_approval"
    assert len(_requests()) == 2


def test_reusable_approval_requires_a_valid_start(project):
    assert step_run.reusable_approval(PROJECT, {"head_sha": A}, run_id="r2", started="not-a-date") is None


def test_reusable_approval_ignores_a_decision_for_another_pr(project):
    first = _run("r1")
    req = service.get(first["approval"]["decision_request"])
    _respond(req.id, "approve")

    other_pr = {**req.subject, "pr": "https://github.com/o/r/pull/99"}

    assert step_run.reusable_approval(PROJECT, other_pr, run_id="r9", started="9999-01-01T00:00:00+00:00") is None


def test_a_dynamic_gate_is_reused_on_a_retry_for_the_same_head(project, monkeypatch):
    def _gate(ctx, step, emit):
        if ctx.get("human_gate_passed") == "true":
            return {"ok": True, "summary": "approved", "agent_session": f"sess-{ctx['run_id']}"}
        ctx["human_gate_passed"] = "true"
        return {
            "ok": True,
            "needs_approval": True,
            "approval": {"reason": "criticality", "what": "Critical: schema change"},
            "summary": "critical",
        }

    monkeypatch.setattr(engine, "_step_human_gate", _gate)
    first = run_loop(
        PROJECT,
        "dynamic_gated",
        trigger=f"on_pr:#42@{A}",
        initial_vars=_vars(A),
        run_id="d1",
        chain_key="pr:o/r#42",
    )
    assert first["status"] == "needs_approval"
    _respond(first["approval"]["decision_request"], "approve")
    assert get_run("d1", PROJECT)["status"] == "pass"

    retry = run_loop(
        PROJECT,
        "dynamic_gated",
        trigger=f"on_pr:#42@{A}",
        initial_vars=_vars(A),
        run_id="d2",
        attempt=1,
        retry_of="d1",
        chain_key="pr:o/r#42",
    )

    assert retry["status"] == "pass" and retry["approved_by"] == "ann"
    assert len(_requests()) == 1


def test_a_tier_gate_is_reused_on_a_retry_for_the_same_head(project):
    first = run_loop(
        PROJECT,
        "tiered",
        trigger=f"on_pr:#42@{A}",
        initial_vars=_vars(A),
        run_id="t1",
        chain_key="pr:o/r#42",
    )
    assert first["status"] == "needs_approval" and first["waiting_step"] == "tier-approval"
    _respond(first["approval"]["decision_request"], "approve")
    assert get_run("t1", PROJECT)["status"] == "pass"

    retry = run_loop(
        PROJECT,
        "tiered",
        trigger=f"on_pr:#42@{A}",
        initial_vars=_vars(A),
        run_id="t2",
        attempt=1,
        retry_of="t1",
        chain_key="pr:o/r#42",
    )

    assert retry["status"] == "pass"
    assert len(_requests()) == 1
    assert all(s.get("name") != "tier-approval" and s.get("status") != "waiting" for s in retry["steps"])


def test_a_manual_gate_on_a_pr_reads_and_binds_the_head_when_it_opens(project, monkeypatch):
    class _Provider:
        def get_pr(self, repo, number):
            assert (repo, number) == ("o/r", 42)
            return type("PR", (), {"head_sha": A})()

    monkeypatch.setattr(engine.hosting, "get_provider", lambda repo, spec=None: _Provider())
    rec = run_loop(PROJECT, "pr_gated", trigger="manual", initial_vars={"pr_number": "42"}, run_id="m1")

    assert rec["status"] == "needs_approval"
    subject = service.get(rec["approval"]["decision_request"]).subject
    assert subject["head_sha"] == A and "approved_head_sha" not in subject
    assert subject["pr"] == "https://github.com/o/r/pull/42"
    _respond(rec["approval"]["decision_request"], "approve")
    approved = get_run("m1", PROJECT)
    assert approved is not None and approved["vars"]["pr_approved_head_sha"] == A
    assert approved["vars"]["pr_approved_head_number"] == "42"


def test_a_manual_gate_with_only_a_pr_url_reads_and_binds_the_head(project, monkeypatch):
    class _Provider:
        def get_pr(self, repo, number):
            assert (repo, number) == ("o/r", 42)
            return type("PR", (), {"head_sha": A})()

    monkeypatch.setattr(engine.hosting, "get_provider", lambda repo, spec=None: _Provider())
    url = "https://github.com/o/r/pull/42"
    rec = run_loop(PROJECT, "pr_gated", trigger="manual", initial_vars={"pr_url": url}, run_id="m2url")

    assert rec["status"] == "needs_approval"
    subject = service.get(rec["approval"]["decision_request"]).subject
    assert subject["head_sha"] == A and subject["pr"] == url
    _respond(rec["approval"]["decision_request"], "approve")
    approved = get_run("m2url", PROJECT)
    assert approved is not None and approved["vars"]["pr_approved_head_sha"] == A
    assert approved["vars"]["pr_approved_head_number"] == "42"


@pytest.mark.parametrize("head_or_error", [RuntimeError("host down"), ""])
def test_a_gate_fails_closed_when_the_pr_head_cannot_be_read(project, monkeypatch, head_or_error):
    class _Provider:
        def get_pr(self, repo, number):
            if isinstance(head_or_error, Exception):
                raise head_or_error
            return type("PR", (), {"head_sha": head_or_error})()

    monkeypatch.setattr(engine.hosting, "get_provider", lambda repo, spec=None: _Provider())
    rec = run_loop(PROJECT, "pr_gated", trigger="manual", initial_vars={"pr_number": "42"}, run_id="m3")

    assert rec["status"] == "error" and rec["failure_kind"] == "transient"
    assert "decision_request" not in (rec.get("approval") or {})
    assert _requests() == []


def test_the_approved_head_is_bound_in_the_run_after_the_gate(project):
    first = _run("r1")
    _respond(first["approval"]["decision_request"], "approve")
    rec = get_run("r1", PROJECT)
    assert rec is not None
    assert rec["vars"]["pr_approved_head_sha"] == A
    assert rec["vars"]["pr_approved_head_number"] == "42"


def test_a_reused_approval_also_binds_the_approved_head(project):
    first = _run("r1")
    _respond(first["approval"]["decision_request"], "approve")
    retry = _run("r2", retry_of="r1")
    assert retry["status"] == "pass"
    rec = get_run("r2", PROJECT)
    assert rec is not None
    assert rec["vars"]["pr_approved_head_sha"] == A
    assert rec["vars"]["pr_approved_head_number"] == "42"


def test_gate_pr_number_prefers_the_gate_link_over_the_mutable_pr_number(project):
    ctx = {"pr_number": "99", "pr_url": "https://github.com/o/r/pull/98"}
    assert engine._gate_pr_number(ctx, "https://github.com/o/r/pull/42") == "42"
    assert engine._gate_pr_number(ctx) == "98"
    assert engine._gate_pr_number({"pr_number": "42"}) == "42"
    assert engine._gate_pr_number({"pr_number": "x"}) == ""


def test_a_mutable_pr_number_does_not_move_the_lookup_or_binding(project, monkeypatch):
    class _Provider:
        def get_pr(self, repo, number):
            assert (repo, number) == ("o/r", 42)
            return type("PR", (), {"head_sha": A})()

    monkeypatch.setattr(engine.hosting, "get_provider", lambda repo, spec=None: _Provider())
    url = "https://github.com/o/r/pull/42"
    rec = run_loop(
        PROJECT,
        "pr_gated",
        trigger="manual",
        initial_vars={"pr_number": "99", "pr_url": url},
        run_id="m-mismatch",
    )
    assert rec["status"] == "needs_approval"
    _respond(rec["approval"]["decision_request"], "approve")
    approved = get_run("m-mismatch", PROJECT)
    assert approved is not None
    assert approved["vars"]["pr_approved_head_sha"] == A
    assert approved["vars"]["pr_approved_head_number"] == "42"


def test_a_pr_url_on_a_spec_without_github_fails_closed(projects_dir, tmp_path, runs_dir):
    root = tmp_path / "nogithub-root"
    root.mkdir()
    (projects_dir / "nogh.fabrikant.yaml").write_text(
        f"""name: nogh
root: {root}
loops:
  gated:
    steps:
      - name: signoff
        type: shell
        cmd: "echo signed"
        approval: true
"""
    )
    rec = run_loop(
        "nogh",
        "gated",
        trigger="manual",
        initial_vars={"pr_url": "https://github.com/o/r/pull/42"},
        run_id="n1",
    )
    assert rec["status"] == "error" and rec["failure_kind"] == "transient"
    assert "repository" in rec.get("error", "").lower()
    assert _requests() == []


def test_an_unparseable_pr_link_fails_closed(project, monkeypatch):
    rec = run_loop(
        PROJECT,
        "pr_gated",
        trigger="manual",
        initial_vars={"pr_url": "https://github.com/o/r/issues/not-a-pr"},
        run_id="m-unparsed",
    )
    assert rec["status"] == "error" and rec["failure_kind"] == "transient"
    assert "PR number" in rec.get("error", "")
    assert _requests() == []


def test_a_gate_without_pr_fields_stays_unbound(project):
    rec = run_loop(PROJECT, "issue_gated", trigger="on_issue:#7", initial_vars={"issue_number": "7"}, run_id="no-pr")
    assert rec["status"] == "needs_approval"
    assert "head_sha" not in service.get(rec["approval"]["decision_request"]).subject


def test_a_cancel_during_the_head_lookup_is_not_a_transient_error(monkeypatch):
    from types import SimpleNamespace

    from fabrikant.approval import ApprovalRequest

    class _Provider:
        def get_pr(self, repo, number):
            raise cancellation.RunCanceled()

    monkeypatch.setattr(engine.hosting, "get_provider", lambda repo, spec=None: _Provider())
    rn = SimpleNamespace(
        spec={"github": "o/r"},
        record={"loop": "pr_gated"},
        ctx={"pr_number": "42"},
        emit=lambda *a, **k: None,
    )
    approval = ApprovalRequest(reason="step", step="signoff", pr="https://github.com/o/r/pull/42")
    with pytest.raises(cancellation.RunCanceled):
        engine._resolve_gate_head(rn, approval)  # type: ignore[arg-type]


def test_a_tier_gate_reads_and_binds_the_head_and_reuses_it(project, monkeypatch):
    class _Provider:
        def get_pr(self, repo, number):
            assert (repo, number) == ("o/r", 42)
            return type("PR", (), {"head_sha": A})()

    monkeypatch.setattr(engine.hosting, "get_provider", lambda repo, spec=None: _Provider())
    first = run_loop(
        PROJECT,
        "tiered",
        trigger=f"on_pr:#42@{A}",
        initial_vars={"pr_number": "42"},
        run_id="tier-lookup",
        chain_key="pr:o/r#42",
    )
    assert first["status"] == "needs_approval" and first["waiting_step"] == "tier-approval"
    subject = service.get(first["approval"]["decision_request"]).subject
    assert subject["head_sha"] == A
    _respond(first["approval"]["decision_request"], "approve")
    approved = get_run("tier-lookup", PROJECT)
    assert approved is not None and approved["vars"]["pr_approved_head_sha"] == A
    assert approved["vars"]["pr_approved_head_number"] == "42"

    retry = run_loop(
        PROJECT,
        "tiered",
        trigger=f"on_pr:#42@{A}",
        initial_vars={"pr_number": "42"},
        run_id="tier-lookup-retry",
        attempt=1,
        retry_of="tier-lookup",
        chain_key="pr:o/r#42",
    )
    assert retry["status"] == "pass"
    assert len(_requests()) == 1
    rec = get_run("tier-lookup-retry", PROJECT)
    assert rec is not None and rec["vars"]["pr_approved_head_sha"] == A


def test_a_tier_gate_fails_closed_when_the_head_lookup_fails(project, monkeypatch):
    class _Provider:
        def get_pr(self, repo, number):
            raise RuntimeError("host down")

    monkeypatch.setattr(engine.hosting, "get_provider", lambda repo, spec=None: _Provider())
    rec = run_loop(PROJECT, "tiered", trigger="manual", initial_vars={"pr_number": "42"}, run_id="tier-fail")
    assert rec["status"] == "error" and rec["failure_kind"] == "transient"
    assert _requests() == []


def _write_approval_when_spec(projects_dir, tmp_path):
    root = tmp_path / "approval-when-root"
    root.mkdir()
    (projects_dir / "aw_pr.fabrikant.yaml").write_text(
        f"""name: aw_pr
root: {root}
github: o/r
loops:
  s:
    triggers: [{{type: on_pr, repo: o/r}}]
    steps:
      - name: gated
        type: shell
        cmd: "echo gated"
        approval_when:
          label: [close]
"""
    )


def test_an_approval_when_gate_reads_and_binds_the_head(projects_dir, tmp_path, runs_dir, monkeypatch):
    _write_approval_when_spec(projects_dir, tmp_path)

    class _Provider:
        def get_pr(self, repo, number):
            assert (repo, number) == ("o/r", 42)
            return type("PR", (), {"head_sha": A})()

    monkeypatch.setattr(engine.hosting, "get_provider", lambda repo, spec=None: _Provider())
    rec = run_loop(
        "aw_pr",
        "s",
        trigger="manual",
        initial_vars={"pr_number": "42", "label": "close"},
        run_id="aw-lookup",
    )
    assert rec["status"] == "needs_approval"
    assert service.get(rec["approval"]["decision_request"]).subject["head_sha"] == A
    _respond(rec["approval"]["decision_request"], "approve")
    approved = get_run("aw-lookup", "aw_pr")
    assert approved is not None and approved["vars"]["pr_approved_head_sha"] == A


def test_an_approval_when_gate_fails_closed_when_the_head_lookup_fails(projects_dir, tmp_path, runs_dir, monkeypatch):
    _write_approval_when_spec(projects_dir, tmp_path)

    class _Provider:
        def get_pr(self, repo, number):
            raise RuntimeError("host down")

    monkeypatch.setattr(engine.hosting, "get_provider", lambda repo, spec=None: _Provider())
    rec = run_loop(
        "aw_pr",
        "s",
        trigger="manual",
        initial_vars={"pr_number": "42", "label": "close"},
        run_id="aw-fail",
    )
    assert rec["status"] == "error" and rec["failure_kind"] == "transient"
    assert _requests() == []
