"""Serializable run request: everything a substrate needs to execute one run (ADR 0073)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields, replace
from typing import Any

from .. import config


@dataclass(frozen=True)
class RunRequest:
    """One fully specified run, as plain data that can leave the process.

    The fields mirror the parameters of :func:`fabrikant.engine.run_loop`. ``held_scope`` is the scope of
    the claim the caller holds (server-side scheduling); it has no meaning on a remote substrate."""

    project: str
    loop: str
    trigger: str = "manual"
    note: str = ""
    run_id: str = ""
    resume_id: str | None = None
    # Substrate dispatch metadata (ADR 0073 §6): the input carries the parked run's
    # delivered worktree bundle, so the pod can resume it (set by the approve
    # dispatch; not a run_loop parameter).
    resume_bundle: bool = False
    initial_vars: dict[str, str] | None = None
    held_scope: str | None = None
    actor: str | None = None
    attempt: int = 0
    retry_of: str = ""
    chain_key: str = ""
    replay_of: str = ""

    def run_loop_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for ``run_loop`` (all fields except ``project`` and ``loop``)."""
        kwargs = asdict(self)
        del kwargs["project"], kwargs["loop"]
        # Substrate dispatch metadata only; run_loop knows no such parameter.
        del kwargs["resume_bundle"]
        kwargs["run_id"] = self.run_id or None
        return kwargs

    def with_run_id(self) -> RunRequest:
        """The request with a run id: substrates need one before the run starts."""
        if self.run_id:
            return self
        return replace(self, run_id=f"{config.now_id()}-{self.loop}")

    def dedupe_vars(self) -> dict[str, str]:
        """Only the variables that bind the run to an issue/PR (safe to publish as metadata)."""
        variables = self.initial_vars or {}
        return {k: str(variables[k]) for k in config.DEDUPE_VARS if variables.get(k) not in (None, "")}

    def to_dict(self) -> dict[str, Any]:
        """JSON form."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunRequest:
        """Parse the JSON form; unknown keys and a missing ``project``/``loop`` raise ``ValueError``."""
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"unknown run request fields: {', '.join(unknown)}")
        if not data.get("project") or not data.get("loop"):
            raise ValueError("a run request needs project and loop")
        return cls(**dict(data))
