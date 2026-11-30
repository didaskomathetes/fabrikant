"""Transfers over the Kubernetes exec channel: the server's side of ``agentctl`` and of sandbox pods."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from dataclasses import dataclass

from ..remote import agentctl
from ..remote.delivery import Completion, Delivery, DeliveryError, Part
from ..remote.relay import PendingSandbox
from .cluster import Cluster, ClusterError, ExecResult

# Raw bytes written per exec call; every chunk is encoded on its own, so each is valid base64.
CHUNK_BYTES = 4 * 1024 * 1024


def encoded_chunks(data: bytes) -> Iterator[bytes]:
    """``data`` as independently decodable base64 chunks (none for empty input)."""
    for start in range(0, len(data), CHUNK_BYTES):
        yield base64.b64encode(data[start : start + CHUNK_BYTES])


@dataclass(frozen=True)
class Poll:
    """Answer of the run pod to one poll."""

    delivery: Delivery
    sandboxes: tuple[PendingSandbox, ...]


class PodChannel:
    """Exec access to one container."""

    def __init__(self, cluster: Cluster, pod: str, container: str):
        self.cluster = cluster
        self.pod = pod
        self.container = container

    def run(self, argv: list[str], stdin: bytes = b"") -> ExecResult:
        return self.cluster.exec(self.pod, self.container, argv, stdin)

    def check(self, argv: list[str], stdin: bytes = b"") -> bytes:
        """Standard output of a command that must succeed."""
        result = self.run(argv, stdin)
        if result.code != 0:
            raise ClusterError(f"command in {self.pod} failed (exit {result.code}): {result.stderr.strip()[-500:]}")
        return result.stdout


class AgentChannel(PodChannel):
    """The run pod, through :mod:`fabrikant.remote.agentctl`. Also the :class:`ResultSource` of the run."""

    def _agentctl(self, *args: str, stdin: bytes = b"") -> bytes:
        return self.check([*agentctl.COMMAND, *args], stdin)

    def put(self, relpath: str, data: bytes) -> None:
        """Append ``data`` to a file below the exchange directory (creates it, also for empty data)."""
        if not data:
            self.touch(relpath)
        for chunk in encoded_chunks(data):
            self._agentctl("put", relpath, str(len(chunk)), stdin=chunk)

    def write(self, relpath: str, offset: int, data: bytes) -> None:
        """Write ``data`` at ``offset``; safe to repeat when a reply was lost or after a server restart."""
        if not data:
            self.touch(relpath)
        for index, chunk in enumerate(encoded_chunks(data)):
            self._agentctl("write", relpath, str(offset + index * CHUNK_BYTES), str(len(chunk)), stdin=chunk)

    def remove(self, relpath: str) -> None:
        """Delete a file (``put`` appends: remove before writing a file again)."""
        self._agentctl("remove", relpath)

    def touch(self, relpath: str) -> None:
        self._agentctl("touch", relpath)

    def has(self, relpath: str) -> bool:
        return self.run([*agentctl.COMMAND, "has", relpath]).code == 0

    def get(self, relpath: str) -> bytes:
        """A whole file, fetched in chunks: the client's time for one exec grows quadratically with its size."""
        data = bytearray()
        while True:
            chunk = base64.b64decode(self._agentctl("get", relpath, str(len(data)), str(CHUNK_BYTES)))
            data += chunk
            if len(chunk) < CHUNK_BYTES:
                return bytes(data)

    def poll(self, after: int) -> Poll:
        raw = self._agentctl("poll", str(after))
        try:
            data = json.loads(raw)
            complete = data["complete"]
            delivery = Delivery(
                tuple(Part.from_wire(p) for p in data["parts"]),
                None if complete is None else Completion(int(complete["parts"]), str(complete["error"])),
                bool(data["more"]),
            )
            return Poll(delivery, tuple(PendingSandbox(**s) for s in data["sandboxes"]))
        except (KeyError, TypeError, ValueError) as e:
            raise DeliveryError(f"invalid answer from the run pod: {e}") from e

    def fetch(self, after: int) -> Delivery:
        return self.poll(after).delivery


class SandboxChannel(PodChannel):
    """A sandbox pod: its image only needs ``sh``, coreutils, ``git`` and ``tar``."""

    def put(self, path: str, data: bytes) -> None:
        self.check(["sh", "-c", ': >"$1"', "put", path])
        for chunk in encoded_chunks(data):
            script = 'head -c "$2" | base64 -d >>"$1"'
            self.check(["sh", "-c", script, "put", path, str(len(chunk))], stdin=chunk)

    def read_from(self, path: str, offset: int, limit: int) -> bytes:
        """Up to ``limit`` bytes of ``path`` from ``offset``; empty if the file does not exist yet."""
        script = '[ -f "$1" ] || exit 0; tail -c +"$2" "$1" | head -c "$3" | base64'
        return base64.b64decode(self.check(["sh", "-c", script, "read", path, str(offset + 1), str(limit)]))

    def size(self, path: str) -> int:
        """Size of a regular file (not a symlink); -1 if there is none."""
        script = '{ [ -f "$1" ] && [ ! -L "$1" ]; } || { echo -1; exit 0; }; wc -c <"$1"'
        return int(self.check(["sh", "-c", script, "size", path]).strip() or -1)
