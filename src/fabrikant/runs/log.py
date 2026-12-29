"""Run log port (ADR 0083, amending ADR 0034 decision 7; ADR 0075 stage 2): append, read from an offset, close.

A run's raw log is text the engine appends to line by line and readers (the ``GET /api/run/<id>/log``
endpoint, live streaming ADR 0038) consume by byte offset. The port keeps the file adapter's behaviour
identical — default ``<runs>/<project>/<run_id>.log`` — and adds the ``database`` adapter so a run
orchestrator anywhere (a Kubernetes Job) can stream output where the server reads it: ordered chunks in the
run store (``run_log_heads``/``run_log_chunks``, migration 0016; SQLite and PostgreSQL). Executions never
write to the database (ADR 0075): the orchestrator appends, steps only stream their output to it.

The store is an operator setting per installation (:data:`STORE_ENV`), never chosen by a spec: ``file`` by
default on a host, ``database`` on Kubernetes (like :mod:`fabrikant.runs.artifacts`). A run log is capped at
:data:`MAX_BYTES`; object storage for larger raw transcripts can be added later behind this same port
(ADR 0075 open question 4, answered by the cap for now).

Offsets are byte offsets into the UTF-8 log, exactly as the SSE stream uses them (``Last-Event-ID``).
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from .. import config
from ..i18n import t
from ..safepath import path_below
from .artifacts import on_kubernetes

if TYPE_CHECKING:
    from .store_sql import SqlRunStore

STORE_ENV = "FABRIKANT_RUN_LOG_STORE"
DIR_ENV = "FABRIKANT_RUN_LOG_DIR"
#: Per-run size cap of the raw log (ADR 0083): appends beyond it fail instead of growing a store unbounded.
MAX_BYTES = 64 * 1024 * 1024
#: Maximum size of one ``database`` chunk (one row of ``run_log_chunks``); appends coalesce into the
#: tail chunk while it is below this, so small (per-line) appends do not become one row each.
CHUNK_BYTES = 64 * 1024


class StoreName(StrEnum):
    """The adapters of the port."""

    FILE = "file"
    DATABASE = "database"


class RunLogError(Exception):
    """The run log store is misconfigured or failed (invalid ids, size cap exceeded)."""


class RunLogTooLarge(RunLogError):
    """An append would grow the run log beyond :data:`MAX_BYTES`."""


def _valid(project: str | None, run_id: str) -> bool:
    from .store import valid_project, valid_run_id

    return valid_run_id(run_id) and (project is None or valid_project(project))


def _check_writable(project: str, run_id: str) -> None:
    if not _valid(project, run_id):
        raise RunLogError(t("runlog.invalid_ids", project=project, run_id=run_id))


class RunLogStore(ABC):
    """The port: append bytes, read from a byte offset, ask for existence, close.

    ``append`` returns the log's new total byte size. Reads are tolerant like the old file readers:
    an invalid id/project or a missing log reads as empty / ``None`` / ``False``, never an error.
    ``project=None`` on read means "the run's log, whichever project holds it" (run ids are unique)."""

    name: StoreName

    @abstractmethod
    def append(self, project: str, run_id: str, data: bytes) -> int:
        """Append ``data``; returns the new total size. :class:`RunLogTooLarge` beyond :data:`MAX_BYTES`."""

    @abstractmethod
    def read_from(self, project: str | None, run_id: str, offset: int = 0, *, limit: int | None = None) -> bytes:
        """Bytes from byte ``offset`` (at most ``limit``); empty if there is no such log."""

    @abstractmethod
    def exists(self, project: str | None, run_id: str) -> bool:
        """Whether a log exists for the run (optionally restricted to ``project``)."""

    def read_text(self, project: str | None, run_id: str) -> str | None:
        """The whole log as text; ``None`` if there is none (the pre-port ``get_run_log`` contract)."""
        if not self.exists(project, run_id):
            return None
        return self.read_from(project, run_id).decode("utf-8", errors="replace")

    def append_text(self, project: str, run_id: str, text: str) -> int:
        """Append ``text`` (UTF-8); returns the new total byte size."""
        return self.append(project, run_id, text.encode("utf-8"))

    def close(self) -> None:
        """Release held resources (both adapters open per call, so this is a no-op today)."""
        return None

    def __enter__(self) -> RunLogStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class FileRunLogStore(RunLogStore):
    """``<root>/<project>/<run_id>.log`` files (the pre-port behaviour, byte for byte)."""

    name = StoreName.FILE

    def __init__(self, root: Path | None = None):
        self.root = root

    def _root(self) -> Path:
        return self.root if self.root is not None else config.RUNS_DIR

    def path(self, project: str, run_id: str) -> Path:
        """Where the log lives: ``<root>/<project>/<run_id>.log``."""
        _check_writable(project, run_id)
        return path_below(self._root(), project, f"{run_id}.log")

    def find_path(self, project: str | None, run_id: str) -> Path | None:
        """The log's path (``project=None``: the first project directory holding it); None if missing/invalid."""
        if not _valid(project, run_id):
            return None
        if project:
            f = path_below(self._root(), project, f"{run_id}.log")
            return f if f.is_file() else None
        root = self._root()
        if root.is_dir():
            for d in root.iterdir():
                f = path_below(d, f"{run_id}.log")
                if f.is_file():
                    return f
        return None

    def append(self, project: str, run_id: str, data: bytes) -> int:
        target = self.path(project, run_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        with config._log_lock:
            size = target.stat().st_size if target.is_file() else 0
            if size + len(data) > MAX_BYTES:
                raise RunLogTooLarge(t("runlog.too_large", run_id=run_id, size=size + len(data), limit=MAX_BYTES))
            with target.open("ab") as f:
                f.write(data)
            return size + len(data)

    def read_from(self, project: str | None, run_id: str, offset: int = 0, *, limit: int | None = None) -> bytes:
        f = self.find_path(project, run_id)
        if f is None or offset < 0 or (limit is not None and limit <= 0):
            return b""
        try:
            with f.open("rb") as fh:
                fh.seek(offset)
                return fh.read() if limit is None else fh.read(limit)
        except OSError:
            return b""

    def exists(self, project: str | None, run_id: str) -> bool:
        return self.find_path(project, run_id) is not None


class DatabaseRunLogStore(RunLogStore):
    """Ordered ``bytea``/``BLOB`` chunks in the run store (``run_log_chunks``, migration 0016).

    Legacy file logs (``file`` store location) are a read fallback while no database log exists and are
    seeded once, before the first append's bytes, when that append creates the database log."""

    name = StoreName.DATABASE

    def __init__(self, legacy: FileRunLogStore | None = None, env: Mapping[str, str] | None = None):
        self._legacy = legacy if legacy is not None else _file_store_from_env(env)

    @staticmethod
    def _sql() -> SqlRunStore:
        from .store import sql_store

        return sql_store()

    def _legacy_bytes(self, project: str, run_id: str) -> bytes:
        """Leading bytes (up to the cap) of the run's legacy log file, if any.

        Seeding is irreversible once the database head exists, so an existing but unreadable file is
        an error rather than silently treated as absent."""
        path = self._legacy.find_path(project, run_id)
        if path is None:
            return b""
        try:
            with path.open("rb") as fh:
                return fh.read(MAX_BYTES)
        except OSError as e:
            raise RunLogError(t("runlog.legacy_unreadable", path=path, error=e)) from e

    def append(self, project: str, run_id: str, data: bytes) -> int:
        _check_writable(project, run_id)
        from .store_sql import RunLogTooLargeError

        sql = self._sql()
        # Seed only when the run has no database log yet: an existing database log is authoritative,
        # so the file is not even read (and a racing append re-checks under the head lock below).
        seed = self._legacy_bytes(project, run_id) if not sql.runlog_exists(None, run_id) else None
        # The cap and the chunk coalescing happen inside the append transaction, under the head lock
        # (ADR 0083): a separate size read here would race concurrent appends past the cap.
        try:
            if seed:
                # Commit the (capped) seed on its own: an over-cap append must not roll it back.
                sql.runlog_append(project, run_id, b"", chunk_bytes=CHUNK_BYTES, max_bytes=MAX_BYTES, seed=seed)
            return sql.runlog_append(project, run_id, data, chunk_bytes=CHUNK_BYTES, max_bytes=MAX_BYTES)
        except RunLogTooLargeError as e:
            raise RunLogTooLarge(t("runlog.too_large", run_id=run_id, size=e.size, limit=e.limit)) from e

    def read_from(self, project: str | None, run_id: str, offset: int = 0, *, limit: int | None = None) -> bytes:
        if not _valid(project, run_id):
            return b""
        sql = self._sql()
        if sql.runlog_exists(None, run_id):
            return sql.runlog_read(project, run_id, offset, limit)
        return self._legacy.read_from(project, run_id, offset, limit=limit)

    def exists(self, project: str | None, run_id: str) -> bool:
        if not _valid(project, run_id):
            return False
        sql = self._sql()
        if sql.runlog_exists(None, run_id):
            return sql.runlog_exists(project, run_id)
        return self._legacy.exists(project, run_id)


def _file_store_from_env(env: Mapping[str, str] | None = None) -> FileRunLogStore:
    """The ``file`` store root from ``FABRIKANT_RUN_LOG_DIR`` (or the runs directory by default)."""
    env = os.environ if env is None else env
    directory = env.get(DIR_ENV, "").strip()
    return FileRunLogStore(Path(directory) if directory else None)


def configured_store_name(env: Mapping[str, str] | None = None) -> StoreName:
    """The installation's log store (:data:`STORE_ENV`); unset: ``database`` on Kubernetes, else ``file``.

    Raises :class:`RunLogError` for an unknown value."""
    env = os.environ if env is None else env
    value = env.get(STORE_ENV, "").strip().lower()
    if not value:
        return StoreName.DATABASE if on_kubernetes(env) else StoreName.FILE
    try:
        return StoreName(value)
    except ValueError:
        raise RunLogError(t("runlog.unknown_store", var=STORE_ENV, value=value, known=", ".join(StoreName))) from None


def store_for(name: str, env: Mapping[str, str] | None = None) -> RunLogStore:
    """The adapter named ``name``."""
    env = os.environ if env is None else env
    try:
        store = StoreName(name)
    except ValueError:
        raise RunLogError(t("runlog.unknown_store", var=STORE_ENV, value=name, known=", ".join(StoreName))) from None
    if store is StoreName.DATABASE:
        return DatabaseRunLogStore(env=env)
    return _file_store_from_env(env)


def configured_store(env: Mapping[str, str] | None = None) -> RunLogStore:
    """The adapter of the installation's log store (:func:`configured_store_name`). Resolved per call,
    so an operator setting (or a test's env) takes effect without a restart of the code path."""
    return store_for(configured_store_name(env), env)
