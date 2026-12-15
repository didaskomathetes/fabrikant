"""One observability pipeline (ADR 0091): structured events, one redaction point, sinks as adapters.

Components emit :class:`Event` values through :meth:`EventPipeline.emit`. The pipeline redacts the
event exactly once — known secret values in the message and every string attribute, and the values
of secret-looking attribute keys — before any sink sees it, then hands it to each registered
:class:`EventSink`. A failing sink never breaks the emitter or the other sinks.

Stage 1 ships one sink, :class:`RunLogSink`, which renders ``log`` events as the existing run-log
text line (``[HH:MM:SS] message``) through the run-log port (ADR 0083), byte-identical to before.
Stage 2: the session log is a sink (:class:`fabrikant.sessionlog.SessionLogSink`) and run-record
evidence is redacted by the same string redaction (:func:`redact_run_record`); the per-channel
record helpers of ``secrets.py`` are retired.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from .secrets import _redact, redact_secret_keys

_logger = logging.getLogger(__name__)

#: Event kind of a free-text run-log line (what ``emit(msg)`` produced before ADR 0091).
LOG_KIND = "log"
#: Time format of a rendered run-log line.
RUN_LOG_TIME_FORMAT = "%H:%M:%S"


class Level(StrEnum):
    """Severity of an event (the stdlib/OpenTelemetry level names)."""

    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True)
class Correlation:
    """Who an event belongs to: the same keys on every channel (run, step, session)."""

    project: str = ""
    run_id: str = ""
    step: str = ""
    session: str = ""


@dataclass(frozen=True)
class Event:
    """One structured observability event.

    ``kind`` names the fact (``log`` for a free-text run-log line); ``attributes`` carry its typed
    payload (JSON-serializable values).
    """

    kind: str
    message: str = ""
    level: Level = Level.INFO
    correlation: Correlation = field(default_factory=Correlation)
    attributes: dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready representation (for structured sinks and process logging)."""
        c = self.correlation
        return {
            "ts": self.timestamp.isoformat(),
            "level": self.level.value,
            "kind": self.kind,
            "project": c.project,
            "run_id": c.run_id,
            "step": c.step,
            "session": c.session,
            "message": self.message,
            "attributes": self.attributes,
        }


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return _redact(value)
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_redact_value(v) for v in value]
    return value


def redact_event(event: Event) -> Event:
    """The single redaction step of the pipeline: known secret values out of the message and every
    string attribute (recursively), values of secret-looking keys masked."""
    attributes = _redact_value(redact_secret_keys(event.attributes))
    return replace(event, message=_redact(event.message), attributes=attributes)


@dataclass(frozen=True)
class EvidenceFields:
    """Which fields of one run-record section carry free-text evidence (ADR 0091 stage 2).

    ``texts``: string fields; ``maps``: dicts whose values are redacted (recursively);
    ``nested``: child sections (a dict or a list of dicts) with their own field set.
    """

    texts: tuple[str, ...] = ()
    maps: tuple[str, ...] = ()
    nested: tuple[tuple[str, EvidenceFields], ...] = ()

    def redact(self, section: object) -> None:
        """Redact the evidence fields of ``section`` in place (non-dict sections are left alone)."""
        if not isinstance(section, dict):
            return
        for key in self.texts:
            if isinstance(section.get(key), str):
                section[key] = _redact(section[key])
        for key in self.maps:
            values = section.get(key)
            if isinstance(values, dict):
                section[key] = {k: _redact_value(v) for k, v in values.items()}
        for key, fields in self.nested:
            child = section.get(key)
            for item in child if isinstance(child, list) else [child]:
                fields.redact(item)


_REVIEW_EVIDENCE = EvidenceFields(
    texts=("summary",),
    nested=(
        ("findings", EvidenceFields(texts=("text", "suggestion"))),
        ("acceptance", EvidenceFields(texts=("criterion", "evidence"))),
    ),
)
_STEP_EVIDENCE = EvidenceFields(
    texts=("summary", "output"),
    nested=(("verify", EvidenceFields(texts=("output", "summary"))), ("review", _REVIEW_EVIDENCE)),
)
#: Evidence fields of a run record: free texts of steps (incl. verify checks and reviews), the
#: run's error/note, the approval context and the run/queued variables. Ids, statuses and
#: timestamps are structure, not evidence. Secret-*key* masking is deliberately not applied:
#: ``queued_vars`` are read back to start the run, a masked value would break it.
RUN_RECORD_EVIDENCE = EvidenceFields(
    texts=("error", "note"),
    maps=("approval", "vars", "queued_vars"),
    nested=(("steps", _STEP_EVIDENCE),),
)


def redact_run_record(record: dict) -> dict:
    """Mask known secret values in the evidence fields of ``record`` in place before it is stored
    (the record is UI-readable via ``/api/run/{id}``); returns it. Same string redaction as
    :func:`redact_event`."""
    RUN_RECORD_EVIDENCE.redact(record)
    return record


class EventSink(Protocol):
    """An adapter that receives already-redacted events (run log, session log, metrics, …)."""

    def handle(self, event: Event) -> None:
        """Consume one redacted event; may raise — the pipeline isolates sink failures."""
        ...  # pragma: no cover - protocol


class EventPipeline:
    """Fan-out of redacted events to sinks. ``emit`` never raises because of a sink."""

    def __init__(self, sinks: Iterable[EventSink] = ()):
        self._sinks: list[EventSink] = list(sinks)

    def add_sink(self, sink: EventSink) -> None:
        """Register another sink; it sees every event emitted from now on."""
        self._sinks.append(sink)

    def emit(self, event: Event) -> Event:
        """Redact ``event`` once and deliver it to every sink; returns the redacted event."""
        redacted = redact_event(event)
        for sink in self._sinks:
            try:
                sink.handle(redacted)
            except Exception:  # noqa: BLE001 - one broken sink must not take the run or the other sinks down
                _logger.warning("observability sink %s failed", type(sink).__name__, exc_info=True)
        return redacted


class RunLogSink:
    """Renders ``log`` events as run-log text lines through the run-log port (ADR 0083).

    At the per-run size cap the sink goes quiet for the rest of the run: the run never fails over
    its log, only trailing lines are lost.
    """

    def __init__(self, project: str, run_id: str, store: Any = None):
        self._project = project
        self._run_id = run_id
        self._store = store
        self.full = False

    @staticmethod
    def render(event: Event) -> str:
        """The run-log line of an event (without the trailing newline)."""
        return f"[{event.timestamp.strftime(RUN_LOG_TIME_FORMAT)}] {event.message}"

    def handle(self, event: Event) -> None:
        """Append the rendered line of a ``log`` event; other kinds are not part of the run log."""
        if self.full or event.kind != LOG_KIND:
            return
        from .runlog import RunLogTooLarge, configured_store

        store = self._store if self._store is not None else configured_store()
        try:
            store.append_text(self._project, self._run_id, self.render(event) + "\n")
        except RunLogTooLarge:
            self.full = True


def log_event(message: str, correlation: Correlation, level: Level = Level.INFO, **attributes: Any) -> Event:
    """A free-text run-log line as an event (the ``log`` kind)."""
    return Event(kind=LOG_KIND, message=message, level=level, correlation=correlation, attributes=attributes)
