"""Run artifacts port (ADR 0082; the port ADR 0075 plans for #141): a run's durable bytes in an interchangeable store.

The artifacts are a run's checkpoint bundle (:mod:`fabrikant.checkpoint`, ADR 0082), its workspace bundle and its
agent state (ADR 0075, #141). The store is an operator setting per installation (:data:`STORE_ENV`), never chosen by a
spec:

- ``directory`` — files under the run directory (``<runs>/<project>/<run_id>.<kind>``) or under
  :data:`DIR_ENV`. The default on a host and in the Docker sandbox. On Kubernetes it needs storage every run job
  can reach (``ReadWriteMany``): :func:`check_setup` warns, and refuses where runs leave the server pod.
- ``database`` — ``bytea``/``BLOB`` chunks in the run store (table ``run_artifact_chunks``, SQLite and PostgreSQL). The
  default on Kubernetes (``KUBERNETES_SERVICE_HOST`` set): the run store is the one place every run job reaches.

Every adapter stores at most :data:`MAX_BYTES` per artifact (:class:`ArtifactTooLarge`). A missing artifact reads as
:class:`ArtifactNotFound` (a typed error, not ``None``), and :meth:`ArtifactStore.exists` tests for it without
fetching the payload. Which store holds an artifact is the caller's record (the run record names the checkpoint's
store), so switching the setting keeps old artifacts readable: :func:`store_for` opens any store by name. Step-declared
artifacts (``step-*`` kinds) are deleted by the engine when the run ends through :meth:`ArtifactStore.delete_prefix`;
retention of the other kinds beyond "delete when consumed" is #493 (an ``s3`` adapter is #492, a code-host adapter
#495).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from . import config
from .i18n import t
from .safepath import real_path_below

if TYPE_CHECKING:
    from .runstore_sql import SqlRunStore

STORE_ENV = "FABRIKANT_CHECKPOINT_STORE"
DIR_ENV = "FABRIKANT_CHECKPOINT_DIR"
#: Set in every Kubernetes pod: the installation runs on a cluster.
KUBERNETES_ENV = "KUBERNETES_SERVICE_HOST"
#: Upper bound of one artifact (a checkpoint bundle beyond it is not stored).
MAX_BYTES = 64 * 1024 * 1024
#: Size of one ``database`` chunk (one row of ``run_artifact_chunks``).
CHUNK_BYTES = 1024 * 1024
#: The launcher that runs in the server process (runs share its volume).
_SERVER_LAUNCHER = "inprocess"


class ArtifactError(Exception):
    """Base error of the run-artifacts port."""


class ArtifactStoreError(ArtifactError):
    """The store is misconfigured or failed (invalid reference, path escape, I/O error)."""


class ArtifactTooLarge(ArtifactStoreError):
    """An artifact above :data:`MAX_BYTES`."""


class ArtifactNotFound(ArtifactStoreError):
    """No artifact is stored for this reference."""


class AgentStateError(ArtifactError):
    """The stored agent state is not valid JSON of the expected shape."""


class ArtifactKind(StrEnum):
    """What a run artifact is."""

    CHECKPOINT = "checkpoint"  # the run's checkpoint bundle (ADR 0082)
    WORKSPACE_BUNDLE = "workspace-bundle"  # the paused run's workspace (ADR 0075, #141)
    AGENT_STATE = "agent-state"  # the paused run's agent state (ADR 0075, #141)


#: Prefix of step-declared artifact kinds (``coverage`` → ``step-coverage``) in the port namespace.
STEP_KIND_PREFIX = "step-"
# Step-declared artifact kinds are free names (`coverage`, `sarif`, ...) under this port-level prefix.
_STEP_KIND_RE = re.compile(rf"^{re.escape(STEP_KIND_PREFIX)}[a-z0-9][a-z0-9._-]{{0,63}}$")
# A prefix accepted by :meth:`ArtifactStore.delete_prefix` (same shape as a kind; may end in `-`).
_PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def step_kind(kind: str) -> str:
    """The port kind of a step-declared artifact kind (``coverage`` → ``step-coverage``)."""
    return f"{STEP_KIND_PREFIX}{kind}"


def kind_name(kind: ArtifactKind | str) -> str:
    """The wire/path name of an artifact kind (enum value or free step kind)."""
    return kind.value if isinstance(kind, ArtifactKind) else str(kind)


class StoreName(StrEnum):
    """The adapters of the port."""

    DIRECTORY = "directory"
    DATABASE = "database"


@dataclass(frozen=True)
class ArtifactRef:
    """Typed address of one run artifact: project, run id and kind.

    Ids are validated on construction (path traversal is refused with :class:`ArtifactStoreError`) so an
    invalid reference never reaches an adapter's path handling."""

    project: str
    run_id: str
    kind: ArtifactKind | str

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", _check(self.project, self.run_id, self.kind))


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
            raise AgentStateError(t("runartifacts.agent_state_invalid", error=exc)) from None
        if not isinstance(raw, dict):
            raise AgentStateError(t("runartifacts.agent_state_invalid", error="expected a JSON object"))
        return cls(
            session_ids=_string_tuple(raw, "session_ids"),
            checkpoints=_string_tuple(raw, "checkpoints"),
        )


