"""Directory layout of the exchange volume inside a run pod (``FABRIKANT_IO_DIR``)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

IO_DIR_ENV = "FABRIKANT_IO_DIR"
DEFAULT_IO_DIR = "/io"


@dataclass(frozen=True)
class IoPaths:
    """Paths below the exchange directory."""

    root: Path

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> IoPaths:
        """Layout of ``FABRIKANT_IO_DIR`` (default ``/io``)."""
        env = os.environ if env is None else env
        return cls(Path(env.get(IO_DIR_ENV) or DEFAULT_IO_DIR))

    @property
    def input_archive(self) -> Path:
        return self.root / "inbox" / "input.tar.gz"

    @property
    def start_marker(self) -> Path:
        """Written by the server once the input is complete."""
        return self.root / "inbox" / "start"

    @property
    def outbox(self) -> Path:
        return self.root / "outbox"

    @property
    def sandbox(self) -> Path:
        """One directory per sandboxed command (:mod:`fabrikant.remote.relay`)."""
        return self.root / "sandbox"

    @property
    def ack_marker(self) -> Path:
        """Written by the server once it has imported the results: the pod may exit."""
        return self.root / "ack"

    def resolve(self, relpath: str) -> Path:
        """``relpath`` below the exchange directory; ``ValueError`` if it would leave it."""
        path = Path(relpath)
        if not relpath or path.is_absolute() or ".." in path.parts:
            raise ValueError(f"invalid exchange path: {relpath!r}")
        return self.root / path
