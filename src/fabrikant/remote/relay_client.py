"""Stand-in for a sandbox container's process, run as a script with the standard library only.

``relay_client.py REQUEST_DIR OUT_DIR [RELOCATIONS]``: captures stdin (replacing the paths named in
the JSON object RELOCATIONS), then mirrors what the server writes to
``REQUEST_DIR/response`` (stdout, stderr), copies the result bundle to OUT_DIR and exits with the
command's exit code. It deliberately imports nothing from fabrikant: its environment is the
scrubbed environment of the sandboxed command (ADR 0050).
"""

from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path
from typing import BinaryIO

POLL_S = 0.2
EXIT_CANCELLED = 137  # like a killed container
RESULT_NAME = "result.bundle"


def _copy_new(source: Path, offset: int, target: BinaryIO) -> int:
    if not source.is_file():
        return offset
    with source.open("rb") as f:
        f.seek(offset)
        data = f.read()
    if data:
        target.write(data)
        target.flush()
    return offset + len(data)


def _finished(marker: Path) -> bool:
    """The exit code file is complete once it ends with a newline."""
    return marker.is_file() and marker.read_bytes().endswith(b"\n")


def relay(
    directory: Path,
    out_dir: Path,
    stdin: BinaryIO,
    stdout: BinaryIO,
    stderr: BinaryIO,
    relocations: dict[str, str] | None = None,
) -> int:
    """Run one session to its end; returns the exit code."""
    data = stdin.read()
    for source, target in (relocations or {}).items():
        data = data.replace(source.encode(), target.encode())
    (directory / "stdin").write_bytes(data)
    (directory / "ready").touch()
    response = directory / "response"
    offsets = {"stdout": 0, "stderr": 0}
    streams = {"stdout": stdout, "stderr": stderr}
    while True:
        done = _finished(response / "exit")  # read before the streams: nothing is missed after it
        for name, stream in streams.items():
            offsets[name] = _copy_new(response / name, offsets[name], stream)
        if done:
            break
        if (directory / "cancel").is_file():
            return EXIT_CANCELLED
        time.sleep(POLL_S)
    if (response / RESULT_NAME).is_file():
        shutil.copyfile(response / RESULT_NAME, out_dir / RESULT_NAME)
    try:
        return int((response / "exit").read_text().strip())
    except ValueError:
        return EXIT_CANCELLED


def main() -> int:
    directory, out_dir = Path(sys.argv[1]), Path(sys.argv[2])
    relocations = json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
    return relay(directory, out_dir, sys.stdin.buffer, sys.stdout.buffer, sys.stderr.buffer, relocations)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
