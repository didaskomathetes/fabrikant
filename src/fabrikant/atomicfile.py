"""Atomic replacement of a file with text or bytes content.

Every writer creates a uniquely named temporary file in the target's folder,
sets its mode before writing, writes the content, and replaces the target in
one rename. On any error the temporary file is removed and the old target
stays untouched.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from pathlib import Path

_TEMP_MODE = 0o666  # masked by the process umask for the default mode
_MAX_TEMP_ATTEMPTS = 100


def _create_temp(path: Path, mode: int | None) -> tuple[int, str]:
    """Create a unique temporary file next to `path`; return its descriptor and name."""
    parent = str(path.parent)
    attempt_mode = _TEMP_MODE if mode is None else mode
    for _ in range(_MAX_TEMP_ATTEMPTS):
        tmp = os.path.join(parent, f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, attempt_mode)
        except FileExistsError:
            continue
        if mode is not None:
            try:
                os.fchmod(fd, mode)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(fd)
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
        return fd, tmp
    raise FileExistsError(f"could not create a unique temporary file for {path}")


def write_atomic(path: Path, content: str | bytes, *, mode: int | None = None, fsync: bool = False) -> None:
    """Atomically replace `path` with `content` (text is written as UTF-8).

    The temporary file lives in `path`'s folder and gets a unique name. Its mode is set
    before the content is written: `mode` when given, otherwise the default a new file
    gets under the process umask. With `fsync=True` the data is flushed to disk before
    the rename. Any error removes the temporary file and leaves `path` unchanged.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8") if isinstance(content, str) else content
    fd, tmp = _create_temp(path, mode)
    try:
        try:
            with os.fdopen(fd, "wb") as f:
                fd = -1
                f.write(data)
                if fsync:
                    f.flush()
                    os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    finally:
        if fd != -1:
            with contextlib.suppress(OSError):
                os.close(fd)
