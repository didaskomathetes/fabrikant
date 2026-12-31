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
    RunRecordSink,
    log_event,
    mask_run_state,
    redact_event,
    redact_run_record,
    run_record_event,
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


def test_pipeline_remove_sink_stops_delivery_and_is_idempotent():
    sink = _Collect()
    pipeline = EventPipeline([sink])
    pipeline.remove_sink(sink)
    pipeline.remove_sink(sink)
    pipeline.emit(log_event("gone", Correlation()))
    assert sink.events == []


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
        "worktree_cleanup_error": f"rm {SECRET}",
        "scratch_cleanup_error": SECRET,
        "state_merge_error": SECRET,
        "approval": {"what": SECRET, "permissions": [SECRET, 1], "nested": {"cmd": SECRET}, "api_token": "plain"},
        "vars": {"issue_body": SECRET, "count": 3, "github_token": "plain-var"},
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
    assert record["approval"]["api_token"] == secrets.MASKED_VALUE  # evidence: secret keys masked
    assert record["vars"]["github_token"] == "plain-var"  # state the run reads back: keys kept
    assert record["state_merge_error"] == "[REDACTED]"
    assert record["approval"]["permissions"][1] == 1
    assert record["steps"][1]["summary"] == "clean"
    assert record["steps"][0]["review"]["findings"][0]["text"] == "[REDACTED]"


def test_redact_run_record_leaves_structure_fields(known_secret):
    record = {"id": SECRET, "status": "done", "steps": "garbage"}
    redact_run_record(record)
    assert record == {"id": SECRET, "status": "done", "steps": "garbage"}


def test_run_record_event_carries_evidence_and_state():
    record = {"id": "r1", "project": "p", "status": "done", "note": "n", "vars": {"a": "1"}, "steps": ["x"]}
    ev = run_record_event(record)
    assert ev.kind == "run.record"
    assert (ev.correlation.project, ev.correlation.run_id) == ("p", "r1")
    assert ev.attributes == {"note": "n", "steps": [None]}
    assert ev.state == {"vars": {"a": "1"}}


def test_run_record_sink_ignores_other_kinds():
    record = {"note": "keep"}
    RunRecordSink(record).handle(Event("log", attributes={"note": "changed"}))
    assert record == {"note": "keep"}


def test_mask_run_state_masks_variable_keys_on_a_copy():
    record = {"id": "r", "vars": {"api_token": "v", "n": 1}, "queued_vars": None}
    view = mask_run_state(record)
    assert view["vars"] == {"api_token": secrets.MASKED_VALUE, "n": 1}
    assert view["queued_vars"] is None
    assert record["vars"]["api_token"] == "v"


def test_redact_event_redacts_secret_dict_keys_and_keeps_token_counts(known_secret):
    attributes = {"call": {SECRET: 1}, "tokens": {"input": 1}, "token": {"v": "x"}}
    ev = Event("x", attributes=attributes, state={SECRET: SECRET})
    out = redact_event(ev)
    assert out.attributes == {"call": {"[REDACTED]": 1}, "tokens": {"input": 1}, "token": secrets.MASKED_VALUE}
    assert out.state == {"[REDACTED]": "[REDACTED]"}


def test_event_to_dict_leaves_out_state():
    """State keeps secret-looking keys unmasked, so structured-sink serialization must not carry it."""
    assert "state" not in Event("x", state={"github_token": "plain"}).to_dict()


def test_redact_run_record_redacts_bare_string_findings(known_secret):
    from fabrikant.runschema import review_findings
    from fabrikant.runstore_sql import encode_record

    record = {
        "id": "r1",
        "loop": "l",
        "status": "done",
        "steps": [{"name": "s", "review": {"findings": [f"leaks {SECRET}", {"text": "ok"}]}}],
    }
    redact_run_record(record)
    assert record["steps"][0]["review"]["findings"] == ["leaks [REDACTED]", {"text": "ok"}]
    rows = encode_record(record, "p", "r1").children[review_findings]
    assert [r["text"] for r in rows] == ["leaks [REDACTED]", "ok"]
