"""Run-artifacts port (ADR 0075, #141): store and fetch a run's artifacts across a pause.

A run paused across a restart (or on Kubernetes, across orchestrator jobs) leaves two durable
artifacts behind: the workspace bundle (the run's worktree state) and the agent state (session ids
and checkpoints). This module defines the typed contract and its models; adapters live next to it
(:mod:`fabrikant.artifacts.directory`) and are selected through
:mod:`fabrikant.artifacts.registry`.

Every artifact is bounded by :data:`MAX_BYTES` (a larger put fails with :class:`ArtifactTooLarge`),
a missing artifact reads as :class:`ArtifactNotFound` (a typed error, not ``None``), and adapters
accept concurrent writers for the same run without exposing a partially written artifact.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum

from ..i18n import t

#: Upper bound of one stored artifact.
MAX_BYTES = 256 * 1024 * 1024


class ArtifactError(Exception):
    """Base error of the run-artifacts port."""


class ArtifactStoreError(ArtifactError):
    """The store is misconfigured or failed (invalid reference, path escape, I/O error)."""


class ArtifactTooLarge(ArtifactStoreError):
    """An artifact above the configured size limit (:data:`MAX_BYTES` by default)."""


class ArtifactNotFound(ArtifactStoreError):
    """No artifact is stored for this reference."""


class AgentStateError(ArtifactError):
    """The stored agent state is not valid JSON of the expected shape."""


class ArtifactKind(StrEnum):
    """The kinds of run artifacts kept across a pause."""

    WORKSPACE_BUNDLE = "workspace-bundle"
    AGENT_STATE = "agent-state"


@dataclass(frozen=True)
class ArtifactRef:
    """Typed address of one run artifact: project, run id and kind.

    Ids are validated on construction (path traversal is refused with :class:`ArtifactError`) so an
    invalid reference never reaches an adapter's path handling.
    """

    project: str
    run_id: str
    kind: ArtifactKind

    def __post_init__(self) -> None:
        from ..runstore import valid_project, valid_run_id

        if (
            not valid_project(self.project)
            or not valid_run_id(self.run_id)
            or "\x00" in self.project
            or "\x00" in self.run_id
        ):
            raise ArtifactError(
                t("artifacts.invalid_ref", project=self.project, run_id=self.run_id, kind=str(self.kind))
            )
        try:
            kind = ArtifactKind(self.kind)
        except ValueError:
            raise ArtifactError(
                t("artifacts.invalid_ref", project=self.project, run_id=self.run_id, kind=str(self.kind))
            ) from None
        object.__setattr__(self, "kind", kind)


@dataclass(frozen=True)
class Artifact:
    """One artifact payload and its reference."""

    ref: ArtifactRef
    data: bytes

    @property
    def size(self) -> int:
        """Payload size in bytes."""
        return len(self.data)


@dataclass(frozen=True)
class AgentState:
    """Agent state persisted with a paused run: the backend session ids and resume checkpoints."""

    session_ids: tuple[str, ...] = ()
    checkpoints: tuple[str, ...] = ()

    def to_bytes(self) -> bytes:
        """Serialize as canonical UTF-8 JSON for an ``agent-state`` artifact."""
        payload = {"session_ids": list(self.session_ids), "checkpoints": list(self.checkpoints)}
        return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")

    @classmethod
    def from_bytes(cls, data: bytes) -> AgentState:
        """Parse :meth:`to_bytes` output; :class:`AgentStateError` for malformed data."""
        try:
            raw = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AgentStateError(t("artifacts.agent_state_invalid", error=exc)) from None
        if not isinstance(raw, dict):
            raise AgentStateError(t("artifacts.agent_state_invalid", error="expected a JSON object"))
        return cls(
            session_ids=_string_tuple(raw, "session_ids"),
            checkpoints=_string_tuple(raw, "checkpoints"),
        )


def _string_tuple(raw: dict[object, object], key: str) -> tuple[str, ...]:
    value = raw.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise AgentStateError(t("artifacts.agent_state_invalid", error=f"{key} must be a list of strings"))
    return tuple(value)


class ArtifactStore(ABC):
    """The port: store, fetch and delete whole run artifacts.

    Implementations must be safe for concurrent writers to the same run: a reader sees either an
    older complete artifact or a newer complete artifact, never a partial blend.
    """

    name: str

    @abstractmethod
    def put(self, artifact: Artifact) -> None:
        """Store ``artifact`` (replacing an older version of the same reference)."""

    @abstractmethod
    def get(self, ref: ArtifactRef) -> Artifact:
        """Fetch the artifact; :class:`ArtifactNotFound` if it does not exist."""

    @abstractmethod
    def delete(self, ref: ArtifactRef) -> None:
        """Remove the artifact; deleting a missing one is not an error."""

    @abstractmethod
    def exists(self, ref: ArtifactRef) -> bool:
        """Whether an artifact is stored for ``ref``."""
