"""Who runs an ``external`` effect: the process recorded with ``effect_started_at`` (ADR proposal 0078).

An approval marks the effect started together with its owner (``host:pid:boot``). Startup reconciliation
(:func:`fabrikant.decisions.service.recover`) leaves a request alone while its effect may still be running in
another process — a CLI approval during server start — and takes it over only once the owner is provably gone or
the lease (:data:`EFFECT_LEASE_S`) has run out. ``boot`` tells this process from an earlier one with the same PID
(a container's PID 1 after a restart).
"""

from __future__ import annotations

import os
import socket
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ..gitops import _pid_alive

#: How long an effect counts as running in its owner after it started, unless the owner is provably gone.
EFFECT_LEASE_S = 600.0
#: Identity of this process run (unique per start, also when the PID repeats).
BOOT_ID = uuid.uuid4().hex[:16]
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"  # decisions.store.utc_now


@dataclass(frozen=True)
class EffectOwner:
    """The process that runs an effect."""

    host: str
    pid: int
    boot: str

    @classmethod
    def current(cls) -> EffectOwner:
        return cls(socket.gethostname(), os.getpid(), BOOT_ID)

    @classmethod
    def parse(cls, raw: str | None) -> EffectOwner | None:
        """The owner stored as ``host:pid:boot``; ``None`` for none or a malformed value."""
        host, _, rest = (raw or "").rpartition(":")
        host, _, pid = host.rpartition(":")
        if not host or not rest or not pid.isdigit():
            return None
        return cls(host, int(pid), rest)

    def __str__(self) -> str:
        return f"{self.host}:{self.pid}:{self.boot}"

    def gone(self) -> bool:
        """Whether the owner provably no longer runs: on this host, its PID is dead or is this process after a
        restart (same PID, other boot). Another host cannot be asked: only the lease ends its claim."""
        if self.host != socket.gethostname():
            return False
        if self.pid == os.getpid():
            return self.boot != BOOT_ID
        return not _pid_alive(self.pid)


def parse_time(stamp: str) -> datetime:
    """A store timestamp (:func:`fabrikant.decisions.store.utc_now`) as an aware UTC datetime."""
    return datetime.strptime(stamp, _TIME_FORMAT).replace(tzinfo=UTC)


def lease_end(started_at: str) -> datetime:
    """When the lease of an effect that started at ``started_at`` runs out."""
    return parse_time(started_at) + timedelta(seconds=EFFECT_LEASE_S)


def effect_live(started_at: str | None, owner: str | None, now: datetime) -> bool:
    """Whether an effect that started at ``started_at`` in ``owner`` may still be running at ``now``."""
    if not started_at:
        return False
    parsed = EffectOwner.parse(owner)
    if parsed is not None and parsed.gone():
        return False
    return now < lease_end(started_at)
