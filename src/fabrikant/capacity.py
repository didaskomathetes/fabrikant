"""Machine-size helpers for validating per-project sandbox resource overrides (#414).

Kept independent of the runtime adapters so spec validation can compare overrides with the
Docker host totals or the Kubernetes nodes' allocatable capacity without importing an adapter.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

_MEMORY_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)(?:([kmgt])([ib])?)?", re.IGNORECASE)
_CPU_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)(n|u|m)?")
_CPU_UNITS = {"": Decimal(1), "m": Decimal("0.001"), "u": Decimal("0.000001"), "n": Decimal("0.000000001")}


def memory_bytes(value: object) -> Decimal | None:
    """A memory quantity in bytes; None when malformed.

    Binary forms are 1024-based: ``*i`` suffixes (``4Gi``) and Docker-style lowercase bare suffixes
    (``4g``). A bare uppercase suffix (``500M``) is Kubernetes decimal SI, 1000-based."""
    m = _MEMORY_RE.fullmatch(str(value or "").strip())
    if not m:
        return None
    number, suffix, marker = Decimal(m[1]), m[2], m[3]
    if suffix is None:
        return number
    power = " kmgt".index(suffix.lower())
    base = 1000 if marker is None and suffix.isupper() else 1024
    return number * base**power


def cpu_cores(value: object) -> Decimal | None:
    """A CPU quantity (``2``, ``0.5``, ``500m``, ``250000000n``) in cores; None when malformed."""
    m = _CPU_RE.fullmatch(str(value or "").strip())
    return Decimal(m[1]) * _CPU_UNITS[m[2] or ""] if m else None


@dataclass(frozen=True, slots=True)
class MachineCapacity:
    """The largest single execution a machine/node can accommodate (unknown dimensions are ``None``)."""

    memory_bytes: Decimal | None = None
    cpus: Decimal | None = None


def _proc_meminfo_bytes() -> Decimal | None:
    """Total host memory from ``/proc/meminfo`` (Linux); None when unavailable."""
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii", errors="replace").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2:
                    return Decimal(parts[1]) * 1024  # kB
    except OSError:
        pass
    return None


def host_capacity() -> MachineCapacity:
    """Total memory and usable CPUs of the host running the Docker runtime."""
    memory = _proc_meminfo_bytes()
    if memory is None:
        try:
            memory = Decimal(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
        except (AttributeError, OSError, ValueError):
            memory = None
    try:
        affinity = os.sched_getaffinity(0)
        cpus = Decimal(len(affinity)) if affinity else None
    except (AttributeError, OSError):
        count = os.cpu_count()
        cpus = Decimal(count) if count else None
    return MachineCapacity(memory_bytes=memory, cpus=cpus)


def format_memory(value: Decimal) -> str:
    """A byte count in a compact binary unit for error messages."""
    for suffix, factor in (("Ti", 1024**4), ("Gi", 1024**3), ("Mi", 1024**2), ("Ki", 1024)):
        if value >= factor:
            amount = (value / factor).quantize(Decimal("0.01")) if value % factor else value / factor
            return f"{amount.normalize():f}{suffix}"
    return f"{value.normalize():f}B"


def format_cpus(value: Decimal) -> str:
    """A CPU count compactly (``4``, ``0.5``)."""
    return f"{value.normalize():f}"
