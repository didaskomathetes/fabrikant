"""Extra visible step records (ADR 0097): typed result mapping and effective status."""

import pytest

from fabrikant.steprecords import EXTRA_RECORDS_KEY, ExtraRecord, effective_status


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


def test_effective_status_ignores_a_trailing_fix_record():
    """Only the gate re-run decides the outcome; a passing fix session never makes a failed gate green."""
    step = {
        "name": "test",
        "type": "shell",
        "status": "fail",
        "extra_records": [{"name": "test · fix 1", "type": "agent", "status": "pass"}],
    }
    assert effective_status(step) == "fail"
    step[EXTRA_RECORDS_KEY].append({"name": "test · retry 1", "type": "shell", "status": "pass"})
    assert effective_status(step) == "pass"
    step[EXTRA_RECORDS_KEY].append({"name": "test · fix 2", "type": "agent", "status": "pass"})
    assert effective_status(step) == "pass"
    step[EXTRA_RECORDS_KEY].append({"name": "test · retry 2", "type": "shell", "status": "timeout"})
    assert effective_status(step) == "timeout"