def _string_tuple(raw: dict[object, object], key: str) -> tuple[str, ...]:
    value = raw.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise AgentStateError(t("runartifacts.agent_state_invalid", error=f"{key} must be a list of strings"))
    return tuple(value)


class ArtifactStore(ABC):
    """The port: put, get, delete and test one artifact of a run (whole, never in part).

    Implementations must be safe for concurrent writers to the same run: a reader sees either an older complete
    artifact or a newer complete artifact, never a partial blend.
    """

    name: StoreName

    @abstractmethod
    def put(self, project: str, run_id: str, kind: ArtifactKind | str, data: bytes) -> None:
        """Store ``data`` (replacing an older version); :class:`ArtifactTooLarge` above :data:`MAX_BYTES`."""

    @abstractmethod
    def get(self, project: str, run_id: str, kind: ArtifactKind | str) -> bytes:
        """The stored bytes; :class:`ArtifactNotFound` if there is none."""

    @abstractmethod
    def delete(self, project: str, run_id: str, kind: ArtifactKind | str) -> None:
        """Remove the artifact (a missing one is no error)."""

    @abstractmethod
    def exists(self, project: str, run_id: str, kind: ArtifactKind | str) -> bool:
        """Whether an artifact is stored for this reference."""

    @abstractmethod
    def delete_prefix(self, project: str, run_id: str, prefix: str) -> int:
        """Delete every artifact of the run whose kind starts with ``prefix``; returns the number of kinds removed."""


def _check_ids(project: str, run_id: str, kind: object) -> None:
    """Validate the path-like ids of a reference (no traversal)."""
    from .runstore import valid_project, valid_run_id

    if not valid_project(project) or not valid_run_id(run_id) or "\x00" in project or "\x00" in run_id:
        raise ArtifactStoreError(t("runartifacts.invalid_ids", project=project, run_id=run_id, kind=str(kind)))


def _check(project: str, run_id: str, kind: ArtifactKind | str, data: bytes | None = None) -> ArtifactKind | str:
    """Valid ids (no path traversal), a known or step-prefixed kind and the size cap."""
    if isinstance(kind, ArtifactKind):
        normalized: ArtifactKind | str = kind
    else:
        try:
            normalized = ArtifactKind(kind)
        except ValueError:
            if not isinstance(kind, str) or not _STEP_KIND_RE.fullmatch(kind):
                raise ArtifactStoreError(
                    t("runartifacts.invalid_ids", project=project, run_id=run_id, kind=str(kind))
                ) from None
            normalized = kind
    _check_ids(project, run_id, kind_name(normalized))
    if data is not None and len(data) > MAX_BYTES:
        raise ArtifactTooLarge(t("runartifacts.too_large", size=len(data), limit=MAX_BYTES))
    return normalized


