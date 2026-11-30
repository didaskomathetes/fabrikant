"""Commands the server runs inside the run pod (:data:`COMMAND` followed by the arguments).

The server initiates every transfer, so it also works behind NAT and the pod needs neither
credentials nor a route to the server. All binary content travels as base64 text.

- ``put PATH LENGTH``  append LENGTH base64 characters from stdin to PATH (below the exchange dir)
- ``write PATH OFFSET LENGTH``  the same, but at byte OFFSET of PATH: repeating it changes nothing
- ``touch PATH``       create a marker
- ``remove PATH``      delete a file (before it is written again)
- ``poll AFTER``       JSON: result parts above AFTER, completion marker, pending sandbox commands
- ``get PATH OFFSET LENGTH``  base64 of up to LENGTH bytes of a file from OFFSET
- ``has PATH``         exit 0 if PATH exists, else 1

The server polls through these commands, so they must start quickly: :data:`COMMAND` imports this
package as the top-level package ``remote``, without ``fabrikant/__init__.py`` and everything it
loads. This module and the ones it imports therefore use the standard library only.
"""

from __future__ import annotations

import base64
import json
import sys
from typing import BinaryIO, TextIO

from .delivery import DirectoryDelivery
from .paths import IoPaths
from .relay import pending_requests

_BOOTSTRAP = (
    "import importlib.util,sys;"
    "sys.path.append(importlib.util.find_spec('fabrikant').submodule_search_locations[0]);"
    "from remote.agentctl import main;"
    "sys.exit(main())"
)
COMMAND = ("python", "-I", "-c", _BOOTSTRAP)


def _put(paths: IoPaths, relpath: str, length: int, stdin: BinaryIO, offset: int | None = None) -> None:
    encoded = b""
    while len(encoded) < length:  # the exec channel cannot signal end of input: read exactly `length`
        chunk = stdin.read(length - len(encoded))
        if not chunk:
            raise ValueError(f"input ended after {len(encoded)} of {length} bytes")
        encoded += chunk
    target = paths.resolve(relpath)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = base64.b64decode(encoded, validate=True)
    if offset is None:
        with target.open("ab") as f:
            f.write(data)
        return
    size = target.stat().st_size if target.is_file() else 0
    if not 0 <= offset <= size:
        raise ValueError(f"gap in {relpath}: offset {offset}, size {size}")
    with target.open("r+b" if target.is_file() else "wb") as f:
        f.seek(offset)  # no truncation: a reader may be past this point
        f.write(data)


def _poll(paths: IoPaths, after: int) -> str:
    delivery = DirectoryDelivery(paths.outbox).fetch(after)
    completion = delivery.completion
    return json.dumps(
        {
            "parts": [p.to_wire() for p in delivery.parts],
            "complete": None if completion is None else {"parts": completion.parts, "error": completion.error},
            "more": delivery.more,
            "sandboxes": [r.to_wire() for r in pending_requests(paths)],
        }
    )


def run(argv: list[str], paths: IoPaths, stdin: BinaryIO, stdout: TextIO) -> int:
    """Execute one command; 2 for unknown commands or invalid arguments."""
    try:
        match argv:
            case ["put", relpath, length]:
                _put(paths, relpath, int(length), stdin)
            case ["write", relpath, offset, length]:
                _put(paths, relpath, int(length), stdin, int(offset))
            case ["touch", relpath]:
                target = paths.resolve(relpath)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
            case ["remove", relpath]:
                paths.resolve(relpath).unlink(missing_ok=True)
            case ["poll", after]:
                stdout.write(_poll(paths, int(after)))
            case ["get", relpath, offset, length]:
                with paths.resolve(relpath).open("rb") as f:
                    f.seek(int(offset))
                    stdout.write(base64.b64encode(f.read(int(length))).decode())
            case ["has", relpath]:
                return 0 if paths.resolve(relpath).exists() else 1
            case _:
                print(f"unknown command: {argv[:1]}", file=sys.stderr)
                return 2
    except (OSError, ValueError, RuntimeError) as e:
        print(f"agentctl: {e}", file=sys.stderr)
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    return run(sys.argv[1:] if argv is None else argv, IoPaths.from_env(), sys.stdin.buffer, sys.stdout)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
