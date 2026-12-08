"""Run liveness lease: lets a starting server tell a dead run from one another process still runs.

How it works: while a run executes, its process holds a heartbeat lease file
``<STATE_DIR>/run-leases/<project>/<run_id>.lease`` (same file format, cadence and timeout as the
worktree lease, ADR 0028). :func:`is_held_elsewhere` is true while another live process renews it.
The reaper (:func:`fabrikant.runs.reap_orphaned_runs`) skips such runs instead of ending them as
``interrupted`` — e.g. a ``fabrikant run`` started on the CLI before ``fabrikant serve``.

Host-local like the worktree lease: the owner check is a PID check on this host (multi-host: #280).
Runs started by an older version hold no lease and are reaped as before.

Used by: ``engine.run_loop`` (holds), ``runs.reap_orphaned_runs`` (checks).
Uses: ``gitops.HeartbeatLease``/``gitops.lease_held_by_other``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import config
from .gitops import HeartbeatLease, lease_held_by_other


def run_lease_anchor(project: str, run_id: str) -> Path:
    """Anchor of a run's lease; the lease file is its sibling ``<run_id>.lease``."""
    return config.STATE_DIR / config.RUN_LEASES_DIRNAME / project / run_id


@contextmanager
def held(project: str, run_id: str) -> Iterator[None]:
    """Holds the run's liveness lease (heartbeat) for the duration of the block.

    Raises :class:`~fabrikant.gitops.LeaseHeldError` if another live process already runs
    ``run_id`` (e.g. a concurrent resume of the same approved run): the duplicate start fails
    before touching the record, and the owner keeps its lease."""
    lease = HeartbeatLease(run_lease_anchor(project, run_id))
    lease.start(exclusive=True)
    try:
        yield
    finally:
        lease.release()


def is_held_elsewhere(project: str, run_id: str, now: float | None = None) -> bool:
    """True while another live process on this host renews the run's lease."""
    return lease_held_by_other(run_lease_anchor(project, run_id), now)
