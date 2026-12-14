"""Run artifacts port (ADR 0082; the port ADR 0075 plans for #141): a run's durable bytes in an interchangeable store.

Today the only artifact is a run's checkpoint bundle (:mod:`fabrikant.checkpoint`). The store is an operator setting
per installation (:data:`STORE_ENV`), never chosen by a spec:

- ``directory`` — files under the run directory (``<runs>/<project>/<run_id>.<kind>``) or under
  :data:`DIR_ENV`. The default on a host and in the Docker sandbox. On Kubernetes it needs storage every run job
  can reach (``ReadWriteMany``): :func:`check_setup` warns, and refuses where runs leave the server pod.
- ``database`` — ``bytea``/``BLOB`` chunks in the run store (table ``run_artifact_chunks``, SQLite and PostgreSQL). The
  default on Kubernetes (``KUBERNETES_SERVICE_HOST`` set): the run store is the one place every run job reaches.

Every adapter stores at most :data:`MAX_BYTES` per artifact (:class:`ArtifactTooLarge`). Which store holds an
artifact is the caller's record (the run record names the checkpoint's store), so switching the setting keeps old
artifacts readable: :func:`store_for` opens any store by name. Retention beyond "delete when consumed" is #493; an
``s3`` adapter is #492, a code-host adapter #495.
"""

from __future__ import annotations

import os
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path

from . import config
from .i18n import t
from .safepath import real_path_below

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


class ArtifactKind(StrEnum):
    """What a run artifact is."""

    CHECKPOINT = "checkpoint"  # the run's checkpoint bundle (ADR 0082)


class StoreName(StrEnum):
    """The adapters of the port."""

    DIRECTORY = "directory"
    DATABASE = "database"


class ArtifactStoreError(Exception):
    """The store is misconfigured or failed."""


class ArtifactTooLarge(ArtifactStoreError):
    """An artifact above :data:`MAX_BYTES`."""


class ArtifactStore(ABC):
    """The port: put, get and delete one artifact of a run (whole, never in part)."""

    name: StoreName

    @abstractmethod
    def put(self, project: str, run_id: str, kind: ArtifactKind, data: bytes) -> None:
        """Store ``data`` (replacing an older version); :class:`ArtifactTooLarge` above :data:`MAX_BYTES`."""

    @abstractmethod
    def get(self, project: str, run_id: str, kind: ArtifactKind) -> bytes | None:
        """The stored bytes; ``None`` if there are none."""

    @abstractmethod
    def delete(self, project: str, run_id: str, kind: ArtifactKind) -> None:
        """Remove the artifact (a missing one is no error)."""


def _check(project: str, run_id: str, data: bytes | None = None) -> None:
    """Valid ids (no path traversal) and the size cap."""
    from .runstore import valid_project, valid_run_id

    if not valid_project(project) or not valid_run_id(run_id):
        raise ArtifactStoreError(t("runartifacts.invalid_ids", project=project, run_id=run_id))
    if data is not None and len(data) > MAX_BYTES:
        raise ArtifactTooLarge(t("runartifacts.too_large", size=len(data), limit=MAX_BYTES))


class DirectoryStore(ArtifactStore):
    """Files under ``root/<project>/`` (default: the run directory, next to the run log)."""

    name = StoreName.DIRECTORY

    def __init__(self, root: Path | None = None):
        self.root = root

    def path(self, project: str, run_id: str, kind: ArtifactKind) -> Path:
        """Where the artifact lives: ``<root>/<project>/<run_id>.<kind>``.

        :class:`ArtifactStoreError` for an invalid id or a path that leaves the root (also through a symlink)."""
        _check(project, run_id)
        root = self.root if self.root is not None else config.RUNS_DIR
        try:
            return real_path_below(root, project, f"{run_id}.{kind}")
        except ValueError:
            raise ArtifactStoreError(t("runartifacts.path_escape", project=project, run_id=run_id, root=root)) from None

    def put(self, project: str, run_id: str, kind: ArtifactKind, data: bytes) -> None:
        _check(project, run_id, data)
        target = self.path(project, run_id, kind)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Atomic: a reader never sees half an artifact, a crash leaves the previous version.
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            Path(tmp).replace(target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def get(self, project: str, run_id: str, kind: ArtifactKind) -> bytes | None:
        target = self.path(project, run_id, kind)
        return target.read_bytes() if target.is_file() else None

    def delete(self, project: str, run_id: str, kind: ArtifactKind) -> None:
        self.path(project, run_id, kind).unlink(missing_ok=True)


class DatabaseStore(ArtifactStore):
    """``bytea``/``BLOB`` chunks of :data:`CHUNK_BYTES` in the run store's ``run_artifact_chunks`` table (migration 0015)."""

    name = StoreName.DATABASE

    @staticmethod
    def _sql():
        from .runstore import STORE

        return STORE.backend()

    def put(self, project: str, run_id: str, kind: ArtifactKind, data: bytes) -> None:
        _check(project, run_id, data)
        chunks = [data[i : i + CHUNK_BYTES] for i in range(0, len(data), CHUNK_BYTES)] or [b""]
        self._sql().artifact_put(run_id, kind.value, chunks)

    def get(self, project: str, run_id: str, kind: ArtifactKind) -> bytes | None:
        _check(project, run_id)
        return self._sql().artifact_get(run_id, kind.value)

    def delete(self, project: str, run_id: str, kind: ArtifactKind) -> None:
        _check(project, run_id)
        self._sql().artifact_delete(run_id, kind.value)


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
