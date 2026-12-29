"""Extra visible step records (ADR 0097): typed result mapping and effective status."""

import pytest

from fabrikant.steprecords import (
    EXTRA_RECORDS_KEY,
    ExtraRecord,
    RecordKind,
    check_record_name,
    effective_status,
    effective_summary,
    effective_timeout_reason,
    fix_record_name,
    parse_record_kind,
    retry_record_name,
    review_round_record_name,
)


@pytest.mark.parametrize(
    ("res", "status", "kind"),
    [
        ({"ok": True}, "pass", None),
        ({"ok": False, "failure_kind": "outcome"}, "fail", "outcome"),
        ({"ok": False, "status": "timeout", "failure_kind": "transient"}, "timeout", "transient"),
        ({"ok": False, "status": "error", "failure_kind": "environment"}, "error", "environment"),
        ({"ok": False, "status": "bogus", "failure_kind": "outcome"}, "fail", "outcome"),
    ],
)
def test_extra_record_from_result_maps_terminal_status(res, status, kind):
    rec = ExtraRecord.from_result("test · retry 1", "shell", res, 1.234)
    assert rec.status == status and rec.failure_kind == kind and rec.duration_s == 1.23


def test_extra_record_round_trips_its_stable_kind():
    rec = ExtraRecord.from_result("test · fix 1", "agent", {"ok": True}, 1.0, kind=RecordKind.FIX)
    assert rec.to_dict()["kind"] == "fix"
    assert "kind" not in ExtraRecord.from_result("x", "agent", {"ok": True}, 1.0).to_dict()


def test_unknown_or_missing_kind_loads_without_a_kind():
    for raw in (None, "", "bogus"):
        rec = ExtraRecord.from_dict({"name": "legacy", "type": "agent", "status": "pass", "kind": raw})
        assert rec.name == "legacy" and rec.kind is None
    assert parse_record_kind("fix") is RecordKind.FIX and parse_record_kind("bogus") is None


def test_extra_record_from_dict_round_trips_to_dict():
    rec = ExtraRecord.from_result(
        "test · fix 1",
        "agent",
        {
            "ok": False,
            "status": "timeout",
            "failure_kind": "transient",
            "summary": "s",
            "output": "o",
            "timeout_reason": "idle",
            "progress": {"running_nodeids": ["tests/test_a.py::test_b"]},
            "usage": {"total_tokens": 7},
        },
        1.239,
        kind=RecordKind.FIX,
    )
    stored = rec.to_dict()
    assert ExtraRecord.from_dict(stored) == rec
    assert ExtraRecord.from_dict({"name": "legacy", "type": "agent", "status": "pass"}) == ExtraRecord(
        name="legacy", type="agent", status="pass", duration_s=0.0
    )
    assert ExtraRecord.from_dict({"duration_s": "bad", "usage": {}}).usage is None
    bad = ExtraRecord.from_dict({"timeout_reason": "bogus", "progress": []})
    assert bad.timeout_reason is None and bad.progress is None


def test_record_names_are_fixed_english_in_german(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "de")
    assert fix_record_name("test", 1) == "test · fix 1"
    assert retry_record_name("test", 2) == "test · retry 2"
    assert review_round_record_name("review", 3) == "review · round 3"
    assert check_record_name("review", 1) == "review · check 1"


def test_effective_status_ignores_a_trailing_fix_record():
    """Only the gate re-run decides the outcome; a passing fix session never makes a failed gate green."""
    step = {
        "name": "test",
        "type": "shell",
        "status": "fail",
        "summary": "red",
        "extra_records": [{"name": "test · fix 1", "type": "agent", "status": "pass", "summary": "fixed"}],
    }
    assert effective_status(step) == "fail"
    assert effective_summary(step) == "red"
    step[EXTRA_RECORDS_KEY].append({"name": "test · retry 1", "type": "shell", "status": "pass", "summary": "green"})
    assert effective_status(step) == "pass"
    assert effective_summary(step) == "green"
    step[EXTRA_RECORDS_KEY].append({"name": "test · fix 2", "type": "agent", "status": "pass"})
    assert effective_status(step) == "pass"
    assert effective_summary(step) == "green"
    step[EXTRA_RECORDS_KEY].append({"name": "test · retry 2", "type": "shell", "status": "timeout"})
    assert effective_status(step) == "timeout"
    assert effective_summary(step) == ""


def test_canceled_base_record_overrides_an_earlier_failed_retry():
    """A cancel written after an extra retry failed keeps the step canceled (ADR 0098)."""
    step = {
        "name": "test",
        "type": "shell",
        "status": "canceled",
        "summary": "canceled during fix",
        "extra_records": [{"name": "test · retry 1", "type": "shell", "status": "fail", "summary": "red"}],
    }
    assert effective_status(step) == "canceled"
    assert effective_summary(step) == "canceled during fix"


def test_effective_timeout_reason_prefers_own_then_deciding_rerun():
    """A timed-out retry after a non-timeout failure supplies the step's timeout reason; its own wins first."""
    extra = {"name": "test · retry 1", "type": "shell", "status": "timeout", "timeout_reason": "idle"}
    base_fail = {"name": "test", "type": "shell", "status": "fail", "extra_records": [extra]}
    assert effective_timeout_reason(base_fail) == "idle"
    base_timeout = {"name": "test", "type": "shell", "status": "timeout", "timeout_reason": "deadline"}
    assert effective_timeout_reason({**base_timeout, "extra_records": [extra]}) == "deadline"
    assert effective_timeout_reason({**base_fail, "timeout_reason": "bogus"}) == "idle"
    assert effective_timeout_reason({"name": "test", "type": "shell", "status": "fail"}) is None
