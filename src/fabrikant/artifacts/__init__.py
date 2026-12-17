"""Run artifacts port and adapters (ADR 0075, #141).

The port stores a run's workspace bundle and agent state across a pause. Today's adapter is the
local ``directory`` store; the database adapter follows in #141.2 and pause/resume wiring in
#141.3. Resolve a store through :func:`configured_store` or :func:`create_store`.
"""

from __future__ import annotations

from .directory import DirectoryStore
from .port import (
    MAX_BYTES,
    AgentState,
    AgentStateError,
    Artifact,
    ArtifactError,
    ArtifactKind,
    ArtifactNotFound,
    ArtifactRef,
    ArtifactStore,
    ArtifactStoreError,
    ArtifactTooLarge,
)
from .registry import (
    ADAPTERS,
    DEFAULT_STORE,
    DIR_ENV,
    STORE_ENV,
    configured_store,
    create_store,
    known_adapters,
)

__all__ = [
    "ADAPTERS",
    "DEFAULT_STORE",
    "DIR_ENV",
    "MAX_BYTES",
    "STORE_ENV",
    "AgentState",
    "AgentStateError",
    "Artifact",
    "ArtifactError",
    "ArtifactKind",
    "ArtifactNotFound",
    "ArtifactRef",
    "ArtifactStore",
    "ArtifactStoreError",
    "ArtifactTooLarge",
    "DirectoryStore",
    "configured_store",
    "create_store",
    "known_adapters",
]
