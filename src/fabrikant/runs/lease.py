"""Run liveness lease: lets a starting server tell a dead run from one another process still runs.

Two leases, one heartbeat cadence and timeout (the worktree lease's, ADR 0028):

- a host-local lease file ``<STATE_DIR>/run-leases/<project>/<run_id>.lease``, and
- a heartbeat row in the shared run store (``run_leases`` table, ADR 0075 stage 2, #51).

The file lease covers processes on this host; the store lease covers processes that share
only the database (a second server or ``fabrikant mcp`` on another host/container must not
fail a live run). The reaper (:func:`fabrikant.runs.reap_orphaned_runs`) skips a run while
either lease is held by another live foreign owner.

Used by: ``engine.run_loop`` (holds both), ``runs.reap_orphaned_runs`` (checks both).
Uses: ``gitops.HeartbeatLease``/``gitops.lease_held_by_other`` for the file lease and the
run store's ``run_lease_*`` operations for the store lease. If the store lease is
unavailable, the run continues with the file lease alone (degraded, as before); the reaper
instead fails closed on a store error and skips the run.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .. import config
from ..gitops import HeartbeatLease, LeaseHeldError, lease_held_by_other, read_lease
from .store import RunStoreError

_logger = logging.getLogger(__name__)

# Opaque per-process owner token of the store lease (the PID analogue for other hosts).
_OWNER = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"

# Leases held by this process, keyed by (project, run_id). Lets a dispatcher pre-acquire the
# lease before ``queued → running`` and hand it to the engine in this process without a second
# file lease (which would overwrite the first one's token). Guarded by ``_active_guard``.
_active_leases: dict[tuple[str, str], RunLease] = {}
_active_guard = threading.Lock()


def run_lease_anchor(project: str, run_id: str) -> Path:
    """Anchor of a run's lease; the lease file is its sibling ``<run_id>.lease``."""
    return config.STATE_DIR / config.RUN_LEASES_DIRNAME / project / run_id


def _store():
    """The shared run store, resolved per call (the lazy SQL store; tests may swap it)."""
    from . import store as runstore

    return runstore.STORE


def _lease_fresh(heartbeat: float, now: float) -> bool:
    """Store heartbeat fresh: at most the lease timeout from ``now`` (symmetric, like the
    file lease — a clock slightly off on another host still counts; far future is corrupt)."""
    return math.isfinite(heartbeat) and math.isfinite(now) and abs(now - heartbeat) <= config.WORKTREE_LEASE_TIMEOUT_S


