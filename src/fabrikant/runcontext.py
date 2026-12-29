"""Neutral run scope context (the active run spec), shared by the engine and its consumers.

The engine binds the run spec for the whole run; specs and neutral services read it without
importing the hosting provider abstraction. Hosting re-exports these helpers for compatibility
(ADR 0062).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

# Active run spec, set by the engine for the duration of a run (like ``gitops.project_github``).
# Steps resolve the provider and spec overrides from it without the spec being threaded through every call.
# NOTE: ContextVars are per-thread. ``engine.run_loop`` binds it inside the worker thread that executes
# the run, so steps see it; any code that hands step work to *another* thread must propagate it
# (``contextvars.copy_context().run``) or pass ``spec=`` explicitly.
_spec: ContextVar[dict | None] = ContextVar("fabrikant_hosting_spec", default=None)


@contextmanager
def spec_context(spec: dict | None) -> Iterator[None]:
    """Bind the active run spec for provider selection and spec overrides (entered by the engine per run)."""
    token = _spec.set(spec)
    try:
        yield
    finally:
        _spec.reset(token)


def current_spec() -> dict:
    """The active run spec (``{}`` outside a run)."""
    return _spec.get() or {}
