"""runstore: record → model (defaults, failure reasons), typed functions in runs,
write operations with preconditions via the SQL store (ADR 0034; the JSON backend is gone, #62)."""

import json
import threading
from typing import cast

import pytest
from helpers import put_run

from fabrikant import runs
from fabrikant.runmodel import ApprovalReason, RunStatus, StepStatus
from fabrikant.runstore import (
    PreconditionError,
    RecordError,
    RunStoreError,
    attempt_of,
    parse_run,
    valid_project,
    valid_run_id,
)


def _rec(**kw):
    return {"id": "r1", "project": "p", "loop": "l", "status": "pass", **kw}


def test_minimal_record_gets_documented_defaults():
    run = parse_run({"id": "r1", "status": "running"}, "p")
    assert (run.project, run.loop, run.trigger, run.note, run.started, run.finished) == ("p", "", "", "", "", "")
    assert run.steps == () and run.approval is None and dict(run.vars) == {}
    assert run.started_by is None and run.approved_by is None and run.rejected_by is None
    assert run.resumed is False and run.error == "" and run.approval_queued == ""
    assert run.retry_blocked is False and run.steps == ()


def test_directory_name_wins_over_record_project():
    assert parse_run({"id": "r1", "status": "running", "sandbox_image": "node@sha256:aaa"}, "p").sandbox_image == (
        "node@sha256:aaa"
    )
    assert parse_run({"id": "r1", "status": "running", "sandbox_image": 7}, "p").sandbox_image == ""
    assert parse_run(_rec(project="other"), "p").project == "p"
    assert parse_run(_rec(project="other")).project == "other"


@pytest.mark.parametrize(
    ("rec", "reason"),
    [
        ({"status": "pass", "project": "p"}, "id"),
        ({"id": "", "status": "pass", "project": "p"}, "id"),
        ({"id": 3, "status": "pass", "project": "p"}, "id"),
        ({"id": "r", "status": "pass"}, "project"),
        ({"id": "r", "project": "p", "status": "weird"}, "unknown status 'weird'"),
        ({"id": "r", "project": "p"}, "unknown status None"),
        ({"id": "r", "project": "p", "status": "pass", "steps": [{"name": "a"}]}, "Step 1"),
    ],
)
def test_unloadable_records_name_the_reason(rec, reason):
    with pytest.raises(RecordError, match=reason):
        parse_run(rec)


def test_wrongly_typed_fields_fall_back_to_defaults():
    run = parse_run(_rec(started=5, trigger=None, resumed="yes", vars={"a": 1, "b": [1], "c": "x"}, started_by=7))
    assert run.started == "" and run.trigger == "" and run.resumed is False
    assert dict(run.vars) == {"a": 1, "c": "x"} and run.started_by is None


def test_run_vars_is_read_only():
    """Run is frozen; vars is write-protected (MappingProxyType) — no shallow mutation."""
    run = parse_run(_rec(vars={"a": 1}))
    assert run.vars["a"] == 1
    # cast: the test checks precisely that the (typed-as-Mapping) view is not mutable at runtime.
    with pytest.raises(TypeError):
        cast(dict, run.vars)["x"] = 1
    with pytest.raises(TypeError):
        del cast(dict, run.vars)["a"]
    # Default (no vars field) is likewise write-protected.
    empty = parse_run(_rec())
    with pytest.raises(TypeError):
        cast(dict, empty.vars)["x"] = 1


