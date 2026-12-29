"""Serializable run request (ADR 0075 stage 3, #165).

A run request carries everything an orchestrator needs to execute one run, without
server-only scheduling state (claims, queue positions, priority): project, loop,
trigger, run id, initial variables, retry/replay links, the attempt number and the
reference to the spec snapshot stored with the run (ADR 0075 stage 2). The in-process
launcher serializes every request through :meth:`RunRequest.to_json` /
:meth:`RunRequest.from_json`, so remote substrates exercise the same representation.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any

from ..i18n import t

SCHEMA_VERSION = 1
#: Environment variable carrying one serialized request to ``fabrikant run-job``.
RUN_REQUEST_ENV = "FABRIKANT_RUN_REQUEST"
#: Reserved key in a queued record's ``queued_vars`` carrying a prompt ``operator_note`` that differs
#: from the record's display ``note`` (e.g. scheduler/relay labels). Removed before trigger vars are used.
QUEUED_OPERATOR_NOTE_KEY = "_fabrikant_operator_note"
_REQUIRED = ("version", "project", "loop", "trigger", "run_id", "initial_vars", "attempt")
_INVALID_FIELD = "runrequest.invalid_field"
_FIELDS = (
    "project",
    "loop",
    "trigger",
    "run_id",
    "initial_vars",
    "attempt",
    "retry_of",
    "replay_of",
    "spec_snapshot",
    "note",
    "operator_note",
    "note_origin",
    "actor",
    "resume_id",
    "dispatch_id",
    "chain_key",
    "held_scope",
    "lease_token",
    "record_claimed",
    "claim_held",
    "nested_under",
)
_ALLOWED = frozenset(("version", *_FIELDS))


def _invalid_field(name: str) -> ValueError:
    """Validation error naming the invalid ``RunRequest`` field."""
    return ValueError(t(_INVALID_FIELD, field=name))


def _require_non_empty_str(name: str, value: object) -> None:
    """Refuse a missing, empty or non-string required field."""
    if not isinstance(value, str) or not value:
        raise _invalid_field(name)


def _require_str(name: str, value: object) -> None:
    """Refuse a non-string text field."""
    if not isinstance(value, str):
        raise _invalid_field(name)


def _require_optional_str(name: str, value: object) -> None:
    """Refuse a non-string optional text field (``None`` is allowed)."""
    if value is not None and not isinstance(value, str):
        raise _invalid_field(name)


def _require_bool(name: str, value: object) -> None:
    """Refuse a non-boolean flag."""
    if not isinstance(value, bool):
        raise _invalid_field(name)


def _require_variables(value: object) -> dict[Any, Any]:
    """Refuse variables that are not a mapping with string keys."""
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise _invalid_field("initial_vars")
    return value


def encode_queued_vars(variables: dict[str, Any] | None, *, note: str, operator_note: str | None) -> dict[str, Any]:
    """Queued trigger variables, transporting a distinct prompt ``operator_note`` in a reserved key."""
    encoded = dict(variables or {})
    encoded.pop(QUEUED_OPERATOR_NOTE_KEY, None)
    if operator_note is not None and operator_note != note:
        encoded[QUEUED_OPERATOR_NOTE_KEY] = operator_note
    return encoded


def decode_queued_vars(raw: object) -> tuple[dict[str, Any], str | None]:
    """Split queued variables into trigger variables and an optional transported ``operator_note``."""
    if not isinstance(raw, dict):
        return {}, None
    operator_note: str | None = None
    variables: dict[str, Any] = {}
    for key, value in raw.items():
        if key == QUEUED_OPERATOR_NOTE_KEY:
            if isinstance(value, str):
                operator_note = value
            continue
        variables[key] = value
    return variables, operator_note


@dataclass(frozen=True, slots=True)
class RunRequest:
    """One run to execute; serializable with :meth:`to_json`/:meth:`from_json`."""

    project: str
    loop: str
    trigger: str
    run_id: str
    initial_vars: dict[str, Any] = field(default_factory=dict)
    attempt: int = 0
    retry_of: str = ""
    replay_of: str = ""
    spec_snapshot: str = ""
    note: str = ""
    # Prompt/operator note when it differs from the display ``note`` (e.g. engine-generated labels).
    operator_note: str | None = None
    # Recorded origin of the note (``mcp`` = untrusted); empty for legacy/derived requests.
    note_origin: str = ""
    actor: str | None = None
    resume_id: str | None = None
    dispatch_id: str = ""  # unique token of one dispatch; a resume without one gets a fresh UUID
    chain_key: str = ""
    held_scope: str = ""
    # Optional handoff of a run lease a dispatcher already acquired in this process. Empty for
    # normal requests and omitted from the serialized form, so existing manifests stay unchanged.
    lease_token: str = ""
    # A dispatcher already claimed the queued record as `running`; a remote orchestrator
    # (whose own lease it acquired) must replace that record rather than a `queued` one.
    # Omitted from the serialized form when false.
    record_claimed: bool = False
    # The submitting process already holds the run slot claim (or the caller does); the
    # worker/job must not take a second claim and must not release it.
    # Omitted from the serialized form when false.
    claim_held: bool = False
    # Parent run id of the deliberate nested alert_route hotfix start (ADR 0045). Not a
    # general bypass; omitted when empty.
    nested_under: str = ""

    def __post_init__(self) -> None:
        for name in ("project", "loop", "trigger", "run_id"):
            _require_non_empty_str(name, getattr(self, name))
        variables = _require_variables(self.initial_vars)
        if isinstance(self.attempt, bool) or not isinstance(self.attempt, int) or self.attempt < 0:
            raise _invalid_field("attempt")
        for name in (
            "retry_of",
            "replay_of",
            "spec_snapshot",
            "note",
            "note_origin",
            "chain_key",
            "dispatch_id",
            "held_scope",
            "lease_token",
            "nested_under",
        ):
            _require_str(name, getattr(self, name))
        for name in ("actor", "resume_id", "operator_note"):
            _require_optional_str(name, getattr(self, name))
        _require_bool("record_claimed", self.record_claimed)
        _require_bool("claim_held", self.claim_held)
        if self.resume_id and not self.dispatch_id:
            object.__setattr__(self, "dispatch_id", uuid.uuid4().hex)
        object.__setattr__(self, "initial_vars", dict(variables))

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready mapping including the schema version."""
        data = {
            "version": SCHEMA_VERSION,
            "project": self.project,
            "loop": self.loop,
            "trigger": self.trigger,
            "run_id": self.run_id,
            "initial_vars": dict(self.initial_vars),
            "attempt": self.attempt,
            "retry_of": self.retry_of,
            "replay_of": self.replay_of,
            "spec_snapshot": self.spec_snapshot,
            "note": self.note,
            "actor": self.actor,
            "resume_id": self.resume_id,
            "dispatch_id": self.dispatch_id,
            "chain_key": self.chain_key,
            "held_scope": self.held_scope,
        }
        if self.operator_note is not None:
            data["operator_note"] = self.operator_note
        if self.note_origin:
            data["note_origin"] = self.note_origin
        if self.lease_token:
            data["lease_token"] = self.lease_token
        if self.record_claimed:
            data["record_claimed"] = True
        if self.claim_held:
            data["claim_held"] = True
        if self.nested_under:
            data["nested_under"] = self.nested_under
        return data

    def to_json(self) -> str:
        """Canonical JSON text of the request (including ``version``)."""
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> RunRequest:
        """Parse and validate a serialized request; raises :class:`ValueError` on bad data."""
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as e:
            raise ValueError(t("runrequest.invalid_json")) from e
        if not isinstance(data, dict):
            raise ValueError(t("runrequest.invalid_json"))
        version = data.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version != SCHEMA_VERSION:
            raise ValueError(t("runrequest.unsupported_version", version=version))
        missing = [key for key in _REQUIRED if key not in data]
        if missing:
            raise ValueError(t("runrequest.missing_field", field=missing[0]))
        extra = sorted(set(data) - _ALLOWED)
        if extra:
            raise ValueError(t("runrequest.unknown_field", field=extra[0]))
        return cls(
            project=data["project"],
            loop=data["loop"],
            trigger=data["trigger"],
            run_id=data["run_id"],
            initial_vars=data["initial_vars"],
            attempt=data["attempt"],
            retry_of=data.get("retry_of", ""),
            replay_of=data.get("replay_of", ""),
            spec_snapshot=data.get("spec_snapshot", ""),
            note=data.get("note", ""),
            operator_note=data.get("operator_note"),
            note_origin=data.get("note_origin", ""),
            actor=data.get("actor"),
            resume_id=data.get("resume_id"),
            dispatch_id=data.get("dispatch_id", ""),
            chain_key=data.get("chain_key", ""),
            held_scope=data.get("held_scope", ""),
            lease_token=data.get("lease_token", ""),
            record_claimed=data.get("record_claimed", False),
            claim_held=data.get("claim_held", False),
            nested_under=data.get("nested_under", ""),
        )
