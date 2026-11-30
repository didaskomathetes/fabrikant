"""Run launcher port (ports & adapters / hexagonal).

The port is the contract defined by the core (``engine.py``) for the
**execution substrate**. It has two sides (ADR 0073):

- *server-side work* (``submit``/``submit_priority``): zero-argument callables that claim a run
  slot, supervise one run and release the slot. They never leave the server process.
- *the run itself* (``execute``): a serializable :class:`~fabrikant.launcher.request.RunRequest`,
  executed in this process, in a Kubernetes Job, ...

The **scheduling policy** (claim, dedup, priority, ``queued`` records) lives in the core and
stays substrate-independent.

Structural (duck typing) — adapters do not have to inherit, they only have to fulfill the
signature (like :class:`fabrikant.backends.port.AgentBackend`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, TypedDict, runtime_checkable

from .request import RunRequest


class LauncherStatus(TypedDict):
    """Substrate observability: pool size (`workers`), busy workers (`busy`),
    queued work (`queue`). In-process: the worker pool; remote substrates
    report the corresponding capacity figures."""

    workers: int
    busy: int
    queue: int


@runtime_checkable
class RunLauncher(Protocol):
    """Substrate that executes runs (in-process threads, k8s jobs, ECS tasks).

    `name` is a class attribute (substrate identifier, e.g. "inprocess").
    `supports_resume` is False if the substrate cannot continue a paused (`needs_approval`) run.
    Work callables are zero-arg closures built by the core (claim + ``execute``
    + release); the launcher runs them in the server process and knows nothing about them.
    """

    name: str
    supports_resume: bool

    def submit(self, work: Callable[[], None]) -> None:
        """Fire-and-forget work item (trigger runs, retry attempts).

        In-process: queue into the worker pool. Remote: dispatch job/task.
        Must not raise for a normal submission."""
        ...

    def submit_priority(self, work: Callable[[], None]) -> None:
        """Work item with priority that may wait for capacity, in an
        isolated context (manual/resume runs).

        In-process: own daemon thread (blocks on the slot, occupies no
        pool worker). If the context does not start, ``RuntimeError`` is
        passed on — the core then cleans up claim/wait counter."""
        ...

    def execute(self, request: RunRequest) -> dict:
        """Execute one run and block until it has ended; returns the final run record.

        The record is in the run store when this returns, and a substrate failure is a record with
        status ``error``, not an exception. A remote substrate attaches to a run that is already
        executing under the same ``run_id`` instead of starting it twice."""
        ...

    def cancel(self, run_id: str, actor: str | None = None) -> bool:
        """Request the end of a running run. False if the substrate cannot (or knows no such run)."""
        ...

    def recover(self) -> list[RunRequest]:
        """Runs that are still executing outside this process (after a server restart).

        In-process: none, runs die with the server. Raises if the substrate cannot be asked."""
        ...

    def status(self) -> LauncherStatus:
        """Substrat-Beobachtbarkeit (in-process: ``workers``/``busy``/``queue``)."""
        ...

    def shutdown(self) -> None:
        """Drain the substrate (server end). Idempotent, no-op if nothing is running."""
        ...
