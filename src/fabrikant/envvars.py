"""Shared environment variable names, kept dependency-free to avoid import cycles."""

from __future__ import annotations

#: Environment variable carrying the current run's id into steps and execution pods (ADR 0094).
RUN_ID_ENV = "FABRIKANT_RUN_ID"

#: Environment variable carrying the current step name into execution pods (issue #681).
STEP_NAME_ENV = "FABRIKANT_STEP_NAME"