def test_steps_usage_review_verify():
    run = parse_run(
        _rec(
            steps=[
                "broken",
                {
                    "name": "a",
                    "type": "agent",
                    "status": "pass",
                    "duration_s": 1.5,
                    "usage": {"model": "m", "total_tokens": 3, "cost_usd": 0.5, "prompt_tokens": True},
                },
                {
                    "name": "r",
                    "type": "pr_review",
                    "status": "fail",
                    "usage": None,
                    "output": "o",
                    "summary": "s",
                    "review": {
                        "verdict": "changes_requested",
                        "pr": "12",
                        "findings": [{"severity": "high", "text": "x"}, 1],
                    },
                },
                {"name": "v", "type": "verify", "status": "timeout", "verify": [{"name": "c", "ok": True}, "x"]},
                {"name": "w", "type": "shell", "status": "waiting", "review": {"pr": 4, "round": 2}},
            ]
        )
    )
    a, r, v, w = run.steps
    assert a.status is StepStatus.PASS and a.duration_s == 1.5
    assert a.usage and a.usage.total_tokens == 3 and a.usage.cost_usd == 0.5 and a.usage.prompt_tokens == 0
    assert r.usage is None and r.output == "o" and r.summary == "s"
    assert r.review and r.review.pr == 12 and r.review.round == 1 and len(r.review.findings) == 1
    assert r.review.findings[0].severity == "high"
    assert v.status is StepStatus.TIMEOUT and v.verify[0].ok and len(v.verify) == 1
    assert w.review and w.review.pr == 4 and w.review.round == 2
    assert parse_run(_rec(steps=[{"status": "pass", "review": {"pr": "x"}}])).steps[0].review.pr is None


def test_step_extra_records_parsed():
    """ADR 0097: the typed model carries a step's extra visible records as nested steps."""
    run = parse_run(
        _rec(
            steps=[
                {
                    "name": "test",
                    "type": "shell",
                    "status": "fail",
                    "failure_kind": "outcome",
                    "summary": "red",
                    "extra_records": [
                        {
                            "name": "test · retry 1",
                            "type": "shell",
                            "status": "pass",
                            "summary": "green",
                            "duration_s": 1,
                        }
                    ],
                },
                {"name": "u", "type": "shell", "status": "pass"},
            ]
        )
    )
    assert [e.name for e in run.steps[0].extra_records] == ["test · retry 1"]
    assert run.steps[0].extra_records[0].duration_s == 1.0
    assert run.steps[0].status is StepStatus.PASS and run.steps[0].summary == "green"
    assert run.steps[0].failure_kind is None
    assert run.steps[1].extra_records == ()


def test_step_extra_record_with_unknown_kind_loads_and_is_not_counted():
    from fabrikant.steprecords import is_fix_round

    run = parse_run(
        _rec(
            steps=[
                {
                    "name": "test",
                    "type": "shell",
                    "status": "pass",
                    "extra_records": [
                        {"name": "test · fix 1", "type": "agent", "status": "pass", "kind": "bogus"},
                        {"name": "test · retry 1", "type": "shell", "status": "pass"},
                    ],
                }
            ]
        )
    )
    extras = run.steps[0].extra_records
    assert [e.name for e in extras] == ["test · fix 1", "test · retry 1"]
    assert [e.kind for e in extras] == [None, None]
    assert not any(is_fix_round(e) for e in extras)


def test_step_extra_records_usage_sums_base_and_extras_once():
    """The typed step usage is the sum of its own (first) execution and every extra execution."""
    run = parse_run(
        _rec(
            steps=[
                {
                    "name": "review",
                    "type": "pr_review",
                    "status": "pass",
                    "usage": {
                        "model": "m",
                        "provider": "b",
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "total_tokens": 15,
                        "cost_usd": 0.1,
                        "cache_read_tokens": 2,
                    },
                    "extra_records": [
                        {
                            "name": "review · fix 1",
                            "type": "agent",
                            "status": "pass",
                            "usage": {
                                "provider": "b",
                                "prompt_tokens": 1,
                                "completion_tokens": 2,
                                "total_tokens": 3,
                                "cost_usd": 0.2,
                                "cache_write_tokens": 4,
                            },
                        },
                        {
                            "name": "review · round 2",
                            "type": "agent",
                            "status": "pass",
                            "usage": {
                                "model": "m",
                                "provider": "b",
                                "prompt_tokens": 4,
                                "completion_tokens": 1,
                                "cost_usd": 0.3,
                                "billing": "api",
                            },
                        },
                    ],
                },
                {
                    "name": "no-base-usage",
                    "type": "pr_review",
                    "status": "pass",
                    "extra_records": [
                        {
                            "name": "no-base-usage · round 2",
                            "type": "agent",
                            "status": "pass",
                            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "billing": "subscription"},
                        }
                    ],
                },
            ]
        )
    )
    own = run.steps[0].own_usage
    assert own is not None and own.cost_usd == pytest.approx(0.1) and own.total_tokens == 15
    u = run.steps[0].usage
    assert u is not None
    assert (u.model, u.provider, u.billing) == ("m", "b", "api")
    assert (u.prompt_tokens, u.completion_tokens, u.total_tokens) == (15, 8, 23)
    assert u.cost_usd == pytest.approx(0.6)
    assert (u.cache_read_tokens, u.cache_write_tokens) == (2, 4)
    # Without an own usage, the single extra usage is still exposed; unknown cost stays None.
    assert run.steps[1].own_usage is None
    only = run.steps[1].usage
    assert only is not None and (only.prompt_tokens, only.completion_tokens) == (2, 3)
    assert only.cost_usd is None and only.billing == "subscription"