class _StoreHeartbeat:
    """Renews the store lease in the background until stopped (mirror of the file heartbeat)."""

    def __init__(self, project: str, run_id: str):
        self._project, self._run_id = project, run_id
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, daemon=True, name=f"fabrikant-run-lease-{run_id}")

    def start(self) -> None:
        """Start the renewal thread."""
        self._thread.start()

    def _beat(self) -> None:
        while not self._stop.wait(config.WORKTREE_LEASE_HEARTBEAT_S):
            try:
                renewed = _store().run_lease_renew(self._project, self._run_id, _OWNER, time.time())
            except (RunStoreError, OSError):
                continue  # store hiccup: the next tick retries, expiry after the timeout is the fallback
            if not renewed:
                _logger.warning("run lease for %s lost (store) — heartbeat stopped", self._run_id)
                return

    def stop(self) -> None:
        """Stop the renewal thread and release the store lease (best effort)."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join()
        with contextlib.suppress(RunStoreError, OSError):
            _store().run_lease_release(self._project, self._run_id, _OWNER)


class RunLease:
    """One held run-liveness lease (file + store heartbeat); ``release()`` is idempotent.

    ``acquire`` registers it as this process's lease of ``(project, run_id)``. A dispatcher
    acquires it before claiming the record and passes its ``token`` in the run request; the
    engine then adopts the same lease instead of creating a second one. The dispatcher releases
    it when it stops watching the run.
    """

    def __init__(self, project: str, run_id: str):
        self.project, self.run_id = project, run_id
        self.token = uuid.uuid4().hex
        self.adopted = False  # set when the engine took over a dispatcher's handoff lease
        self.handoff_pending = False  # acquire() registered it for a dispatcher handoff (not yet adopted)
        # Released for a remote orchestrator (another process) to acquire its own lease; the
        # dispatcher's watcher may still book an unbooked failure of that Job.
        self.handed_off = False
        self._file = HeartbeatLease(run_lease_anchor(project, run_id))
        self._heartbeat: _StoreHeartbeat | None = None
        self._held = False
        self._release_lock = threading.Lock()

    def _start(self) -> None:
        self._file.start(exclusive=True)
        try:
            try:
                claimed = _store().run_lease_claim(self.project, self.run_id, _OWNER, time.time())
            except (RunStoreError, OSError) as e:  # degraded: file lease only (as before)
                _logger.warning("run lease in store unavailable for %s (%s) — file lease only", self.run_id, e)
                claimed = None
            if claimed is False:  # a fresh foreign store lease stands (another host/process)
                raise LeaseHeldError(f"run {self.run_id} is already running in another process (store lease)")
            if claimed:
                self._heartbeat = _StoreHeartbeat(self.project, self.run_id)
                self._heartbeat.start()
        except BaseException:
            if self._heartbeat is not None:
                self._heartbeat.stop()
                self._heartbeat = None
            self._file.release()
            raise
        self._held = True

    def release(self) -> None:
        """Stop the heartbeat and release both leases (idempotent)."""
        with self._release_lock:
            if not self._held:
                return
            self._held = False
            heartbeat = self._heartbeat
            self._heartbeat = None
        try:
            if heartbeat is not None:
                heartbeat.stop()
        finally:
            try:
                self._file.release()
            finally:
                _unregister(self)

    def can_book_failure(self) -> bool:
        """Whether a dispatcher watching this lease may book an unbooked failure.

        True while this handle owns the live lease, or after :func:`release_handoff` released it
        so a remote orchestrator process could acquire its own lease — the dispatcher still watches
        that run's Job. A lease that simply lost ownership may not book."""
        return self.handed_off or self.is_owned()

    def is_owned(self) -> bool:
        """True while this handle still holds the run's live lease (not released or taken over)."""
        with self._release_lock:
            if not self._held:
                return False
        with _active_guard:
            if _active_leases.get((self.project, self.run_id)) is not self:
                return False
        lease = read_lease(run_lease_anchor(self.project, self.run_id))
        if lease is None or lease.pid != os.getpid() or lease.token != self._file._token:
            return False
        try:
            row = _store().run_lease(self.project, self.run_id)
        except (RunStoreError, OSError):
            return True  # store lease unreadable: our file lease still proves ownership here
        return row is None or row[0] == _OWNER


def _unregister(lease: RunLease) -> None:
    with _active_guard:
        if _active_leases.get((lease.project, lease.run_id)) is lease:
            _active_leases.pop((lease.project, lease.run_id), None)


def acquire(project: str, run_id: str) -> RunLease:
    """Acquire the run's live leases (file + store heartbeat) before claiming its record.

    Raises :class:`~fabrikant.gitops.LeaseHeldError` if another live owner (or another run lease
    of this process) already holds the run; the owner's lease stays untouched. The caller releases
    the returned handle (or hands ``lease.token`` to the engine in the same process via
    ``held(..., lease_token=...)``)."""
    key = (project, run_id)
    with _active_guard:
        if key in _active_leases:
            raise LeaseHeldError(f"run {run_id} is already running in this process")
        lease = RunLease(project, run_id)
        lease._start()
        lease.handoff_pending = True
        _active_leases[key] = lease
        return lease


def release_handoff(project: str, run_id: str, lease_token: str) -> bool:
    """Release a dispatcher's pending in-process lease before a remote orchestrator starts.

    A remote orchestrator (a Kubernetes Job pod) is another process and can only acquire its own
    lease if the dispatcher's file and store lease are released first. The lease handle stays
    marked as handed off so the dispatcher's watcher may still book an unbooked Job failure.
    Returns whether a matching pending lease was released."""
    if not lease_token:
        return False
    key = (project, run_id)
    with _active_guard:
        lease = _active_leases.get(key)
        if lease is None or lease.token != lease_token or lease.adopted or not lease.handoff_pending:
            return False
        lease.handoff_pending = False
        lease.handed_off = True
    lease.release()
    return True


