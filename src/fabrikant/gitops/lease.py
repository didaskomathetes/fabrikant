"""Worktree lease files, heartbeat leases and orphan cleanup (extracted from ``gitops``).

Implements lease parsing/writing/release, the heartbeat lease (ADR 0028) and startup
orphan cleanup of worktrees and lease files. Patchable collaborators are resolved through
the :mod:`fabrikant.gitops` facade at call time.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import TypeGuard

from .. import config
from ..atomicfile import write_atomic
from ..filelock import locked
from ..i18n import t


def _g() -> ModuleType:
    """The :mod:`fabrikant.gitops` facade, resolved lazily (tests patch ``gitops.*``)."""
    from .. import gitops

    return gitops


def lease_path(wt: Path) -> Path:
    """Lease file of a run worktree: sibling file `<run_id>.lease` (not in the git tree)."""
    return wt.parent / f"{wt.name}{config.WORKTREE_LEASE_SUFFIX}"


def lease_lock(wt: Path) -> contextlib.AbstractContextManager[None]:
    """Project-wide lock (`<project>.lock`) around lease writing/removal and cleanup check.

    Makes "check lease → claim (remove lease)" atomic with respect to creating/renewing a
    lease. The removal of the worktree itself runs outside (under `repo_lock`) so
    this lock is never held across the `repo_lock` acquisition (ADR 0028).
    Host-local (flock); multiple hosts/instances: issue #86, design in ADR 0084. Not reentrant."""
    return locked(wt.parent)


@dataclass(frozen=True)
class LeaseInfo:
    """Contents of a lease file (ADR 0028): owner PID, last heartbeat, ownership token."""

    pid: int
    heartbeat: float
    token: str = ""

    @classmethod
    def parse(cls, raw: str) -> LeaseInfo | None:
        """Validated lease from JSON; None on corrupt content (not an object, PID ≤ 0,
        heartbeat not finite/≤ 0, wrong types) — a corrupt lease never protects."""
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        pid, heartbeat, token = data.get("pid"), data.get("heartbeat"), data.get("token", "")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return None
        if not _is_number(heartbeat) or not math.isfinite(heartbeat) or heartbeat <= 0:
            return None
        if not isinstance(token, str):
            return None
        return cls(pid, float(heartbeat), token)

    def to_json(self) -> str:
        return json.dumps({"pid": self.pid, "heartbeat": self.heartbeat, "token": self.token})

    def is_fresh(self, now: float) -> bool:
        """Heartbeat is at most `WORKTREE_LEASE_TIMEOUT_S` away from `now`.

        Symmetric: a heartbeat slightly in the future (clock set back, NTP)
        counts as fresh; one far in the future is corrupt and does not protect."""
        return math.isfinite(now) and abs(now - self.heartbeat) <= config.WORKTREE_LEASE_TIMEOUT_S


def _is_number(value: object) -> TypeGuard[int | float]:
    """int/float, but not bool (JSON `true` is an int in Python)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _read_lease_text(wt: Path) -> str | None:
    try:
        return _g().lease_path(wt).read_text(encoding="utf-8")
    except OSError:
        return None


def read_lease(wt: Path) -> LeaseInfo | None:
    """Lease of the worktree; None if missing or corrupt."""
    raw = _g()._read_lease_text(wt)
    return None if raw is None else _g().LeaseInfo.parse(raw)


def write_lease(wt: Path, token: str | None = None) -> str:
    """Writes/renews the worktree's lease (PID + heartbeat) atomically (ADR 0028)."""
    path = _g().lease_path(wt)
    path.parent.mkdir(parents=True, exist_ok=True)
    lease = LeaseInfo(os.getpid(), time.time(), token or uuid.uuid4().hex)
    write_atomic(path, lease.to_json())
    return lease.token


def release_lease(wt: Path, token: str | None = None) -> None:
    """Removes the own lease: with `token` only on the same ownership token, otherwise only on own PID."""
    lease = _g().read_lease(wt)
    if lease is None:
        return
    owned = lease.token == token if token is not None else lease.pid == os.getpid()
    if owned:
        _g().lease_path(wt).unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # Process exists, but belongs to another user only
    return True


def lease_held_by_other(wt: Path, now: float | None = None) -> bool:
    """True if *another* live process holds the worktree via a fresh lease.

    Missing/corrupt lease, own PID, dead PID or expired heartbeat = not held."""
    lease = _g().read_lease(wt)
    if lease is None or lease.pid == os.getpid():
        return False
    if not lease.is_fresh(time.time() if now is None else now):
        return False
    return _g()._pid_alive(lease.pid)


class LeaseHeldError(RuntimeError):
    """`HeartbeatLease.start(exclusive=True)`: another live process already holds the lease."""


# In-process registries of active `HeartbeatLease` tokens per anchor path, so a resume can wait for a pausing
# run to finish releasing its worktree branch before it restores and re-attaches the same worktree (#709).
_active_leases: dict[str, set[str]] = {}
_active_leases_cond = threading.Condition()


def _lease_key(wt: Path) -> str:
    return str(Path(wt).absolute())


