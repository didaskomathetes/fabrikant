"""Retry domain (ADR 0036, ADR 0037).

This package is the public surface for the retry policy. The implementation is split into
focused modules: :mod:`fabrikant.retry.policy` (policy parsing/formatting), :mod:`fabrikant.retry.chain_store`
(chain persistence), :mod:`fabrikant.retry.triggers` (canonical trigger keys/cron validation),
:mod:`fabrikant.retry.attempts` (attempt execution) and :mod:`fabrikant.retry.chains` (chain facade).
"""

from __future__ import annotations

from .policy import (
    DEFAULT_BACKOFF,
    DEFAULT_MAX,
    DEFAULT_MAX_WAIT,
    RETRYABLE_KINDS,
    RetryPolicy,
    format_duration,
    parse_duration,
)

__all__ = [
    "DEFAULT_BACKOFF",
    "DEFAULT_MAX",
    "DEFAULT_MAX_WAIT",
    "RETRYABLE_KINDS",
    "RetryPolicy",
    "format_duration",
    "parse_duration",
]