@contextmanager
def held(project: str, run_id: str, *, lease_token: str = "") -> Iterator[RunLease]:
    """Holds the run's liveness leases (file + store heartbeat) for the duration of the block.

    Raises :class:`~fabrikant.gitops.LeaseHeldError` if another live process already runs
    ``run_id`` (e.g. a concurrent resume of the same approved run): the duplicate start fails
    before touching the record, and the owner keeps its leases. If the store lease cannot be
    claimed because the store is unavailable, the run continues with the file lease alone.

    ``lease_token`` names a lease a dispatcher already acquired for this run in this process:
    the engine adopts that lease and leaves releasing it to the dispatcher's watcher. A direct
    reentrant run of the same run in this process (a gate decided while the run is still
    pausing) shares the outer lease, which its outer holder releases."""
    key = (project, run_id)
    release_here = False
    lease: RunLease | None = None
    with _active_guard:
        current = _active_leases.get(key)
        if lease_token:
            if current is None or current.token != lease_token or current.adopted:
                raise LeaseHeldError(f"run {run_id} is already running in this process")
            current.adopted = True
            current.handoff_pending = False
            lease = current
        elif current is not None:
            if current.handoff_pending:
                raise LeaseHeldError(f"run {run_id} is already running in this process")
            lease = current  # reentrant: share the outer holder's lease, do not release it
        else:
            lease = RunLease(project, run_id)
            lease._start()
            _active_leases[key] = lease
            release_here = True
    try:
        yield lease
    finally:
        if release_here:
            lease.release()


def store_lease_expired(project: str, run_id: str, now: float | None = None) -> bool:
    """True only when the shared store holds a run-lease row for the run and its heartbeat expired.

    No row is ``False`` (not reaped early): in file-lease-only/degraded mode a live run in another
    process/container has no row this server can see, so its liveness is not visible here. A store
    error also fails closed (``False``); the stale-age limit still catches the run later."""
    now = time.time() if now is None else now
    try:
        row = _store().run_lease(project, run_id)
    except (RunStoreError, OSError) as e:
        _logger.warning("run lease unreadable for %s (%s) — not reaped as orphaned", run_id, e)
        return False
    if row is None:
        return False
    _owner, heartbeat = row
    return not _lease_fresh(heartbeat, now)


def is_held_elsewhere(project: str, run_id: str, now: float | None = None) -> bool:
    """True while another live foreign process renews the run's lease (file or store).

    A store error fails closed (True): with the heartbeat unreadable a live run elsewhere
    cannot be ruled out, and skipping a corpse until the next start is cheaper than failing
    a live run (and consuming its retry attempt)."""
    if lease_held_by_other(run_lease_anchor(project, run_id), now):
        return True
    try:
        row = _store().run_lease(project, run_id)
    except (RunStoreError, OSError) as e:
        _logger.warning("run lease unreadable for %s (%s) — not reaped", run_id, e)
        return True
    if row is None:
        return False
    owner, heartbeat = row
    return owner != _OWNER and _lease_fresh(heartbeat, time.time() if now is None else now)


def is_held(project: str, run_id: str, now: float | None = None) -> bool:
    """True while any live process (this one included) holds the run's lease (file or store).

    Unlike :func:`is_held_elsewhere` this also counts this process's own lease, so a periodic
    sweep inside a running server does not reap its own live runs. A store error fails closed
    (True), as there. ``False`` means the lease definitively expired or never stood: the owner
    process is gone and the run is orphaned."""
    now = time.time() if now is None else now
    lease = read_lease(run_lease_anchor(project, run_id))
    if lease is not None and lease.is_fresh(now):
        return True
    try:
        row = _store().run_lease(project, run_id)
    except (RunStoreError, OSError) as e:
        _logger.warning("run lease unreadable for %s (%s) — treated as held", run_id, e)
        return True
    if row is None:
        return False
    _owner, heartbeat = row
    return _lease_fresh(heartbeat, now)


def forget(project: str, run_id: str) -> None:
    """Delete the run's store lease row whoever holds it (reaper cleanup; best effort)."""
    with contextlib.suppress(RunStoreError, OSError):
        _store().run_lease_release(project, run_id)