def _check_prefix(project: str, run_id: str, prefix: str) -> None:
    """Valid ids plus a kind prefix accepted by :meth:`ArtifactStore.delete_prefix`."""
    _check_ids(project, run_id, prefix)
    if not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix):
        raise ArtifactStoreError(t("runartifacts.invalid_ids", project=project, run_id=run_id, kind=str(prefix)))


class DirectoryStore(ArtifactStore):
    """Files under ``root/<project>/`` (default: the run directory, next to the run log)."""

    name = StoreName.DIRECTORY

    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root is not None else None

    def _root(self) -> Path:
        return self.root if self.root is not None else config.RUNS_DIR

    def path(self, project: str, run_id: str, kind: ArtifactKind | str) -> Path:
        """Where the artifact lives: ``<root>/<project>/<run_id>.<kind>``.

        :class:`ArtifactStoreError` for an invalid id or a path that leaves the root (also through a symlink)."""
        kind = _check(project, run_id, kind)
        root = self._root()
        try:
            return real_path_below(root, project, f"{run_id}.{kind_name(kind)}")
        except ValueError:
            raise ArtifactStoreError(
                t("runartifacts.path_escape", project=project, run_id=run_id, kind=kind_name(kind), root=root)
            ) from None

    def put(self, project: str, run_id: str, kind: ArtifactKind | str, data: bytes) -> None:
        kind = _check(project, run_id, kind, data)
        target = self.path(project, run_id, kind)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Atomic: a reader never sees half an artifact, a crash leaves the previous version.
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            Path(tmp).replace(target)
        except OSError as e:
            Path(tmp).unlink(missing_ok=True)
            raise ArtifactStoreError(t("runartifacts.store_error", error=e)) from e
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def get(self, project: str, run_id: str, kind: ArtifactKind | str) -> bytes:
        kind = _check(project, run_id, kind)
        target = self.path(project, run_id, kind)
        try:
            return target.read_bytes()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            raise ArtifactNotFound(
                t("runartifacts.not_found", project=project, run_id=run_id, kind=kind_name(kind))
            ) from None
        except OSError as e:
            raise ArtifactStoreError(t("runartifacts.store_error", error=e)) from e

    def delete(self, project: str, run_id: str, kind: ArtifactKind | str) -> None:
        kind = _check(project, run_id, kind)
        try:
            self.path(project, run_id, kind).unlink(missing_ok=True)
        except OSError as e:
            raise ArtifactStoreError(t("runartifacts.store_error", error=e)) from e

    def exists(self, project: str, run_id: str, kind: ArtifactKind | str) -> bool:
        kind = _check(project, run_id, kind)
        return self.path(project, run_id, kind).is_file()

    def delete_prefix(self, project: str, run_id: str, prefix: str) -> int:
        _check_prefix(project, run_id, prefix)
        root = self._root()
        try:
            project_dir = real_path_below(root, project)
        except ValueError:
            raise ArtifactStoreError(
                t("runartifacts.path_escape", project=project, run_id=run_id, kind=prefix, root=root)
            ) from None
        if not project_dir.is_dir():
            return 0
        stem = f"{run_id}."
        removed = 0
        try:
            for entry in project_dir.iterdir():
                if not entry.name.startswith(stem):
                    continue
                kind = entry.name[len(stem) :]
                if not kind.startswith(prefix) or (entry.is_dir() and not entry.is_symlink()):
                    continue
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError as e:
            raise ArtifactStoreError(t("runartifacts.store_error", error=e)) from e
        return removed