def test_canceled_step_after_a_failed_retry_parses_as_canceled():
    """The read model keeps a cancel written after a failed retry authoritative (ADR 0098)."""
    run = parse_run(
        _rec(
            steps=[
                {
                    "name": "test",
                    "type": "shell",
                    "status": "canceled",
                    "summary": "canceled during fix",
                    "extra_records": [{"name": "test · retry 1", "type": "shell", "status": "fail", "summary": "red"}],
                }
            ]
        )
    )
    assert run.steps[0].status is StepStatus.CANCELED and run.steps[0].summary == "canceled during fix"
    assert run.steps[0].failure_kind is None


def test_approval_fields_and_reason_fallback():
    rec = _rec(status="needs_approval", waiting_step="tier-approval", approval={"tier": 2, "why": "w", "issue": "i"})
    run = parse_run(rec)
    assert run.approval and run.approval.reason is ApprovalReason.TIER and run.approval.tier == 2
    assert run.awaiting_tier_approval
    step = parse_run(_rec(approval={"reason": "bogus", "condition": "c", "tier": True}))
    assert step.approval and step.approval.reason is ApprovalReason.STEP and step.approval.tier is None
    assert step.approval.condition == "c"
    assert parse_run(_rec(approval={"reason": "gate"})).approval.reason is ApprovalReason.GATE  # type: ignore[union-attr]
    assert parse_run(_rec(approval="x")).approval is None


def test_runs_typed_readers():
    put_run("p", _rec(id="a", started="2026-01-01T00:00:00", status="needs_approval"))
    put_run("p", _rec(id="b", started="2026-01-02T00:00:00", status="needs_approval"))
    put_run("p", _rec(id="c", status="pass"))
    assert [r.id for r in runs.pending_approval_runs()] == ["b", "a"]
    assert runs.pending_approval_runs("zzz") == []
    assert len(runs.load_runs("p")) == 3
    found = runs.find_run("c", "p")
    assert found and found.status is RunStatus.PASS
    assert runs.find_run("nope") is None


def test_validators():
    assert valid_run_id("a-b") and not valid_run_id("a/b") and not valid_run_id("")
    assert valid_project("p") and not valid_project("..") and not valid_project("a\\b")


@pytest.mark.parametrize(("raw", "expected"), [(2, 2), (-1, 0), ("3", 0), (True, 0), (None, 0)])
def test_parse_run_attempt_only_non_negative_ints(raw, expected):
    assert parse_run({"id": "r1", "status": "pass", "attempt": raw}, "p").attempt == expected


@pytest.mark.parametrize(("raw", "expected"), [(0, 0), (2, 2), (-1, 0), ("3", 0), (True, 0), (None, 0)])
def test_attempt_of_only_non_negative_ints(raw, expected):
    assert attempt_of({"attempt": raw}) == expected


def test_attempt_of_missing_record_is_zero():
    assert attempt_of(None) == 0
    assert attempt_of({}) == 0


# ---------------------------------------------------------------- Write operations (ADR 0034, step 2)
# Runs against the SQL store (fixture `store`); checked via the store API (`get_record`).
def _needs_approval(**kw):
    return {"id": "r1", "project": "p", "loop": "l", "status": "needs_approval", **kw}


def _stored(store, run_id="r1"):
    return store.get_record(run_id, "p")


def test_create_new_record(store):
    rec = store.create("p", "r1", _rec(id="r1", status="running", note="n"))
    on_disk = _stored(store)
    assert on_disk["status"] == rec["status"] == "running" and on_disk["note"] == "n" and on_disk["loop"] == "l"


