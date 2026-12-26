"""pytest plugin writing fabrikant's structured test-progress report.

Enable it in a shell step's pytest command::

    pytest -p fabrikant.pytest_plugin --fabrikant-report-log=.fabrikant-session/progress.jsonl

The plugin writes one JSON object per line: ``test_start`` when a test starts and ``test_end`` with
its measured ``duration`` when it finishes. Only the pytest controller writes, so pytest-xdist worker
reports are not duplicated; the report file is truncated at session start so entries from an earlier
run never appear as current progress. Write errors are reported once as a warning and never fail the
test run.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .i18n import t

REPORT_LOG_OPTION = "--fabrikant-report-log"
_OPTION_DEST = "fabrikant_report_log"
_START_EVENT = "test_start"
_END_EVENT = "test_end"

#: Active writer of this pytest process (one session at a time).
_writer: ReportLogWriter | None = None


class ReportLogWriter:
    """Appends fabrikant progress JSON lines for one pytest session; best effort, never crashes pytest."""

    def __init__(self, path: str | os.PathLike[str], *, clock: Callable[[], float] = time.monotonic):
        self.path = Path(path)
        self._clock = clock
        self._stream: Any = None
        self._starts: dict[str, float] = {}
        self._warned = False

    def start(self) -> None:
        """Truncate/create the report and open it for line-flushed appends."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._stream = self.path.open("w", encoding="utf-8")
        except OSError as e:
            self._warn(e)
            self._stream = None

    def close(self) -> None:
        """Close the report stream if open."""
        stream, self._stream = self._stream, None
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()

    def test_started(self, nodeid: str) -> None:
        """Record one started test and remember its monotonic start time."""
        self._starts[nodeid] = self._clock()
        self._write({"event": _START_EVENT, "nodeid": nodeid})

    def test_finished(self, nodeid: str) -> None:
        """Record one finished test with its measured duration when its start was seen."""
        started = self._starts.pop(nodeid, None)
        record: dict[str, Any] = {"event": _END_EVENT, "nodeid": nodeid}
        if started is not None:
            record["duration"] = max(0.0, self._clock() - started)
        self._write(record)

    def _write(self, record: dict[str, Any]) -> None:
        if self._stream is None:
            return
        try:
            self._stream.write(json.dumps(record, separators=(",", ":")) + "\n")
            self._stream.flush()
        except OSError as e:
            self._warn(e)
            self.close()

    def _warn(self, error: OSError) -> None:
        if self._warned:
            return
        self._warned = True
        warnings.warn(
            t("pytest_plugin.report_log_unavailable", path=str(self.path), error=error),
            RuntimeWarning,
            stacklevel=2,
        )


def pytest_addoption(parser: Any) -> None:
    """Register the ``--fabrikant-report-log`` pytest option."""
    group = parser.getgroup("fabrikant")
    group.addoption(
        REPORT_LOG_OPTION,
        action="store",
        dest=_OPTION_DEST,
        default=None,
        metavar="PATH",
        help="Write fabrikant structured test-progress JSON lines to PATH (controller only).",
    )


def pytest_sessionstart(session: Any) -> None:
    """Open and truncate the report in the controller process (not in xdist workers)."""
    global _writer
    config = session.config
    path = config.getoption(_OPTION_DEST)
    if not path or getattr(config, "workerinput", None) is not None:
        return
    writer = ReportLogWriter(path)
    writer.start()
    _writer = writer


def pytest_runtest_logstart(nodeid: str, location: tuple[str, int | None, str]) -> None:
    """Emit ``test_start`` when a test starts running (controller receives worker events too)."""
    if _writer is not None:
        _writer.test_started(nodeid)


def pytest_runtest_logfinish(nodeid: str, location: tuple[str, int | None, str]) -> None:
    """Emit ``test_end`` when a test run finishes (controller receives worker events too)."""
    if _writer is not None:
        _writer.test_finished(nodeid)


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    """Close the report at the end of the pytest session."""
    global _writer
    writer = _writer
    _writer = None
    if writer is not None:
        writer.close()
