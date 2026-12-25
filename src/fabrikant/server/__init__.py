"""HTTP API and web UI: the handler, its endpoint mixins, payload shaping and streaming.

The public entry points (``FabrikantHandler``, ``ROUTES``, ``INTAKE_PATH_PREFIXES``,
``serve``) stay importable from :mod:`fabrikant.server`; the former flat
``fabrikant.server_*`` module paths remain available as compatibility aliases.
"""

from __future__ import annotations

from .handler import (
    APPROVALS_PATH,
    DECISIONS_PATH,
    EXIT_SIGNALS,
    INTAKE_PATH_PREFIXES,
    MEMORIES_PATH,
    ROUTES,
    TOKENS_PATH,
    FabrikantHandler,
    serve,
)

__all__ = [
    "APPROVALS_PATH",
    "DECISIONS_PATH",
    "EXIT_SIGNALS",
    "INTAKE_PATH_PREFIXES",
    "MEMORIES_PATH",
    "ROUTES",
    "TOKENS_PATH",
    "FabrikantHandler",
    "serve",
]