def test_create_fails_if_record_exists(store):
    store.create("p", "r1", _rec(id="r1"))
    with pytest.raises(PreconditionError, match="existiert bereits"):
        store.create("p", "r1", _rec(id="r1"))


def test_write_allows_legal_transition(store):
    # The transition is checked per RUN_TRANSITIONS: running → needs_approval is allowed.
    store.create("p", "r1", _rec(id="r1", status="running"))
    store.write("p", "r1", _rec(id="r1", status="needs_approval"))
    assert _stored(store)["status"] == "needs_approval"


def test_write_allows_same_status_checkpoint(store):
    # Checkpoint updates write the same status (running → running).
    store.create("p", "r1", _rec(id="r1", status="running"))
    store.write("p", "r1", _rec(id="r1", status="running", note="checkpoint"))
    assert _stored(store)["note"] == "checkpoint"


@pytest.mark.parametrize(
    ("on_disk", "target"),
    [
        ("pass", "running"),  # terminal status: no exit
        ("fail", "running"),
        ("error", "running"),
        ("rejected", "running"),
        ("running", "queued"),  # no backward transition
        ("needs_approval", "pass"),  # only via running
    ],
)
def test_write_rejects_illegal_transition(store, on_disk, target):
    store.create("p", "r1", _rec(id="r1", status=on_disk))
    with pytest.raises(PreconditionError, match="unerlaubter Übergang"):
        store.write("p", "r1", _rec(id="r1", status=target))
    # Record stays unchanged.
    assert _stored(store)["status"] == on_disk


def test_write_missing_record_allowed_with_flag(store):
    # allow_missing=True: new creation (e.g. queued placeholder that run_loop overwrites).
    store.write("p", "r1", _rec(id="r1", status="queued"), allow_missing=True)
    assert _stored(store)["status"] == "queued"


def test_write_fails_for_missing_record(store):
    # `write` expects an existing record; a new creation is `create`.
    with pytest.raises(PreconditionError, match="existiert nicht"):
        store.write("p", "r1", _rec(id="r1", status="running"))


def test_write_redacts_in_place(store, monkeypatch):
    # Redaction happens in place: the in-memory record loses its secrets too.
    store.create("p", "r1", _rec(id="r1", status="running"))

    def _fake_redact(r):
        r["note"] = "***"  # in place, like the real `redact_run_record`

    monkeypatch.setattr(f"{type(store).__module__}.redact_run_record", _fake_redact)
    rec = {"id": "r1", "loop": "l", "status": "running", "note": "secret"}
    result = store.write("p", "r1", rec)
    assert result["note"] == "***"  # in-memory record is redacted
    assert _stored(store)["note"] == "***"


def test_approve_sets_actor_and_keeps_status(store):
    store.create("p", "r1", _needs_approval())
    rec = store.approve("p", "r1", _needs_approval(), actor="ann")
    on_disk = _stored(store)
    assert rec["approved_by"] == "ann"
    assert on_disk["approved_by"] == "ann" and on_disk["status"] == "needs_approval"


def test_approve_fails_from_other_status(store):
    store.create("p", "r1", _rec(id="r1", status="running"))
    with pytest.raises(PreconditionError):
        store.approve("p", "r1", _rec(id="r1", status="running"), actor="ann")


def test_reject_sets_status_and_actor(store):
    store.create("p", "r1", _needs_approval())
    rec = store.reject("p", "r1", _needs_approval(), actor="bob")
    on_disk = _stored(store)
    assert rec["status"] == "rejected" and rec["rejected_by"] == "bob"
    assert on_disk["status"] == "rejected" and on_disk["rejected_by"] == "bob"


def test_reject_after_approval_that_did_not_resume(store):
    """approved_by is audit, not a lock: a (waiting or failed) approval can still be
    rejected as long as the run is needs_approval; the queue marker disappears."""
    store.create("p", "r1", _needs_approval(approved_by="ann", approval_queued="2026-01-01T00:00:00"))
    rec = store.reject("p", "r1", _needs_approval(approved_by="ann", approval_queued="x"), actor="bob")
    on_disk = _stored(store)
    assert rec["status"] == on_disk["status"] == "rejected" and on_disk["rejected_by"] == "bob"
    assert "approval_queued" not in on_disk


