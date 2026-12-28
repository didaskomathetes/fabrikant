"""Shared test helpers (not a fixture module: import directly, `from helpers import …`)."""

from __future__ import annotations

import copy
import importlib.util
import io
import os
import shlex
import sys
import time
import urllib.error
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from types import ModuleType
from typing import TypeVar

from fabrikant.runs import runs_dir_for
from fabrikant.runstore import STORE

T = TypeVar("T")


def put_run(project: str, record: dict) -> dict:
    """Store ``record`` as is on the active run store backend, replacing an existing run.

    Like the engine it also creates the project's log directory (``runs/<project>/``).

    Seeding for tests: no transition checks. The record must be one the SQL store accepts too
    (known fields only); ``loop`` defaults to ``""``. Returns the stored (redacted) copy."""
    seeded = {"loop": "", **copy.deepcopy(record)}
    runs_dir_for(project)
    return STORE._modify(project, seeded["id"], lambda _current: seeded)


def stored_run(run_id: str, project: str | None = None) -> dict:
    """Raw record of an existing run from the active run store backend."""
    return not_none(STORE.get_record(run_id, project))


SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def escalation_warnings(spec: dict) -> list[str]:
    """``identity_warnings`` caused by ``escalate_on_fix_failure`` without a matching escalation loop."""
    from fabrikant import specs

    return [w for w in specs.identity_warnings(spec, check_push=False) if "escalate_on_fix_failure" in w]


def load_script(filename: str, name: str, directory: Path = SCRIPTS_DIR) -> ModuleType:
    """Load the script from ``directory`` (default: ``scripts/``) as module ``name``.

    Needed because filenames with hyphens cannot be imported.
    Registers the module in ``sys.modules`` before executing it — dataclasses resolve annotations via it.
    """
    spec = importlib.util.spec_from_file_location(name, directory / filename)
    assert spec is not None and spec.loader is not None, filename
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def not_none(value: T | None) -> T:
    """Optional result that the test expects to be present (assert + type narrowing in one)."""
    assert value is not None
    return value


def http_error(
    code: int,
    url: str = "https://x",
    reason: str = "err",
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    """``HTTPError`` as from ``urlopen``: headers as ``Message``, ``body`` readable via ``.read()``."""
    msg = Message()
    for key, value in (headers or {}).items():
        msg[key] = value
    return urllib.error.HTTPError(url, code, reason, msg, io.BytesIO(body))


def gate_context(record: dict | None) -> dict:
    """What a paused run's gate shows: the request's subject with the record's reference when the run waits on a
    ``step_run`` request (ADR 0078 "Stage 2: ``step_run``"), else its approval record (a pre-stage-2 run)."""
    approval = dict((record or {}).get("approval") or {})
    request_id = approval.get("decision_request")
    if not request_id:
        return approval
    from fabrikant.decisions import service

    return {**service.get(request_id).subject, **approval}


def approve_gate(project: str, run_id: str, actor: str = "ann") -> None:
    """Approve a paused run's gate without waking it (the test resumes it with ``run_loop(resume_id=…)``): its
    ``step_run`` request, else the run approval (a pre-stage-2 run)."""
    from fabrikant.decisions import service
    from fabrikant.decisions.model import Actor
    from fabrikant.decisions.runlink import waiting_on

    record = STORE.get_record(run_id, project)
    assert record is not None
    if request_id := waiting_on(record):
        service.respond(request_id, "approve", actor=Actor.human(actor, "operator"))
    else:
        STORE.approve(project, run_id, record, actor)


class ProcessTreeProbe:
    """FIFO witness that a background child was running and then died with its process group.

    The created FIFO is opened non-blocking on the read end. The command opens its write end before
    starting the background child, so the child inherits the descriptor and writes one line once it
    runs. End-of-file arrives only when every holder of the write end is dead (zombies included), so
    callers never poll PIDs or read ``/proc``."""

    READY = b"started\n"
    EOF_WAIT_S = 5.0

    def __init__(self, tmp_path: Path) -> None:
        self.fifo = tmp_path / "process-tree.fifo"
        os.mkfifo(self.fifo)
        self._fd = os.open(self.fifo, os.O_RDONLY | os.O_NONBLOCK)
        write_end = shlex.quote(str(self.fifo))
        self.command = [
            "sh",
            "-c",
            f"exec 3>{write_end}; sh -c 'printf \"started\\n\" >&3; exec sleep 60' >/dev/null 2>&1 & wait",
        ]
        self._data = b""
        self._no_writer = False

    def __enter__(self) -> ProcessTreeProbe:
        return self

    def __exit__(self, *exc: object) -> None:
        os.close(self._fd)

    def _poll(self) -> None:
        while True:
            try:
                chunk = os.read(self._fd, 4096)
            except BlockingIOError:
                self._no_writer = False
                return
            if not chunk:
                self._no_writer = True
                return
            self._data += chunk
            self._no_writer = False

    @property
    def started(self) -> bool:
        """Whether the background child has written its ready line (polls the FIFO)."""
        self._poll()
        return self.READY in self._data

    def assert_killed(self, event: str, timeout: float = EOF_WAIT_S) -> None:
        """Require that the child was running before ``event`` and that all writers are gone.

        Raises:
            AssertionError: the child never wrote its ready line before the event, or the FIFO still
                has a writer after ``timeout`` seconds (the background child survived)."""
        deadline = time.monotonic() + timeout
        while True:
            self._poll()
            if self.started and self._no_writer:
                return
            if not self.started and self._no_writer:
                raise AssertionError(f"background child was not running before {event}")
            if time.monotonic() >= deadline:
                raise AssertionError(f"background child survived {event}: FIFO still has a writer")
            time.sleep(0.02)


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Poll `predicate` until it holds or `timeout` elapses, so tests wait for state instead of a fixed time."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()
