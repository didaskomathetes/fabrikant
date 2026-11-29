"""Sandboxed commands of a remote run, executed by the server in a separate pod (ADR 0072).

The run pod has no Kubernetes credentials, so it cannot create pods. Instead of ``docker run``, the
sandbox starts the small client :mod:`fabrikant.remote.relay_client`, which behaves like the
container's process (stdin, stdout, stderr, exit code, result bundle). Its request waits in the
exchange directory until the server, which polls the run pod, picks it up.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import tarfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .paths import IoPaths

CLIENT_PATH = Path(__file__).with_name("relay_client.py")
# Where fabrikant's helper files end up in the sandbox pod (its root filesystem is read-only).
HELPERS_DIR = "/work/.fabrikant-helpers"
_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,63}$")

# Files of a request directory.
REQUEST_NAME = "request.json"
BUNDLE_NAME = "base.bundle"
HELPERS_NAME = "helpers.tar.gz"
STDIN_NAME = "stdin"
READY_NAME = "ready"  # written by the client once stdin is complete
CANCEL_NAME = "cancel"  # written by stop(): the server deletes the pod
RESPONSE_DIR = "response"


@dataclass(frozen=True)
class SandboxRequest:
    """One sandboxed command: ``command`` runs under the sandbox entrypoint with base ref ``ref``."""

    session: str
    ref: str
    command: tuple[str, ...]
    env: Mapping[str, str] = field(default_factory=dict)
    has_helpers: bool = False

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, text: str) -> SandboxRequest:
        raw = json.loads(text)
        return cls(**{**raw, "command": tuple(raw["command"])})


@dataclass(frozen=True)
class PendingSandbox:
    """State of a request as the server sees it."""

    session: str
    ready: bool
    cancelled: bool

    def to_wire(self) -> dict:
        return asdict(self)


def request_dir(paths: IoPaths, session: str) -> Path:
    """Directory of a session; ``ValueError`` for names that are not safe file names."""
    if not _SESSION_RE.match(session):
        raise ValueError(f"invalid sandbox session: {session!r}")
    return paths.sandbox / session


def pending_requests(paths: IoPaths) -> list[PendingSandbox]:
    """Requests the server still has to look at (finished ones are marked ``cancelled``)."""
    if not paths.sandbox.is_dir():
        return []
    return [
        PendingSandbox(d.name, (d / READY_NAME).is_file(), (d / CANCEL_NAME).is_file())
        for d in sorted(paths.sandbox.iterdir())
        if d.is_dir() and _SESSION_RE.match(d.name)
    ]


def _relocate_helpers(command: list[str], helpers: tuple[str, ...], archive: Path) -> tuple[list[str], bool]:
    """Pack the host paths in ``helpers`` that the command uses and point the command at their new place."""
    used = [Path(p) for p in helpers if any(p in arg for arg in command) and Path(p).exists()]
    if not used:
        return command, False
    with tarfile.open(archive, "w:gz") as tar:
        for index, source in enumerate(used):
            tar.add(source, arcname=f"{index}/{source.name}", filter=_skip_caches)
            target = f"{HELPERS_DIR}/{index}/{source.name}"
            command = [arg.replace(str(source), target) for arg in command]
    return command, True


def _skip_caches(info):
    return None if "__pycache__" in info.name else info


def render_relay_cmd(
    session: str,
    command: list[str],
    ref: str,
    in_bundle: Path,
    out_dir: Path,
    env: Mapping[str, str],
    helpers: tuple[str, ...] = (),
    paths: IoPaths | None = None,
) -> list[str]:
    """Write the request and return the argv of the local client that stands in for the container.

    ``env`` is the complete container environment (it contains the credentials the command is meant
    to have; it stays on the pods' memory-backed volumes and the exec channel)."""
    paths = paths or IoPaths.from_env()
    directory = request_dir(paths, session)
    directory.mkdir(parents=True)
    shutil.copyfile(in_bundle, directory / BUNDLE_NAME)
    command, has_helpers = _relocate_helpers(list(command), helpers, directory / HELPERS_NAME)
    request = SandboxRequest(session, ref, tuple(command), dict(env), has_helpers)
    (directory / REQUEST_NAME).write_text(request.to_json(), encoding="utf-8")
    return [sys.executable, "-I", str(CLIENT_PATH), str(directory), str(out_dir)]


def stop_relay(session: str, paths: IoPaths | None = None) -> None:
    """Tell the server that the session is over: it deletes the pod. Idempotent."""
    directory = request_dir(paths or IoPaths.from_env(), session)
    if directory.is_dir():
        (directory / CANCEL_NAME).touch()