def _register_active_lease(wt: Path, token: str) -> None:
    g = _g()
    with g._active_leases_cond:
        g._active_leases.setdefault(g._lease_key(wt), set()).add(token)


def _unregister_active_lease(wt: Path, token: str) -> None:
    g = _g()
    key = g._lease_key(wt)
    with g._active_leases_cond:
        tokens = g._active_leases.get(key)
        if tokens is not None:
            tokens.discard(token)
            if not tokens:
                g._active_leases.pop(key, None)
        g._active_leases_cond.notify_all()


def wait_for_lease_release(wt: Path, timeout: float | None = None) -> bool:
    """Wait until no `HeartbeatLease` in this process holds ``wt`` (``timeout`` None: no limit).

    A pause writes ``needs_approval`` before it releases the branch and the worktree lease; a resume in the same
    process must wait for that transition instead of racing its branch release (#709)."""
    g = _g()
    key = g._lease_key(wt)
    with g._active_leases_cond:
        return g._active_leases_cond.wait_for(lambda: not g._active_leases.get(key), timeout)


class HeartbeatLease:
    """Holds a lease file next to ``anchor`` via heartbeat thread until `release()` (ADR 0028).

    Used for run worktrees (call `start()` before creating the worktree: that way a foreign
    cleanup never sees a run's worktree without a lease) and for run liveness
    (:mod:`fabrikant.run_lease`). All write accesses run under `lease_lock`."""

    def __init__(self, wt: Path):
        self._wt = wt
        self._token = uuid.uuid4().hex
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, daemon=True, name=f"fabrikant-lease-{wt.name}")

    def start(self, *, exclusive: bool = False) -> None:
        """Writes the lease and starts the heartbeat.

        exclusive: raise :class:`LeaseHeldError` instead of taking over a lease another live
        process holds (check and write are atomic under `lease_lock`). Otherwise the loser
        would overwrite the owner's lease and remove it on release, leaving the owner without one."""
        with _g().lease_lock(self._wt):
            if exclusive and _g().lease_held_by_other(self._wt):
                raise LeaseHeldError(t("gitops.lease_held_by_other", path=_g().lease_path(self._wt)))
            _g().write_lease(self._wt, self._token)
        _g()._register_active_lease(self._wt, self._token)
        try:
            self._thread.start()
        except BaseException:
            _g()._unregister_active_lease(self._wt, self._token)
            raise

    def _renew(self) -> bool:
        """Renews the lease as long as it belongs to us; False if it was removed or taken over.

        A corrupt (existing, unreadable) lease belongs to nobody and is overwritten."""
        with _g().lease_lock(self._wt):
            lease = _g().read_lease(self._wt)
            lost = lease.token != self._token if lease is not None else not _g().lease_path(self._wt).exists()
            if lost:
                return False
            _g().write_lease(self._wt, self._token)
        return True

    def _beat(self) -> None:
        while not self._stop.wait(config.WORKTREE_LEASE_HEARTBEAT_S):
            # Ignore write errors: the next tick tries again, expiry after timeout is the fallback
            with contextlib.suppress(OSError, TypeError):
                if not self._renew():
                    return  # lost (expired and cleaned up): do not recreate

    def release(self) -> None:
        """Stops the heartbeat and removes the lease file (idempotent)."""
        self._stop.set()
        if self._thread.is_alive():
            # Wait in case a file-system access is still running; otherwise
            # the heartbeat could write the lease again after removal.
            self._thread.join()
        try:
            with _g().lease_lock(self._wt):
                _g().release_lease(self._wt, self._token)
        finally:
            _g()._unregister_active_lease(self._wt, self._token)


# Name of the worktree use (ADR 0028); same class as the run-liveness lease.
WorktreeLease = HeartbeatLease


def _run_lease_held_elsewhere(project: str, run_id: str) -> bool:
    """Whether another live process (e.g. a run Job in another Pod/host) holds the run's store lease.

    Called outside `lease_lock`: this reads the shared run store, while the lock must stay short
    so live worktree heartbeats cannot expire behind database I/O (ADR 0028)."""
    from .. import run_lease

    return run_lease.is_held_elsewhere(project, run_id)


def _lease_held_by_this_process(wt: Path) -> bool:
    """Whether an active :class:`HeartbeatLease` of this process holds ``wt``.

    Startup cleanup normally runs before any local run, but a cleanup in the same process
    (e.g. tests or a concurrent resume) must keep a worktree whose lease is active here."""
    g = _g()
    with g._active_leases_cond:
        return bool(g._active_leases.get(g._lease_key(wt)))


def _worktree_protected_from_cleanup(proj_dir: Path, wt: Path) -> bool:
    """Whether ``wt`` belongs to a run that must survive cleanup (ADR 0028).

    A paused run stays, as does a run whose shared run-liveness lease is held elsewhere
    (a run Job in another Pod/container has a different PID namespace, so its worktree-lease
    PID is not visible here; ADR 0075 / ADR 0084), or one whose worktree lease is active in
    this process. The store read runs outside `lease_lock`."""
    from ..runs import get_run

    if _g()._lease_held_by_this_process(wt):
        return True
    record = get_run(wt.name, proj_dir.name)
    if record and record.get("status") == "needs_approval":
        return True
    return _g()._run_lease_held_elsewhere(proj_dir.name, wt.name)


