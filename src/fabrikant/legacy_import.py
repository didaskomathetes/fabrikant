"""One-off import of legacy JSON state files into the run store (pause states, branch overrides).

Shared by :mod:`fabrikant.pause` and :mod:`fabrikant.branches`: first use per process imports each
legacy file into the store, then renames it aside (``.migrated``) — no dual write.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

from .runstore import RunStoreError

#: Suffix appended to a legacy file once it is imported.
MIGRATED_SUFFIX = ".migrated"


def import_legacy_files(
    imported: set[Path], lock: threading.Lock, items: Iterable[tuple[Path, Callable[[Path], None]]]
) -> None:
    """Import each existing legacy ``path`` with its ``importer`` once per process, then rename it aside.

    The check is repeated under ``lock`` so two threads on first use cannot both import and rename
    (cross-process races stay harmless: the importers write idempotently and the rename is best-effort).
    An importer treats a broken or unreadable legacy file as empty — the pre-store behaviour — and the
    file is still renamed aside so it cannot shadow the store. A :class:`RunStoreError` (e.g. a transient
    DB failure) is different: the path is **not** recorded as imported and the file is **not** renamed,
    so the next call retries instead of silently skipping the import for the process's lifetime."""
    for path, importer in items:
        if path in imported or not path.is_file():
            continue
        with lock:
            if path in imported or not path.is_file():
                continue
            try:
                importer(path)
            except RunStoreError:
                continue
            imported.add(path)
            with contextlib.suppress(OSError):
                path.rename(path.with_suffix(path.suffix + MIGRATED_SUFFIX))
