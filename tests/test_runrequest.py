"""Serializable run request (ADR 0075 stage 3, #165): round trip and validation."""

from __future__ import annotations

import json
from typing import Any, cast

import pytest

from fabrikant.runrequest import SCHEMA_VERSION, RunRequest


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


def _request(**overrides) -> RunRequest:
    data = {
        "project": "p",
        "loop": "l",
        "trigger": "manual",
        "run_id": "r1",
        "initial_vars": {"issue_number": "7"},
        "attempt": 1,
        "retry_of": "r0",
        "replay_of": "orig",
        "spec_snapshot": "abc123",
        "note": "n",
        "note_origin": "mcp",
        "actor": "ann",
        "resume_id": "r0",
        "dispatch_id": "d1",
        "chain_key": "k",
    }
    data.update(overrides)
    return RunRequest(**data)


def test_round_trip_preserves_all_fields():
    request = _request()
    parsed = RunRequest.from_json(request.to_json())
    assert parsed == request
    assert json.loads(request.to_json())["version"] == SCHEMA_VERSION


def test_defaults_and_optional_fields_omitted_in_input():
    raw = json.dumps(
        {
            "version": SCHEMA_VERSION,
            "project": "p",
            "loop": "l",
            "trigger": "cron",
            "run_id": "r1",
            "initial_vars": {},
            "attempt": 0,
        }
    )
    request = RunRequest.from_json(raw)
    assert request.retry_of == ""
    assert request.replay_of == ""
    assert request.spec_snapshot == ""
    assert request.note_origin == ""
    assert request.actor is None
    # Empty note_origin stays omitted from the serialized form (legacy manifests unchanged).
    assert "note_origin" not in json.loads(request.to_json())


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda d: d.update(version=999), "unsupported run request version"),
        (lambda d: d.update(version=True), "unsupported run request version"),
        (lambda d: d.update(version=1.0), "unsupported run request version"),
        (lambda d: d.update(version="1"), "unsupported run request version"),
        (lambda d: d.pop("project"), "missing field 'project'"),
        (lambda d: d.update(extra=1), "unknown field 'extra'"),
        (lambda d: d.update(attempt=-1), "invalid field 'attempt'"),
        (lambda d: d.update(attempt=True), "invalid field 'attempt'"),
        (lambda d: d.update(trigger=""), "invalid field 'trigger'"),
        (lambda d: d.update(initial_vars=[]), "invalid field 'initial_vars'"),
        (lambda d: d.update(retry_of=1), "invalid field 'retry_of'"),
        (lambda d: d.update(actor=1), "invalid field 'actor'"),
        (lambda d: d.update(operator_note=1), "invalid field 'operator_note'"),
        (lambda d: d.update(note_origin=1), "invalid field 'note_origin'"),
        (lambda d: d.update(dispatch_id=1), "invalid field 'dispatch_id'"),
        (lambda d: d.update(record_claimed=1), "invalid field 'record_claimed'"),
        (lambda d: d.update(claim_held=1), "invalid field 'claim_held'"),
        (lambda d: d.update(nested_under=1), "invalid field 'nested_under'"),
    ],
)
def test_rejects_invalid_serialized_requests(mutate, match):
    data = _request().to_dict()
    mutate(data)
    with pytest.raises(ValueError, match=match):
        RunRequest.from_json(json.dumps(data))


def test_rejects_bad_json_and_non_object():
    for raw in ("not json", "[]", "null"):
        with pytest.raises(ValueError, match="invalid run request"):
            RunRequest.from_json(raw)