def test_reject_fails_after_resume(store):
    store.create("p", "r1", _needs_approval(approved_by="ann", status="running"))
    with pytest.raises(PreconditionError):
        store.reject("p", "r1", _needs_approval(), actor="bob")


def _resume(store, actor: str) -> None:
    """Resume write like `engine._init_record`: needs_approval → running with compare-and-set."""
    rec = _needs_approval(status="running", resumed=True, approved_by=actor)
    store.write("p", "r1", rec, expect=RunStatus.NEEDS_APPROVAL)


@pytest.mark.parametrize(
    "ops",
    [
        (("resume", "ann"), ("reject", "bob")),
        (("resume", "ann"), ("resume", "bob")),
    ],
)
def test_concurrent_resume_is_exclusive(store, ops):
    """Concurrent resume + reject, or two resumes of the same run: exactly one wins."""
    store.create("p", "r1", _needs_approval())
    results: list[tuple[str, str]] = []
    barrier = threading.Barrier(len(ops))

    def attempt(op: str, actor: str) -> None:
        barrier.wait()
        try:
            if op == "resume":
                _resume(store, actor)
            else:
                store.reject("p", "r1", _needs_approval(), actor=actor)
            results.append((op, actor))
        except PreconditionError:
            pass

    threads = [threading.Thread(target=attempt, args=op) for op in ops]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 1
    (op, actor), on_disk = results[0], _stored(store)
    if op == "resume":
        assert on_disk["status"] == "running" and on_disk["approved_by"] == actor and on_disk["resumed"] is True
    else:
        assert on_disk["status"] == "rejected" and on_disk["rejected_by"] == actor


def test_write_expect_mismatch_leaves_record(store):
    """`expect`: queued → error does not overwrite a run that has since started."""
    store.create("p", "r1", _rec(id="r1", status="running", note="live"))
    with pytest.raises(PreconditionError, match="erwartet 'queued'"):
        store.write("p", "r1", _rec(id="r1", status="error"), expect=RunStatus.QUEUED)
    assert _stored(store)["note"] == "live"


@pytest.mark.parametrize("status", ["pass", "fail", "error", "rejected"])
def test_terminal_record_is_not_rewritten(store, status):
    """Same status is no transition for terminal statuses: e.g. after a reaper
    (running → error) the engine does not overwrite its record with error → error."""
    store.create("p", "r1", _rec(id="r1", status=status, note="first"))
    with pytest.raises(PreconditionError, match="unerlaubter Übergang"):
        store.write("p", "r1", _rec(id="r1", status=status, note="second"))
    assert _stored(store)["note"] == "first"


def test_revoke_approval_clears_audit_and_queue_marker(store):
    store.create("p", "r1", _needs_approval(approved_by="ann", approval_queued="2026-01-01T00:00:00", note="keep"))
    rec = store.revoke_approval("p", "r1")
    on_disk = _stored(store)
    assert rec == on_disk
    assert on_disk["approved_by"] is None and "approval_queued" not in on_disk and on_disk["note"] == "keep"


@pytest.mark.parametrize("status", ["running", "rejected"])
def test_revoke_approval_leaves_decided_run(store, status):
    store.create("p", "r1", _needs_approval(approved_by="ann", status=status))
    with pytest.raises(PreconditionError):
        store.revoke_approval("p", "r1")
    assert _stored(store)["approved_by"] == "ann"


def test_revoke_approval_missing_run(store):
    with pytest.raises(PreconditionError, match="existiert nicht"):
        store.revoke_approval("p", "r1")


def test_mark_approval_queued_sets_marker_and_actor(store):
    store.create("p", "r1", _needs_approval())
    rec = store.mark_approval_queued("p", "r1", _needs_approval(), actor="ann")
    on_disk = _stored(store)
    assert rec["approval_queued"] and rec["approved_by"] == "ann"
    assert on_disk["approval_queued"] and on_disk["approved_by"] == "ann" and on_disk["status"] == "needs_approval"


def test_reap_running_run_sets_error(store):
    store.create("p", "r1", _rec(id="r1", status="running"))
    rec = store.reap("p", "r1", error="stale: >6h")
    on_disk = _stored(store)
    assert rec["status"] == "error" and rec["error"] == "stale: >6h"
    assert on_disk["status"] == "error" and on_disk["failure_kind"] == "interrupted" and on_disk["finished"]