def _worktree_project_dirs() -> list[Path]:
    """Existing project worktree directories below every worktree root."""
    return [
        proj_dir
        for root in _g().worktree_roots()
        if root.is_dir()
        for proj_dir in sorted(root.iterdir())
        if proj_dir.is_dir()
    ]


def _worktree_subdirs(proj_dir: Path) -> list[Path]:
    """Sorted worktree run directories of one project."""
    return sorted(p for p in proj_dir.iterdir() if p.is_dir())


def _claim_worktree(wt: Path) -> bool:
    """Claims `wt` for cleanup; True if its lease was unheld and is now removed.

    Check + lease removal are atomic under `lease_lock`, so a concurrent create/renew
    either wins before the check or sees the removed lease (ADR 0028)."""
    with _g().lease_lock(wt):
        if _g().lease_held_by_other(wt):
            return False
        _g().lease_path(wt).unlink(missing_ok=True)
    return True


def _cleanup_project_worktrees(proj_dir: Path, repo_root: Path, keep: set[str]) -> list[Path]:
    """Clean up one project's orphaned worktrees and lease files, returning the removed worktrees."""
    removed: list[Path] = []
    for wt in _g()._worktree_subdirs(proj_dir):
        if wt.name in keep or _g()._worktree_protected_from_cleanup(proj_dir, wt):
            continue
        if not _g()._claim_worktree(wt):
            continue
        # Remove outside `lease_lock`: `remove_worktree` itself holds `repo_lock`
        # (can block up to ~600 s) — `lease_lock` must never be held across it (ADR 0028).
        _g().remove_worktree(repo_root, wt)
        removed.append(wt)
    _g()._remove_orphaned_leases(proj_dir, keep)
    return removed


def _project_repo_root(proj_dir: Path, specs: Mapping[str, dict]) -> Path | None:
    """Repo root of a configured project, or None if the project has no usable `repo:` spec."""
    spec = specs.get(proj_dir.name)
    if not spec or spec.get("_error") or not spec.get("repo"):
        return None
    return Path(spec["root"])


def _remove_legacy_project_worktree(proj_dir: Path, repo_root: Path) -> bool:
    """Remove a legacy shared `<project>/` worktree; True if `proj_dir` was one."""
    if not (proj_dir / ".git").exists():
        return False
    _g().remove_worktree(repo_root, proj_dir)
    return True


def _cleanup_project(proj_dir: Path, specs: Mapping[str, dict], keep: set[str]) -> list[Path]:
    """Remove orphaned worktrees of one configured project, returning the removed paths."""
    repo_root = _g()._project_repo_root(proj_dir, specs)
    if repo_root is None:
        return []
    if _g()._remove_legacy_project_worktree(proj_dir, repo_root):
        return [proj_dir]
    return _g()._cleanup_project_worktrees(proj_dir, repo_root, keep)


def cleanup_orphaned_worktrees(active_run_ids: set[str] | None = None) -> list[Path]:
    """Removes worktrees of orphaned runs (crash/kill) — call at startup (ADR 0028).

    Worktrees of paused runs (`needs_approval`) and `active_run_ids` are kept;
    a `running` record without an active process counts as crashed. Worktrees with a fresh
    lease of another live process also stay (multi-process, ADR 0028), as do worktrees whose
    run-liveness lease is still held elsewhere (a run Job in another Pod/container, ADR 0075/0084).
    The lease check + the claim (lease removal) run under `lease_lock`; the shared store
    read and the removal of the worktree (`remove_worktree`, under `repo_lock`) happen
    outside, so `lease_lock` is never held across a database read or `repo_lock` acquisition.
    Legacy worktrees (`<project>/` itself is a worktree) are removed as well,
    as are unheld lease files without a worktree. Searches all `worktree_roots()`.
    Returns the removed worktree paths."""
    from ..specs import load_projects

    removed: list[Path] = []
    keep = active_run_ids or set()
    proj_dirs = _g()._worktree_project_dirs()
    if not proj_dirs:
        return removed
    specs = load_projects()
    for proj_dir in proj_dirs:
        removed.extend(_g()._cleanup_project(proj_dir, specs, keep))
    return removed


def _remove_orphaned_leases(proj_dir: Path, keep: set[str]) -> None:
    """Remove lease files without a worktree (e.g. crash between lease and `ensure_worktree`).

    A fresh lease of another live process stays: its run may just be
    creating the worktree. A live run-liveness lease (possibly in another Pod/host)
    protects it as well; the store read runs outside `lease_lock`."""
    for path in sorted(proj_dir.glob(f"*{config.WORKTREE_LEASE_SUFFIX}")):
        wt = path.with_name(path.name.removesuffix(config.WORKTREE_LEASE_SUFFIX))
        if wt.name in keep or wt.exists() or _g()._run_lease_held_elsewhere(proj_dir.name, wt.name):
            continue
        with _g().lease_lock(wt):
            if not wt.exists() and not _g().lease_held_by_other(wt):
                path.unlink(missing_ok=True)
