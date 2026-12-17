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
from dataclasses import dataclass, field
from typing import Any

from .i18n import t

SCHEMA_VERSION = 1
_REQUIRED = ("version", "project", "loop", "trigger", "run_id", "initial_vars", "attempt")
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
    "actor",
    "resume_id",
    "chain_key",
)
_ALLOWED = frozenset(("version", *_FIELDS))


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
    actor: str | None = None
    resume_id: str | None = None
    chain_key: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.initial_vars, dict):
            raise ValueError(t("runrequest.invalid_field", field="initial_vars"))
        object.__setattr__(self, "initial_vars", dict(self.initial_vars))

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready mapping including the schema version."""
        return {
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
            "chain_key": self.chain_key,
        }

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
        if data.get("version") != SCHEMA_VERSION:
            raise ValueError(t("runrequest.unsupported_version", version=data.get("version")))
        missing = [key for key in _REQUIRED if key not in data]
        if missing:
            raise ValueError(t("runrequest.missing_field", field=missing[0]))
        extra = sorted(set(data) - _ALLOWED)
        if extra:
            raise ValueError(t("runrequest.unknown_field", field=extra[0]))
        for key in ("project", "loop", "trigger", "run_id"):
            if not isinstance(data[key], str) or not data[key]:
                raise ValueError(t("runrequest.invalid_field", field=key))
        variables = data["initial_vars"]
        if not isinstance(variables, dict) or not all(isinstance(k, str) for k in variables):
            raise ValueError(t("runrequest.invalid_field", field="initial_vars"))
        attempt = data["attempt"]
        if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 0:
            raise ValueError(t("runrequest.invalid_field", field="attempt"))
        for key in ("retry_of", "replay_of", "spec_snapshot", "note", "chain_key"):
            if key in data and not isinstance(data[key], str):
                raise ValueError(t("runrequest.invalid_field", field=key))
        for key in ("actor", "resume_id"):
            if key in data and data[key] is not None and not isinstance(data[key], str):
                raise ValueError(t("runrequest.invalid_field", field=key))
        return cls(
            project=data["project"],
            loop=data["loop"],
            trigger=data["trigger"],
            run_id=data["run_id"],
            initial_vars=dict(variables),
            attempt=attempt,
            retry_of=data.get("retry_of", ""),
            replay_of=data.get("replay_of", ""),
            spec_snapshot=data.get("spec_snapshot", ""),
            note=data.get("note", ""),
            actor=data.get("actor"),
            resume_id=data.get("resume_id"),
            chain_key=data.get("chain_key", ""),
        )