def test_reap_ends_the_step_the_dead_worker_left_running(store):
    """The live progress stores running steps: a reaped run must not show one as running forever."""
    running = {"name": "b", "type": "shell", "status": "running"}
    fix = {"name": "c · fix 1", "type": "agent", "status": "running", "duration_s": 0.0}
    steps = [
        {"name": "a", "type": "shell", "status": "pass"},
        {**running, "extra_records": [{**fix, "name": "b · fix 1", "status": "pass"}, fix]},
    ]
    store.create("p", "r1", _rec(id="r1", status="running", steps=steps))
    store.reap("p", "r1", error="stale")
    first, second = _stored(store)["steps"]
    assert (first["status"], first.get("failure_kind")) == ("pass", None)
    assert (second["status"], second["failure_kind"]) == ("error", "interrupted")
    assert [extra["status"] for extra in second["extra_records"]] == ["pass", "error"]


def test_reap_preserves_concurrent_checkpoint(store):
    """Reap is read-modify-write: an intervening engine checkpoint is not lost."""
    steps = [{"name": "a", "type": "shell", "status": "pass"}]
    store.create("p", "r1", _rec(id="r1", status="running", note="checkpoint", steps=steps))
    rec = store.reap("p", "r1", error="stale")
    assert rec["status"] == "error" and rec["note"] == "checkpoint" and rec["steps"]
    on_disk = _stored(store)
    assert on_disk["note"] == "checkpoint" and on_disk["steps"] == steps and on_disk["status"] == "error"


def test_reap_does_not_overwrite_finished_run(store):
    """The reaper must not overwrite a run the engine has already finished."""
    store.create("p", "r1", _rec(id="r1", status="pass", finished="2026-01-01T00:00:00"))
    with pytest.raises(PreconditionError):
        store.reap("p", "r1", error="stale")
    on_disk = _stored(store)
    assert on_disk["status"] == "pass" and "error" not in on_disk and "failure_kind" not in on_disk


def test_reap_missing_run(store):
    with pytest.raises(PreconditionError, match="existiert nicht"):
        store.reap("p", "r1", error="stale")


def test_request_cancel_records_request(store):
    store.create("p", "r1", _rec(id="r1", status="running"))
    rec = store.request_cancel("p", "r1", actor="ann", note="wrong deploy")
    on_disk = _stored(store)
    assert on_disk["cancel_requested_at"] and on_disk["cancel_requested_by"] == "ann"
    assert on_disk["cancel_requested_note"] == "wrong deploy"
    assert on_disk["status"] == "running"  # nur die Anfrage, kein Statuswechsel
    assert rec["cancel_requested_by"] == "ann"


def test_request_cancel_is_idempotent(store):
    store.create("p", "r1", _rec(id="r1", status="queued"))
    store.request_cancel("p", "r1", actor="ann")
    rec = store.request_cancel("p", "r1", actor="bob")
    assert rec["cancel_requested_by"] == "bob"  # letzter Akteur gewinnt


def test_request_cancel_works_for_queued_and_needs_approval(store):
    store.create("p", "r1", _rec(id="r1", status="queued"))
    assert store.request_cancel("p", "r1", actor="ann")["cancel_requested_at"]
    store.create("p", "r2", _rec(id="r2", status="needs_approval"))
    assert store.request_cancel("p", "r2", actor="ann")["cancel_requested_at"]


def test_request_cancel_refuses_terminal_run(store):
    store.create("p", "r1", _rec(id="r1", status="pass"))
    with pytest.raises(PreconditionError, match="kann nicht abgebrochen werden"):
        store.request_cancel("p", "r1", actor="ann")
    on_disk = _stored(store)
    assert "cancel_requested_at" not in on_disk


def test_request_cancel_missing_run(store):
    with pytest.raises(PreconditionError, match="existiert nicht"):
        store.request_cancel("p", "r1", actor="ann")


def test_book_canceled_ends_run(store):
    store.create("p", "r1", _rec(id="r1", status="running"))
    store.request_cancel("p", "r1", actor="ann")
    rec = store.book_canceled("p", "r1")
    on_disk = _stored(store)
    assert on_disk["status"] == "canceled" and on_disk["finished"]
    assert on_disk["cancel_requested_by"] == "ann"  # Audit bleibt
    assert "failure_kind" not in on_disk  # kein Fehler, kein Alert
    assert rec["status"] == "canceled"


