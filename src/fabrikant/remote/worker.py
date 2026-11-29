"""Entry point of a run pod: ``python -m fabrikant.remote.worker``.

Waits for the input the server puts into the exchange directory, executes the one run with the
ordinary engine, publishes its results while it runs, writes the completion marker last and stays
until the server has acknowledged the import (or the retention time is over).

The pod's environment sets ``FABRIKANT_HOME`` to an empty volume before this module is imported.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

from .. import config
from ..secrets import scrub_text
from .delivery import DirectoryDelivery
from .paths import IoPaths

INPUT_TIMEOUT_ENV = "FABRIKANT_WORKER_INPUT_TIMEOUT"
RETENTION_ENV = "FABRIKANT_WORKER_RETENTION"
INTERVAL_ENV = "FABRIKANT_WORKER_PUBLISH_INTERVAL"
DEFAULT_INPUT_TIMEOUT_S = 300.0
DEFAULT_RETENTION_S = 3600.0
DEFAULT_INTERVAL_S = 1.0
_WAIT_STEP_S = 0.2


def _seconds(name: str, default: float) -> float:
    return float(os.environ.get(name) or default)


def _wait_for(marker: Path, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while not marker.exists():
        if time.monotonic() >= deadline:
            return False
        time.sleep(_WAIT_STEP_S)
    return True


def execute(archive: Path, sink: DirectoryDelivery, interval: float) -> None:
    """Set up the input archive in ``FABRIKANT_HOME``, run the loop and publish everything but the marker."""
    from ..engine import RunHooks, run_loop
    from .publisher import RunPublisher, result_bundle
    from .runinput import unpack

    unpacked = unpack(archive, config.FABRIKANT_HOME)
    request = unpacked.request
    publisher = RunPublisher(sink, request.project, request.run_id)
    bundles: list[bytes] = []

    def warn(message: str) -> None:
        publisher.run_dir.mkdir(parents=True, exist_ok=True)
        with config._log_lock, (publisher.run_dir / f"{request.run_id}.log").open("a", encoding="utf-8") as f:
            f.write(scrub_text(message) + "\n")

    def collect(workdir: Path) -> None:
        # Before the worktree is removed: the commits and changes of the run, as a bundle.
        if unpacked.repo is None:
            return
        try:
            if bundle := result_bundle(workdir, unpacked.repo.base, request.run_id, warn):
                bundles.append(bundle)
        except Exception as e:  # the run's outcome stands even if its code result cannot be packed
            warn(f"⚠ code result not delivered: {e}")

    stop = threading.Event()

    def publish_loop() -> None:
        while not stop.wait(interval):
            try:
                publisher.publish()
            except Exception as e:  # the final publish below reports a persistent problem
                print(f"publish failed: {scrub_text(str(e))}", file=sys.stderr)

    thread = threading.Thread(target=publish_loop, daemon=True)
    thread.start()
    try:
        kwargs = request.run_loop_kwargs()
        kwargs["held_scope"] = None  # the claim is the server's
        run_loop(request.project, request.loop, **kwargs, hooks=RunHooks(book_end=False, before_cleanup=collect))
    finally:
        stop.set()
        thread.join()
        if bundles:
            publisher.publish_file(f"{request.run_id}.bundle", bundles[-1])
        publisher.publish_run_files(warn)
        publisher.publish(final=True)


def main() -> int:
    """Run one job; exit 0 only if the server acknowledged the results."""
    paths = IoPaths.from_env()
    if not _wait_for(paths.start_marker, _seconds(INPUT_TIMEOUT_ENV, DEFAULT_INPUT_TIMEOUT_S)):
        print("no input arrived", file=sys.stderr)
        return 1
    sink = DirectoryDelivery(paths.outbox)
    error = ""
    try:
        execute(paths.input_archive, sink, _seconds(INTERVAL_ENV, DEFAULT_INTERVAL_S))
    except Exception as e:
        error = scrub_text(f"{type(e).__name__}: {e}")
        print(f"run failed: {error}", file=sys.stderr)
    sink.complete(error)
    if not _wait_for(paths.ack_marker, _seconds(RETENTION_ENV, DEFAULT_RETENTION_S)):
        print("results were not fetched in time", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