class DatabaseStore(ArtifactStore):
    """``bytea``/``BLOB`` chunks of :data:`CHUNK_BYTES` in the run store's ``run_artifact_chunks`` table (migration 0015)."""

    name = StoreName.DATABASE

    @staticmethod
    def _sql() -> SqlRunStore:
        from .runstore import sql_store

        return sql_store()

    def put(self, project: str, run_id: str, kind: ArtifactKind | str, data: bytes) -> None:
        kind = _check(project, run_id, kind, data)
        chunks = [data[i : i + CHUNK_BYTES] for i in range(0, len(data), CHUNK_BYTES)] or [b""]
        self._sql().artifact_put(run_id, kind_name(kind), chunks)

    def get(self, project: str, run_id: str, kind: ArtifactKind | str) -> bytes:
        kind = _check(project, run_id, kind)
        data = self._sql().artifact_get(run_id, kind_name(kind))
        if data is None:
            raise ArtifactNotFound(t("runartifacts.not_found", project=project, run_id=run_id, kind=kind_name(kind)))
        return data

    def delete(self, project: str, run_id: str, kind: ArtifactKind | str) -> None:
        kind = _check(project, run_id, kind)
        self._sql().artifact_delete(run_id, kind_name(kind))

    def exists(self, project: str, run_id: str, kind: ArtifactKind | str) -> bool:
        kind = _check(project, run_id, kind)
        return self._sql().artifact_get(run_id, kind_name(kind)) is not None

    def delete_prefix(self, project: str, run_id: str, prefix: str) -> int:
        _check_prefix(project, run_id, prefix)
        return self._sql().artifact_delete_prefix(run_id, prefix)


def on_kubernetes(env: Mapping[str, str] | None = None) -> bool:
    """Whether this process runs in a Kubernetes pod."""
    env = os.environ if env is None else env
    return bool(env.get(KUBERNETES_ENV, "").strip())


def configured_store_name(env: Mapping[str, str] | None = None) -> StoreName:
    """The installation's store (:data:`STORE_ENV`); unset: ``database`` on Kubernetes, else ``directory``.

    Raises :class:`ArtifactStoreError` for an unknown value."""
    env = os.environ if env is None else env
    value = env.get(STORE_ENV, "").strip().lower()
    if not value:
        return StoreName.DATABASE if on_kubernetes(env) else StoreName.DIRECTORY
    try:
        return StoreName(value)
    except ValueError:
        raise ArtifactStoreError(
            t("runartifacts.unknown_store", var=STORE_ENV, value=value, known=", ".join(StoreName))
        ) from None


def store_for(name: str, env: Mapping[str, str] | None = None) -> ArtifactStore:
    """The adapter named ``name`` (a run record's store, or the configured one)."""
    env = os.environ if env is None else env
    try:
        store = StoreName(name)
    except ValueError:
        raise ArtifactStoreError(
            t("runartifacts.unknown_store", var=STORE_ENV, value=name, known=", ".join(StoreName))
        ) from None
    if store is StoreName.DATABASE:
        return DatabaseStore()
    directory = env.get(DIR_ENV, "").strip()
    return DirectoryStore(Path(directory) if directory else None)


def configured_store(env: Mapping[str, str] | None = None) -> ArtifactStore:
    """The adapter of the installation's store (:func:`configured_store_name`)."""
    return store_for(configured_store_name(env), env)


def check_setup(env: Mapping[str, str] | None = None) -> list[str]:
    """The setup check of the store (server start; the ``fabrikant doctor`` of #186 will reuse it): warnings.

    ``directory`` on Kubernetes needs storage that every run job can reach (``ReadWriteMany``). Runs in the server
    pod (launcher ``inprocess``) share its data volume: a warning. A launcher that starts runs elsewhere without
    :data:`DIR_ENV` (a shared mount) is refused. Raises :class:`ArtifactStoreError` for an unknown store or the
    refusal."""
    env = os.environ if env is None else env
    name = configured_store_name(env)
    if name is not StoreName.DIRECTORY or not on_kubernetes(env):
        return []
    launcher = env.get(config.LAUNCHER_ENV, "").strip() or config.DEFAULT_LAUNCHER
    shared = env.get(DIR_ENV, "").strip()
    if launcher != _SERVER_LAUNCHER and not shared:
        raise ArtifactStoreError(t("runartifacts.directory_refused", var=STORE_ENV, dir_var=DIR_ENV, launcher=launcher))
    return [t("runartifacts.directory_on_kubernetes", var=STORE_ENV, dir_var=DIR_ENV)]