def test_book_canceled_ends_the_steps_a_dead_worker_left_running(store):
    done = {"name": "c · check 1", "type": "shell", "status": "fail", "duration_s": 1.0}
    fix = {"name": "c · fix 1", "type": "agent", "status": "running", "duration_s": 0.0}
    steps = [
        {"name": "a", "type": "shell", "status": "fail", "failure_kind": "outcome"},
        {"name": "b", "type": "shell", "status": "running"},
        {"name": "c", "type": "shell", "status": "fail", "failure_kind": "outcome", "extra_records": [done, fix]},
    ]
    store.create("p", "r1", _rec(id="r1", status="running", steps=steps))
    store.book_canceled("p", "r1")
    first, second, third = _stored(store)["steps"]
    assert (first["status"], first["failure_kind"]) == ("fail", "outcome")  # ended before the cancel
    assert (second["status"], second.get("failure_kind")) == ("canceled", None)
    assert (third["status"], third.get("failure_kind")) == ("canceled", None)
    assert [extra["name"] for extra in third["extra_records"]] == ["c · check 1"]


def test_book_canceled_from_queued_and_needs_approval(store):
    store.create("p", "r1", _rec(id="r1", status="queued"))
    assert store.book_canceled("p", "r1")["status"] == "canceled"
    store.create("p", "r2", _rec(id="r2", status="needs_approval", approval_queued="2026-01-01T00:00:00"))
    rec = store.book_canceled("p", "r2")
    assert rec["status"] == "canceled" and "approval_queued" not in rec


def test_book_canceled_refuses_terminal_run(store):
    store.create("p", "r1", _rec(id="r1", status="pass"))
    with pytest.raises(PreconditionError, match="kann nicht abgebrochen werden"):
        store.book_canceled("p", "r1")


def test_parse_run_cancel_fields(store):
    store.create("p", "r1", _rec(id="r1", status="running"))
    store.request_cancel("p", "r1", actor="ann", note="wrong deploy")
    store.book_canceled("p", "r1")
    run = store.get("r1", "p")
    assert run.status is RunStatus.CANCELED
    assert run.cancel_requested_by == "ann" and run.cancel_requested_at
    assert run.cancel_requested_note == "wrong deploy"
    assert run.failure_kind is None


def test_update_fields_is_read_modify_write(store):
    """update_fields sets only the fields passed in; intervening changes are preserved."""
    store.create("p", "r1", _needs_approval(approved_by="ann", approval_queued="2026-01-01T00:00:00"))
    rec = store.update_fields("p", "r1", {"state_merge_error": "boom"})
    assert rec["state_merge_error"] == "boom"
    assert rec["approved_by"] == "ann" and rec["approval_queued"]  # not overwritten
    on_disk = _stored(store)
    assert on_disk["state_merge_error"] == "boom" and on_disk["approved_by"] == "ann"


def test_update_fields_missing_run(store):
    with pytest.raises(PreconditionError, match="existiert nicht"):
        store.update_fields("p", "r1", {"note": "x"})


def test_approve_again_after_resume_did_not_start(store):
    """If the resume after an approval failed (run still needs_approval), it may be
    approved again — approved_by is audit of the last approval, not a lock."""
    store.create("p", "r1", _needs_approval(approved_by="ann"))
    store.approve("p", "r1", _needs_approval(approved_by="ann"), actor="bob")
    on_disk = _stored(store)
    assert on_disk["approved_by"] == "bob" and on_disk["status"] == "needs_approval"


def test_write_ops_reject_invalid_ids(store):
    with pytest.raises(RunStoreError):
        store.create("../x", "r1", _rec(id="r1"))
    with pytest.raises(RunStoreError):
        store.write("p", "../r1", _rec(id="r1"))