def test_rejects_non_dict_initial_vars_at_construction():
    with pytest.raises(ValueError, match="invalid field 'initial_vars'"):
        RunRequest(project="p", loop="l", trigger="manual", run_id="r", initial_vars=cast(Any, []))


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"project": ""}, "invalid field 'project'"),
        ({"project": 1}, "invalid field 'project'"),
        ({"loop": ""}, "invalid field 'loop'"),
        ({"trigger": ""}, "invalid field 'trigger'"),
        ({"run_id": ""}, "invalid field 'run_id'"),
        ({"attempt": -1}, "invalid field 'attempt'"),
        ({"attempt": True}, "invalid field 'attempt'"),
        ({"attempt": 1.0}, "invalid field 'attempt'"),
        ({"initial_vars": {1: "x"}}, "invalid field 'initial_vars'"),
        ({"retry_of": 1}, "invalid field 'retry_of'"),
        ({"replay_of": 1}, "invalid field 'replay_of'"),
        ({"spec_snapshot": 1}, "invalid field 'spec_snapshot'"),
        ({"note": 1}, "invalid field 'note'"),
        ({"note_origin": 1}, "invalid field 'note_origin'"),
        ({"chain_key": 1}, "invalid field 'chain_key'"),
        ({"actor": 1}, "invalid field 'actor'"),
        ({"operator_note": 1}, "invalid field 'operator_note'"),
        ({"resume_id": 1}, "invalid field 'resume_id'"),
        ({"dispatch_id": 1}, "invalid field 'dispatch_id'"),
        ({"record_claimed": 1}, "invalid field 'record_claimed'"),
        ({"claim_held": 1}, "invalid field 'claim_held'"),
        ({"nested_under": 1}, "invalid field 'nested_under'"),
    ],
)
def test_rejects_invalid_request_at_construction(overrides, match):
    with pytest.raises(ValueError, match=match):
        _request(**overrides)


def test_resume_without_dispatch_id_gets_a_unique_token():
    first = _request(dispatch_id="")
    second = _request(dispatch_id="")
    assert first.dispatch_id
    assert second.dispatch_id
    assert first.dispatch_id != second.dispatch_id
    assert RunRequest.from_json(first.to_json()) == first


def test_lease_token_round_trips_and_is_omitted_when_empty():
    request = _request(lease_token="lease-1")
    assert RunRequest.from_json(request.to_json()) == request
    assert RunRequest.from_json(request.to_json()).lease_token == "lease-1"
    assert "lease_token" not in _request().to_dict()
    assert RunRequest.from_json(_request().to_json()) == _request()


def test_record_claimed_round_trips_and_is_omitted_when_false():
    request = _request(record_claimed=True)
    assert RunRequest.from_json(request.to_json()) == request
    assert RunRequest.from_json(request.to_json()).record_claimed is True
    assert "record_claimed" not in _request().to_dict()
    assert RunRequest.from_json(_request().to_json()).record_claimed is False


def test_operator_note_round_trips_and_is_omitted_when_none():
    assert "operator_note" not in _request().to_dict()
    for value in ("", "operator text"):
        request = _request(operator_note=value)
        assert request.to_dict()["operator_note"] == value
        parsed = RunRequest.from_json(request.to_json())
        assert parsed == request
        assert parsed.operator_note == value


def test_queued_vars_encode_decode_transports_distinct_operator_note():
    from fabrikant.runrequest import QUEUED_OPERATOR_NOTE_KEY, decode_queued_vars, encode_queued_vars

    assert encode_queued_vars({"a": "1"}, note="display", operator_note=None) == {"a": "1"}
    assert encode_queued_vars({"a": "1"}, note="display", operator_note="display") == {"a": "1"}
    encoded = encode_queued_vars({"a": "1"}, note="display", operator_note="")
    assert encoded == {"a": "1", QUEUED_OPERATOR_NOTE_KEY: ""}
    assert decode_queued_vars(encoded) == ({"a": "1"}, "")
    encoded = encode_queued_vars({QUEUED_OPERATOR_NOTE_KEY: "stale", "a": "1"}, note="display", operator_note="user")
    assert decode_queued_vars(encoded) == ({"a": "1"}, "user")
    assert decode_queued_vars(None) == ({}, None)
    assert decode_queued_vars("not a dict") == ({}, None)


def test_claim_held_and_nested_under_round_trip_and_are_omitted_when_default():
    held = _request(claim_held=True)
    assert RunRequest.from_json(held.to_json()).claim_held is True
    assert held.to_dict()["claim_held"] is True
    nested = _request(nested_under="parent-1")
    assert RunRequest.from_json(nested.to_json()).nested_under == "parent-1"
    assert nested.to_dict()["nested_under"] == "parent-1"
    default = _request()
    assert "claim_held" not in default.to_dict()
    assert "nested_under" not in default.to_dict()
    parsed = RunRequest.from_json(default.to_json())
    assert parsed.claim_held is False and parsed.nested_under == ""
