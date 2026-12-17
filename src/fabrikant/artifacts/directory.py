"""Directory adapter of the run-artifacts port: files under a local root directory.

Layout: ``<root>/<project>/<run_id>.<kind>``. The default root is
``<runs>/artifacts`` (``config.RUNS_DIR / "artifacts"``), overridden by
``FABRIKANT_ARTIFACTS_DIR``. Writes go through a unique temporary file in the target directory
and an atomic ``replace``: concurrent writers to the same artifact each land a complete version,
and a reader never observes a partial write.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from .. import config
from ..i18n import t
from ..safepath import real_path_below
from . import port
from .port import Artifact, ArtifactNotFound, ArtifactRef, ArtifactStore, ArtifactStoreError, ArtifactTooLarge

#: Subdirectory of the runs directory used when ``FABRIKANT_ARTIFACTS_DIR`` is unset.
DEFAULT_SUBDIR = "artifacts"


class DirectoryStore(ArtifactStore):
    """Run artifacts as files under ``root`` (default: ``<runs>/artifacts``)."""

    name = "directory"

    def __init__(self, root: Path | str | None = None, *, max_bytes: int | None = None):
        self.root = Path(root) if root is not None else None
        self.max_bytes = max_bytes

    def _root(self) -> Path:
        return self.root if self.root is not None else config.RUNS_DIR / DEFAULT_SUBDIR

    def path(self, ref: ArtifactRef) -> Path:
        """Path of ``ref``: ``<root>/<project>/<run_id>.<kind>``.

        Raises :class:`ArtifactStoreError` when the path would leave the root (also via a symlink)."""
        root = self._root()
        try:
            return real_path_below(root, ref.project, f"{ref.run_id}.{ref.kind.value}")
        except ValueError:
            raise ArtifactStoreError(
                t("artifacts.path_escape", project=ref.project, run_id=ref.run_id, kind=ref.kind.value, root=root)
            ) from None

    def put(self, artifact: Artifact) -> None:
        limit = port.MAX_BYTES if self.max_bytes is None else self.max_bytes
        if artifact.size > limit:
            raise ArtifactTooLarge(
                t(
                    "artifacts.too_large",
                    kind=artifact.ref.kind.value,
                    run_id=artifact.ref.run_id,
                    size=artifact.size,
                    limit=limit,
                )
            )
        target = self.path(artifact.ref)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(artifact.data)
                fh.flush()
                os.fsync(fh.fileno())
            Path(tmp).replace(target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def get(self, ref: ArtifactRef) -> Artifact:
        target = self.path(ref)
        try:
            data = target.read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            raise ArtifactNotFound(
                t("artifacts.not_found", project=ref.project, run_id=ref.run_id, kind=ref.kind.value)
            ) from None
        return Artifact(ref=ref, data=data)

    def delete(self, ref: ArtifactRef) -> None:
        self.path(ref).unlink(missing_ok=True)

    def exists(self, ref: ArtifactRef) -> bool:
        return self.path(ref).is_file()