def test_store_readers(store):
    """get/get_record/load_records/load_all/loop_triggers/load_report of the SQL store."""
    store.create("p", "a", _rec(id="a", status="running", trigger="on_issue:#1", started="2026-01-01T00:00:00"))
    store.create("p", "b", _rec(id="b", status="pass", trigger="on_issue:#2"))
    store.create("q", "c", _rec(id="c", status="running", loop="other"))
    assert store.get("a", "p").status is RunStatus.RUNNING  # type: ignore[union-attr]
    assert store.get("a", "q") is None and store.get("c").project == "q"  # type: ignore[union-attr]
    assert store.get_record("zzz") is None and store.get_record("../a") is None
    assert sorted(r["id"] for r in store.load_records()) == ["a", "b", "c"]
    assert sorted(r["id"] for r in store.load_records(status=RunStatus.RUNNING)) == ["a", "c"]
    assert [r["project"] for r in store.load_records("q")] == ["q"] and store.load_records("../x") == []
    assert sorted(r.id for r in store.load_all("p")) == ["a", "b"]
    assert store.loop_triggers("p", "l") == {"on_issue:#1", "on_issue:#2"}
    assert store.loop_triggers("p", "l", ("running",)) == {"on_issue:#1"}
    loaded, report = store.load_report()
    assert len(loaded) == 3 and report.failures == []


def test_full_record_round_trip(store):
    """All fields the engine writes come back unchanged (steps, usage, review, verify,
    approval, variables)."""
    rec = {
        "id": "r1",
        "project": "p",
        "loop": "l",
        "trigger": "on_pr:#3",
        "note": "n",
        "spec_hash": "abc",
        "started": "2026-01-01T00:00:00+00:00",
        "finished": "2026-01-01T00:01:00+00:00",
        "status": "fail",
        "failure_kind": "outcome",
        "retry_blocked": True,
        "error": "boom",
        "started_by": "ann",
        "approved_by": "bob",
        "rejected_by": None,
        "resumed": True,
        "waiting_step": "",
        "attempt": 2,
        "retry_of": "r0",
        "trigger_key": "on_pr:#3",
        "worktree_cleanup_error": "wt",
        "scratch_cleanup_error": "sc",
        "state_merge_error": "sm",
        "steps": [
            {
                "name": "a",
                "type": "agent",
                "status": "pass",
                "duration_s": 1.5,
                "summary": "s",
                "usage": {
                    "model": "m",
                    "provider": "p",
                    "prompt_tokens": 1,
                    "completion_tokens": 2,
                    "total_tokens": 3,
                    "cost_usd": 0.5,
                },
            },
            {
                "name": "r",
                "type": "pr_review",
                "status": "fail",
                "output": "o",
                "failure_kind": "transient",
                "retry_after": "2026-01-01T01:00:00+00:00",
                "retry_blocked": True,
                "review": {
                    "verdict": "changes_requested",
                    "model": "m",
                    "summary": "x",
                    "pr": 12,
                    "round": 2,
                    "findings": [{"severity": "high", "text": "t"}],
                },
            },
            {
                "name": "v",
                "type": "verify",
                "status": "pass",
                "verify": [{"name": "c1", "ok": True, "output": "ok"}, {"name": "c2", "ok": False}],
            },
            {"name": "z", "type": "shell", "status": "skipped", "summary": "skipped"},
        ],
        "approval": {"reason": "criticality", "what": "w", "permissions": ["edit", "bash"], "tier": 2, "pr": "u"},
        "vars": {"s": "x", "i": 3, "f": 1.25, "b": False},
        "queued_vars": {"issue_number": "7"},
    }
    store.create("p", "r1", json.loads(json.dumps(rec)))
    assert _stored(store) == rec
    run = store.get("r1", "p")
    assert run.retry_blocked is True and run.steps[1].retry_blocked is True  # type: ignore[union-attr]
    assert run.steps[0].retry_blocked is False and run.steps[3].status is StepStatus.SKIPPED  # type: ignore[union-attr]
    assert run.approval and run.approval.reason is ApprovalReason.CRITICALITY  # type: ignore[union-attr]


# ---------------------------------------------------------------- parse_run


def test_parse_run_golden_round_trip():
    assert parse_run({"id": "r1", "status": "pass", "golden": "nightly"}, "p").golden == "nightly"
    assert parse_run({"id": "r1", "status": "pass"}, "p").golden == ""
    assert parse_run({"id": "r1", "status": "pass", "golden": 5}, "p").golden == ""
