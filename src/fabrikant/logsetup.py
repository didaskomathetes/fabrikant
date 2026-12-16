"""Process logging, configured once at the composition root (ADR 0091 decision 6, #18).

``FABRIKANT_LOG_LEVEL`` sets the root level (default ``INFO``), ``FABRIKANT_LOG_FORMAT`` the format:
``json`` (default; one :meth:`fabrikant.observability.Event.to_dict` object per line on stderr, for
cluster log collectors) or ``text`` (human-readable). Records pass the pipeline's redaction
(:func:`fabrikant.observability.redact_event`) with the store-free secret set
(:func:`fabrikant.secrets.redact_cached`): formatting a record must never do database I/O, since a
store logs while it opens or migrates and a lookup there would re-enter it.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TextIO

from .config import LOG_FORMAT_ENV, LOG_LEVEL_ENV
from .observability import Event, Level, redact_event
from .secrets import redact_cached

FORMAT_JSON = "json"
FORMAT_TEXT = "text"
DEFAULT_LEVEL = "INFO"
TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
#: Event kind of a stdlib log record rendered through the pipeline's event model.
PROCESS_LOG_KIND = "process.log"
#: Marker attribute on the handler installed here (idempotent re-configuration).
_HANDLER_MARK = "_fabrikant_handler"

_LEVELS = {
    logging.DEBUG: Level.DEBUG,
    logging.INFO: Level.INFO,
    logging.WARNING: Level.WARNING,
}


def _event_level(levelno: int) -> Level:
    """The event level of a stdlib level number (ERROR and above → ``error``)."""
    if levelno >= logging.ERROR:
        return Level.ERROR
    return _LEVELS.get(levelno, Level.DEBUG if levelno < logging.INFO else Level.INFO)


def record_event(record: logging.LogRecord) -> Event:
    """A stdlib log record as a redacted ``process.log`` event (logger name and exception text as
    attributes)."""
    attributes: dict[str, str] = {"logger": record.name}
    if record.exc_info:
        attributes["exc"] = logging.Formatter().formatException(record.exc_info)
    return redact_event(
        Event(
            kind=PROCESS_LOG_KIND,
            message=record.getMessage(),
            level=_event_level(record.levelno),
            attributes=attributes,
            timestamp=datetime.fromtimestamp(record.created, UTC),
        ),
        redact_cached,
    )


class JsonFormatter(logging.Formatter):
    """Formats a record as one JSON line (the event model's ``to_dict``)."""

    def format(self, record: logging.LogRecord) -> str:
        """The redacted record as a JSON object."""
        return json.dumps(record_event(record).to_dict(), ensure_ascii=False, default=str)


class RedactingTextFormatter(logging.Formatter):
    """The plain text format, with known secret values redacted."""

    def format(self, record: logging.LogRecord) -> str:
        """The record in :data:`TEXT_FORMAT`, secret values redacted."""
        return redact_cached(super().format(record))


class _StderrHandler(logging.StreamHandler):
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


def configure_logging(env: Mapping[str, str] | None = None, stream: TextIO | None = None) -> logging.Handler:
    """Install the process log handler on the root logger (once; a repeated call replaces it).

    An unknown level or format falls back to the default instead of failing startup.
    """
    env = os.environ if env is None else env
    level_name = env.get(LOG_LEVEL_ENV, DEFAULT_LEVEL).strip().upper() or DEFAULT_LEVEL
    level = logging.getLevelNamesMapping().get(level_name, logging.INFO)
    fmt = env.get(LOG_FORMAT_ENV, FORMAT_JSON).strip().lower()
    handler = logging.StreamHandler(stream) if stream is not None else _StderrHandler()
    handler.setFormatter(RedactingTextFormatter(TEXT_FORMAT) if fmt == FORMAT_TEXT else JsonFormatter())
    setattr(handler, _HANDLER_MARK, True)
    root = logging.getLogger()
    for old in [h for h in root.handlers if getattr(h, _HANDLER_MARK, False)]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)
    return handler
