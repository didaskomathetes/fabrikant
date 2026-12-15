"""Tests for the observability pipeline (ADR 0091): event model, single redaction, sink adapters."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from fabrikant import secrets
from fabrikant.observability import (
    LOG_KIND,
    Correlation,
    Event,
    EventPipeline,
    Level,
    RunLogSink,
    log_event,
    redact_event,
    redact_run_record,
)
from fabrikant.runlog import RunLogTooLarge

SECRET = "s3cr3t-value-xyz"


@pytest.fixture
def known_secret():
    secrets.register_secret(SECRET)
    yield SECRET
    secrets.unregister_secret(SECRET)


class _Collect:
    def __init__(self):
        self.events: list[Event] = []

    def handle(self, event: Event) -> None:
        self.events.append(event)


class _Broken:
    def handle(self, event: Event) -> None:
        raise RuntimeError("boom")


class _Store:
    def __init__(self, cap: int | None = None):
        self.lines: list[tuple[str, str, str]] = []
        self.cap = cap

    def append_text(self, project: str, run_id: str, text: str) -> int:
        if self.cap is not None and len(self.lines) >= self.cap:
            raise RunLogTooLarge("cap")
        self.lines.append((project, run_id, text))
        return len(text)


def test_event_to_dict_carries_correlation_and_attributes():
    ts = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    ev = Event("step_end", "done", Level.WARNING, Correlation("p", "r1", "build", "s1"), {"n": 1}, ts)
    assert ev.to_dict() == {
        "ts": ts.isoformat(),
        "level": "warning",
        "kind": "step_end",
        "project": "p",
        "run_id": "r1",
        "step": "build",
        "session": "s1",
        "message": "done",
        "attributes": {"n": 1},
    }


def test_redact_event_masks_message_nested_attributes_and_secret_keys(known_secret):
    ev = Event(
        "x",
        f"token is {known_secret}",
        attributes={"note": f"a {known_secret}", "nested": {"items": [known_secret, 3]}, "api_token": "plain"},
    )
    out = redact_event(ev)
    assert known_secret not in out.message
    assert "[REDACTED]" in out.message
    assert out.attributes["note"] == "a [REDACTED]"
    assert out.attributes["nested"] == {"items": ["[REDACTED]", 3]}
    assert out.attributes["api_token"] == secrets.MASKED_VALUE
    assert ev.message == f"token is {known_secret}"  # the original is untouched (frozen)


def test_pipeline_redacts_once_before_every_sink_and_isolates_failures(known_secret):
    first, second = _Collect(), _Collect()
    pipeline = EventPipeline([first, _Broken()])
    pipeline.add_sink(second)
    returned = pipeline.emit(log_event(f"x {known_secret}", Correlation(run_id="r")))
    assert [e.message for e in first.events] == ["x [REDACTED]"]
    assert second.events == first.events == [returned]


def test_run_log_sink_renders_log_lines_and_skips_other_kinds():
    store = _Store()
    sink = RunLogSink("proj", "run-1", store)
    ts = datetime(2026, 1, 2, 9, 8, 7, tzinfo=UTC)
    sink.handle(Event(LOG_KIND, "hello", timestamp=ts))
    sink.handle(Event("metric", "ignored", timestamp=ts))
    assert store.lines == [("proj", "run-1", "[09:08:07] hello\n")]


def test_run_log_sink_goes_quiet_at_the_cap():
    store = _Store(cap=1)
    sink = RunLogSink("proj", "run-1", store)
    for msg in ("a", "b", "c"):
        sink.handle(log_event(msg, Correlation()))
    assert len(store.lines) == 1
    assert sink.full


def test_run_log_sink_defaults_to_the_configured_store(monkeypatch):
    store = _Store()
    monkeypatch.setattr("fabrikant.runlog.configured_store", lambda: store)
    RunLogSink("p", "r").handle(log_event("hi", Correlation()))
    assert store.lines[0][2].endswith("] hi\n")


def test_redact_run_record_masks_every_evidence_field(known_secret):
    record = {
        "id": "r1",
        "error": f"boom {SECRET}",
        "note": 42,  # non-string evidence fields are left alone
        "approval": {"what": SECRET, "permissions": [SECRET, 1], "nested": {"cmd": SECRET}},
        "vars": {"issue_body": SECRET, "count": 3},
        "queued_vars": "not-a-dict",
        "steps": [
            {
                "summary": SECRET,
                "output": f"out {SECRET}",
                "verify": [{"output": SECRET, "summary": SECRET}, "not-a-dict"],
                "review": {
                    "summary": SECRET,
                    "findings": [{"text": SECRET, "suggestion": SECRET}],
                    "acceptance": [{"criterion": SECRET, "evidence": SECRET}],
                },
            },
            {"summary": "clean", "review": None},
        ],
    }
    out = redact_run_record(record)
    assert out is record
    assert SECRET not in repr(record)
    assert record["note"] == 42
    assert record["queued_vars"] == "not-a-dict"
    assert record["vars"]["count"] == 3
    assert record["approval"]["permissions"][1] == 1
    assert record["steps"][1]["summary"] == "clean"
    assert record["steps"][0]["review"]["findings"][0]["text"] == "[REDACTED]"


def test_redact_run_record_leaves_structure_fields(known_secret):
    record = {"id": SECRET, "status": "done", "steps": "garbage"}
    redact_run_record(record)
    assert record == {"id": SECRET, "status": "done", "steps": "garbage"}
