"""Process logging, configured once at the composition root (ADR 0091 decision 6, #18).

``FABRIKANT_LOG_LEVEL`` sets the root level (server/MCP default ``INFO``, one-shot CLI commands
default ``WARNING``), ``FABRIKANT_LOG_FORMAT`` the format:
``json`` (default; one :meth:`fabrikant.observability.Event.to_dict` object per line on stderr, for
cluster log collectors) or ``text`` (human-readable). Records pass the pipeline's redaction
(:func:`fabrikant.observability.redact_event`) with the store-free secret set
(:func:`fabrikant.secrets.redact_cached`): formatting a record must never do database I/O, since a
store logs while it opens or migrates and a lookup there would re-enter it.

Warning and error records are also bridged into the event stream (:class:`PipelineBridgeHandler` →
:data:`fabrikant.observability_live.PROCESS_PIPELINE`): they reach the alert tail and the event
counters like any pipeline event.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TextIO

from .config import LOG_FORMAT_ENV, LOG_LEVEL_ENV
from .observability import Event, EventPipeline, Level, redact_event
from .observability_live import PROCESS_PIPELINE
from .secrets import redact_cached

FORMAT_JSON = "json"
FORMAT_TEXT = "text"
DEFAULT_LEVEL = "INFO"
#: One-shot CLI commands stay quiet like before unless ``FABRIKANT_LOG_LEVEL`` says otherwise.
CLI_DEFAULT_LEVEL = "WARNING"
TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
#: Event kind of a stdlib log record rendered through the pipeline's event model.
PROCESS_LOG_KIND = "process.log"
#: Fixed diagnostic on a bridge failure: the raw record must never reach stderr (it may hold secrets).
BRIDGE_ERROR_DIAGNOSTIC = "fabrikant: process-log pipeline failed; record dropped"
#: Fixed diagnostic on a stream-handler failure: never print the raw record (it may hold secrets).
STREAM_ERROR_DIAGNOSTIC = "fabrikant: process-log write failed; record dropped"
#: Marker attribute on the handler installed here (idempotent re-configuration).
_HANDLER_MARK = "_fabrikant_handler"


def _event_level(levelno: int) -> Level:
    """The event level of a stdlib level number (ranges: ERROR and above → ``error``, WARNING–ERROR-1
    → ``warning``, INFO–WARNING-1 → ``info``, below → ``debug``)."""
    if levelno >= logging.ERROR:
        return Level.ERROR
    if levelno >= logging.WARNING:
        return Level.WARNING
    if levelno >= logging.INFO:
        return Level.INFO
    return Level.DEBUG


def _raw_event(record: logging.LogRecord) -> Event:
    """A stdlib log record as an (unredacted) ``process.log`` event."""
    attributes: dict[str, str] = {"logger": record.name}
    if record.exc_info:
        attributes["exc"] = logging.Formatter().formatException(record.exc_info)
    return Event(
        kind=PROCESS_LOG_KIND,
        message=record.getMessage(),
        level=_event_level(record.levelno),
        attributes=attributes,
        timestamp=datetime.fromtimestamp(record.created, UTC),
    )


def record_event(record: logging.LogRecord) -> Event:
    """A stdlib log record as a redacted ``process.log`` event (logger name and exception text as
    attributes)."""
    return redact_event(_raw_event(record), redact_cached)


class PipelineBridgeHandler(logging.Handler):
    """Emits warning/error records of ``fabrikant`` loggers into an event pipeline (the alert tail of the
    running process). Other libraries' records are ignored, so their errors cannot drive the alert tail or
    the kill-switch.

    Re-entry is dropped: a sink failure is itself logged as a warning, which must not loop back."""

    def __init__(self, pipeline: EventPipeline | None = None, level: int = logging.WARNING):
        super().__init__(level)
        self._pipeline = PROCESS_PIPELINE if pipeline is None else pipeline
        self._local = threading.local()

    def emit(self, record: logging.LogRecord) -> None:
        """Forward the record as a ``process.log`` event (the pipeline redacts it, store-free)."""
        if record.name != "fabrikant" and not record.name.startswith("fabrikant."):
            return
        if getattr(self._local, "active", False):
            return
        self._local.active = True
        try:
            self._pipeline.emit(_raw_event(record))
        except Exception:  # noqa: BLE001 - logging must never raise into the caller
            self.handleError(record)
        finally:
            self._local.active = False

    def handleError(self, record: logging.LogRecord) -> None:
        """Report a pipeline failure with a fixed diagnostic, never the raw (possibly secret) record."""
        sys.stderr.write(BRIDGE_ERROR_DIAGNOSTIC + "\n")


class JsonFormatter(logging.Formatter):
    """Formats a record as one JSON line (the event model's ``to_dict``)."""

    def format(self, record: logging.LogRecord) -> str:
        """The redacted record as a JSON object."""
        return json.dumps(record_event(record).to_dict(), ensure_ascii=False, default=str)


class RedactingTextFormatter(logging.Formatter):
    """The plain text format, with known secret values and token shapes redacted."""

    def format(self, record: logging.LogRecord) -> str:
        """The record in :data:`TEXT_FORMAT`, secret values and token shapes redacted."""
        return redact_cached(super().format(record))


class _SafeStreamHandler(logging.StreamHandler):
    """Stream handler whose failure path never falls back to :meth:`logging.Handler.handleError`.

    The stdlib implementation dumps ``record.msg`` and ``record.args`` raw to stderr, bypassing the
    redacting formatter; this handler emits a fixed diagnostic instead."""

    def handleError(self, record: logging.LogRecord) -> None:
        """Report a formatting/write failure with a fixed diagnostic, never the raw (possibly secret) record."""
        sys.stderr.write(STREAM_ERROR_DIAGNOSTIC + "\n")


class _StderrHandler(_SafeStreamHandler):
    """Writes to whatever ``sys.stderr`` is at emit time (it may be swapped after configuration)."""

    def __init__(self) -> None:
        super().__init__(sys.stderr)

    @property
    def stream(self) -> TextIO:  # type: ignore[override]
        """The current ``sys.stderr``."""
        return sys.stderr

    @stream.setter
    def stream(self, _value: TextIO) -> None:
        """Ignored: the handler always follows ``sys.stderr``."""


def configure_logging(
    env: Mapping[str, str] | None = None,
    stream: TextIO | None = None,
    *,
    default_level: str = DEFAULT_LEVEL,
) -> logging.Handler:
    """Install the process log handler and the alert-tail bridge on the root logger (once; a repeated
    call replaces them). Returns the log handler.

    ``default_level`` applies only when ``FABRIKANT_LOG_LEVEL`` is unset or empty. An unknown level or
    format falls back to the default instead of failing startup.
    """
    env = os.environ if env is None else env
    level_name = env.get(LOG_LEVEL_ENV, default_level).strip().upper() or default_level
    levels = logging.getLevelNamesMapping()
    level = levels.get(level_name, levels.get(default_level.strip().upper(), logging.INFO))
    fmt = env.get(LOG_FORMAT_ENV, FORMAT_JSON).strip().lower()
    handler = _SafeStreamHandler(stream) if stream is not None else _StderrHandler()
    handler.setFormatter(RedactingTextFormatter(TEXT_FORMAT) if fmt == FORMAT_TEXT else JsonFormatter())
    bridge = PipelineBridgeHandler()
    root = logging.getLogger()
    for old in [h for h in root.handlers if getattr(h, _HANDLER_MARK, False)]:
        root.removeHandler(old)
    for new in (handler, bridge):
        setattr(new, _HANDLER_MARK, True)
        root.addHandler(new)
    root.setLevel(level)
    return handler
