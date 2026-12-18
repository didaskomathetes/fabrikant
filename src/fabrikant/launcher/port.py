"""Run launcher port (ports & adapters / hexagonal).

The port is the contract defined by the core (``engine.py``) for the
**execution substrate**: *where* a fully specified run-work call
is executed. The **scheduling policy** (claim, dedup, priority,
``queued`` records) lives in the core and stays substrate-independent; the launcher
only decides whether the work runs in a thread (in-process), a k8s job or
an ECS task.

Structural (duck typing) — adapters do not have to inherit, they only have to fulfill the
signature (like :class:`fabrikant.backends.port.AgentBackend`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, TypedDict, runtime_checkable

if TYPE_CHECKING:
    from ..runrequest import RunRequest


@dataclass(frozen=True, slots=True)
class RunHandle:
    """Opaque reference to a started or adopted run."""

    run_id: str
    project: str
    launcher: str = ""


@dataclass(frozen=True, slots=True)
class RunOutcome:
    """Result of waiting for a run; booking stays in the core.

    ``exception`` carries a runner exception from a local adapter so the core can re-raise the
    original error type (e.g. :class:`SetupError`) instead of only a generic error string."""

    run_id: str
    project: str
    status: str
    record: dict[str, Any] | None = None
    exception: BaseException | None = None


class LauncherStatus(TypedDict):
    """Substrate observability: pool size (`workers`), busy workers (`busy`),
    queued work (`queue`), priority work running beside the pool (`beside`:
    manual/resume runs), and the system lane's cap, running and queued work
    (`system_workers`/`system_busy`/`system_queue`). In-process: the worker
    pool and the system lane; remote substrates report the corresponding
    capacity figures."""

    workers: int
    busy: int
    queue: int
    beside: int
    system_workers: int
    system_busy: int
    system_queue: int


@runtime_checkable
class RunLauncher(Protocol):
    """Substrate that executes run work (in-process threads, k8s jobs, ECS tasks).

    `name` is a class attribute (substrate identifier, e.g. "inprocess").
    Work callables are zero-arg closures built by the core (claim + ``run_loop``
    + release); the launcher executes them and knows nothing about runs.
    """

    name: str

    def start(self, request: RunRequest) -> RunHandle:
        """Start one run request and return a handle immediately. No adapter books a run."""
        ...

    def wait(self, handle: RunHandle, timeout: float | None = None) -> RunOutcome | None:
        """Wait for the run to finish; ``None`` when ``timeout`` expires first."""
        ...

    def cancel(self, handle: RunHandle) -> bool:
        """Record a cancel request and stop the execution; True if the run was still active.

        May block for up to about 30 s while a just-started run has not written its
        record yet, so an early cancel request is not lost."""
        ...

    def adopt(self, run_id: str) -> RunHandle | None:
        """Re-attach to a live run after a restart (lease-based); None if unknown or finished."""
        ...

    def submit(self, work: Callable[[], None]) -> None:
        """Fire-and-forget work item (trigger runs, retry attempts).

        In-process: queue into the worker pool. Remote: dispatch job/task.
        Must not raise for a normal submission."""
        ...

    def submit_system(self, work: Callable[[], None]) -> None:
        """Trigger run of a `lane: system` loop: light, worktree-less
        housekeeping (token refresh, merge checks) that must not queue behind
        long runs in the pool. Runs in a separate, bounded execution context
        (in-process: ``FABRIKANT_SYSTEM_WORKERS`` threads and a queue); the cap
        is the enforcement, the spec allowlist only describes what belongs
        there. Which loops use the lane stays in the core (ADR 0057).
        ``RuntimeError`` (context does not start, launcher shut down) is
        passed on — the core then drops the queued trigger."""
        ...

    def submit_priority(self, work: Callable[[], None]) -> None:
        """Work item with priority that may wait for capacity, in an
        isolated context (manual/resume runs).

        In-process: own daemon thread (blocks on the slot, occupies no
        pool worker). If the context does not start, ``RuntimeError`` is
        passed on — the core then cleans up claim/wait counter."""
        ...

    def status(self) -> LauncherStatus:
        """Substrate observability (see :class:`LauncherStatus`)."""
        ...

    def register_run(self, run_id: str, stop: Callable[[], None]) -> None:
        """Register the stop callback of an active run (ADR 0098).

        In-process: kept in a map and called by :meth:`stop`. Remote substrates may ignore it
        and stop the job/pod by ``run_id`` in :meth:`stop`."""
        ...

    def unregister_run(self, run_id: str) -> None:
        """Forget the stop callback of a run that ended (ADR 0098)."""
        ...

    def stop(self, run_id: str) -> bool:
        """Stop the execution of a run (ADR 0098), idempotent; whether something was active.

        In-process: invokes the registered stop callback (sets the run's cancel token)."""
        ...

    def shutdown(self, timeout: float = ...) -> bool:
        """Drain the substrate (server end): refuse new system-lane work, drop
        the queued (not yet started) system-lane work and wait up to ``timeout`` s
        for the running system-lane work. Returns whether the system lane is idle.
        Idempotent, no-op if nothing is running."""
        ...
