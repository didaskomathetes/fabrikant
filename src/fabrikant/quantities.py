"""Memory and CPU quantities as Docker and Kubernetes write them.

One parser for validation, the Docker command and the pod manifest, so a value that passes the spec check
means the same everywhere."""

from __future__ import annotations

import re
from decimal import Decimal

_NUMBER = r"(?P<value>[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
_MEMORY_RE = re.compile(
    _NUMBER + r"(?:(?P<exp>[eE][0-9]{1,2})| ?(?:(?P<unit>[kKmMgGtTpPeE])(?P<binary>[iI])?(?P<byte>[bB])?|[bB]))?",
    re.ASCII,
)
_CPU_RE = re.compile(_NUMBER + r"(?P<milli>m)?", re.ASCII)


def memory_bytes(size: str) -> Decimal | None:
    """A memory quantity in bytes; None: another format.

    Binary forms are 1024-based: ``*i`` suffixes (``4Gi``), byte suffixes (``2GB``) and Docker-style lowercase
    bare suffixes (``4g``). A bare uppercase suffix (``500M``, ``2G``) is Kubernetes decimal SI, 1000-based — the
    two must not be conflated, or a decimal request would be compared as if it were larger than it is."""
    m = _MEMORY_RE.fullmatch(size.strip())
    if not m:
        return None
    value, unit = Decimal(m["value"] + (m["exp"] or "")), m["unit"]
    if unit is None:
        return value
    base = 1000 if unit.isupper() and not m["binary"] and not m["byte"] else 1024
    return value * base ** " kmgtpe".index(unit.lower())


def kubernetes_memory(size: str) -> str:
    """A memory quantity in Kubernetes notation, with the meaning of :func:`memory_bytes`; another format unchanged.

    ``4g``, ``2GB`` and ``1 GiB`` become binary (``4Gi``, ``2Gi``, ``1Gi``); decimal SI (``500M``) stays, except
    a bare ``K``, which Kubernetes only knows as ``k``."""
    m = _MEMORY_RE.fullmatch(size.strip())
    if not m:
        return size.strip()
    number, unit = m["value"] + (m["exp"] or ""), m["unit"]
    if unit is None:
        return number
    if unit.isupper() and not m["binary"] and not m["byte"]:
        return f"{number}{'k' if unit == 'K' else unit}"
    return f"{number}{unit.upper()}i"


def cpu_cores(cpus: str) -> Decimal | None:
    """A CPU quantity (``2``, ``.5``, ``500m``) in cores; None: another format."""
    m = _CPU_RE.fullmatch(cpus.strip())
    return Decimal(m["value"]) / (1000 if m["milli"] else 1) if m else None
