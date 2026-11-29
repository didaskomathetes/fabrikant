"""Result delivery port: how a remote run's results reach the server (ADR 0072).

A run publishes numbered, immutable parts and, last, a completion marker. The server fetches the
parts after the last number it has seen. Fetching the same part twice is harmless, because every
part says where its content belongs (see :mod:`fabrikant.remote.importer`).

:class:`DirectoryDelivery` stores the parts as files. It is the adapter for tests, and the layout
of the outbox inside a run pod, which the Kubernetes adapter reads through ``agentctl``. Adapters
for object storage (S3, GCS) implement the same two protocols.
"""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

# Upper bound of one part. Log, session entries and files are split into much smaller ones by the
# publisher; a record snapshot is one part.
MAX_PART_BYTES = 16 * 1024 * 1024
# Upper bound of one fetch response (more parts follow in the next fetch).
MAX_FETCH_BYTES = 4 * 1024 * 1024
COMPLETE_NAME = "COMPLETE"
_PART_RE = re.compile(r"^(\d{8})\.([a-z]+)$")


class DeliveryError(RuntimeError):
    """A part or marker is invalid, or the delivery cannot be read."""


class PartKind(StrEnum):
    """What a part carries."""

    RECORD = "record"  # JSON run record; the latest one wins
    LOG = "log"  # JSON {"offset": n, "text": ...} of the run log
    SESSION = "session"  # JSON {"events": [...], "checkpoints": [...]}
    FILE = "file"  # chunk of a run file, see :class:`FileChunk`


@dataclass(frozen=True)
class Part:
    """One published piece of a run's results."""

    seq: int
    kind: PartKind
    data: bytes

    def to_wire(self) -> dict[str, Any]:
        """JSON form (data in base64)."""
        return {"seq": self.seq, "kind": self.kind.value, "data": base64.b64encode(self.data).decode()}

    @classmethod
    def from_wire(cls, raw: Mapping[str, Any]) -> Part:
        """Parse the JSON form; :class:`DeliveryError` if malformed."""
        try:
            return cls(int(raw["seq"]), PartKind(raw["kind"]), base64.b64decode(raw["data"], validate=True))
        except (KeyError, TypeError, ValueError) as e:
            raise DeliveryError(f"invalid result part: {e}") from e


@dataclass(frozen=True)
class FileChunk:
    """Content of a ``FILE`` part: ``data`` belongs at ``offset`` of the run file ``name``."""

    name: str
    offset: int
    data: bytes

    def encode(self) -> bytes:
        """One JSON header line followed by the raw bytes."""
        return json.dumps({"name": self.name, "offset": self.offset}).encode() + b"\n" + self.data

    @classmethod
    def decode(cls, raw: bytes) -> FileChunk:
        """Inverse of :meth:`encode`."""
        head, sep, data = raw.partition(b"\n")
        try:
            meta = json.loads(head)
            chunk = cls(str(meta["name"]), int(meta["offset"]), data)
        except (KeyError, TypeError, ValueError) as e:
            raise DeliveryError(f"invalid file chunk: {e}") from e
        if not sep or chunk.offset < 0:
            raise DeliveryError("invalid file chunk")
        return chunk


@dataclass(frozen=True)
class Completion:
    """The completion marker: ``parts`` is the number of the last part."""

    parts: int
    error: str = ""  # set if the run could not be executed at all


@dataclass(frozen=True)
class Delivery:
    """Answer to one fetch. ``completion`` is only set once all parts up to it are included or seen."""

    parts: tuple[Part, ...] = ()
    completion: Completion | None = None
    more: bool = False


class ResultSink(Protocol):
    """Producer side (inside the run)."""

    def publish(self, kind: PartKind, data: bytes) -> None:
        """Append one part."""
        ...

    def complete(self, error: str = "") -> None:
        """Write the completion marker. No part may follow."""
        ...


class ResultSource(Protocol):
    """Consumer side (the server)."""

    def fetch(self, after: int) -> Delivery:
        """Parts numbered above ``after``, in order, and the completion marker if reached."""
        ...


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


class DirectoryDelivery:
    """Parts as files ``<seq>.<kind>`` in one directory per run (:class:`ResultSink` and :class:`ResultSource`)."""

    def __init__(self, root: Path):
        self.root = root

    def _parts(self) -> list[tuple[int, str, Path]]:
        if not self.root.is_dir():
            return []
        found = ((_PART_RE.match(p.name), p) for p in self.root.iterdir())
        return sorted((int(m.group(1)), m.group(2), p) for m, p in found if m)

    def publish(self, kind: PartKind, data: bytes) -> None:
        if len(data) > MAX_PART_BYTES:
            raise DeliveryError(f"result part too large: {len(data)} bytes")
        if (self.root / COMPLETE_NAME).exists():
            raise DeliveryError("the delivery is already complete")
        self.root.mkdir(parents=True, exist_ok=True)
        parts = self._parts()
        seq = parts[-1][0] + 1 if parts else 1
        _write_atomic(self.root / f"{seq:08d}.{kind.value}", data)

    def complete(self, error: str = "") -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        parts = self._parts()
        marker = {"parts": parts[-1][0] if parts else 0, "error": error}
        _write_atomic(self.root / COMPLETE_NAME, json.dumps(marker).encode())

    def completion(self) -> Completion | None:
        """The completion marker, or None while the run is still publishing."""
        try:
            raw = json.loads((self.root / COMPLETE_NAME).read_bytes())
            return Completion(int(raw["parts"]), str(raw.get("error") or ""))
        except FileNotFoundError:
            return None
        except (KeyError, TypeError, ValueError) as e:
            raise DeliveryError(f"invalid completion marker: {e}") from e

    def fetch(self, after: int) -> Delivery:
        # The marker first: parts published before it are then guaranteed to be listed.
        completion = self.completion()
        out: list[Part] = []
        size = 0
        pending = [p for p in self._parts() if p[0] > after]
        for seq, kind, path in pending:
            data = path.read_bytes()
            if out and size + len(data) > MAX_FETCH_BYTES:
                return Delivery(tuple(out), None, more=True)
            size += len(data)
            out.append(Part.from_wire({"seq": seq, "kind": kind, "data": base64.b64encode(data).decode()}))
        return Delivery(tuple(out), completion)
