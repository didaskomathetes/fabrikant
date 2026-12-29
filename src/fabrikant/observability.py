"""One observability pipeline (ADR 0091): structured events, one redaction point, sinks as adapters.

Components emit :class:`Event` values through :meth:`EventPipeline.emit`. The pipeline redacts the
event exactly once — known secret values in the message and every string attribute, and the values
of secret-looking attribute keys — before any sink sees it, then hands it to each registered
:class:`EventSink`. A failing sink never breaks the emitter or the other sinks.

Stage 1 ships one sink, :class:`RunLogSink`, which renders ``log`` events as the existing run-log
text line (``[HH:MM:SS] message``) through the run-log port (ADR 0083), byte-identical to before.
Stage 2: the session log is a sink (:class:`fabrikant.sessionlog.SessionLogSink`) and the run
record's evidence is a ``run.record`` event whose redacted payload :class:`RunRecordSink` writes back
into the stored record (:func:`redact_run_record`); the per-channel record helpers of ``secrets.py``
are retired.
Stage 3: the live sinks and consumers (Prometheus counters, alert tail, live run view, kill-switch)
live in :mod:`fabrikant.observability_live`; process logging (``FABRIKANT_LOG_LEVEL``,
``FABRIKANT_LOG_FORMAT``, JSON on stderr) is configured once by :mod:`fabrikant.logsetup`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from .secrets import _redact, redact_secret_keys

_logger = logging.getLogger(__name__)

#: Event kind of a free-text run-log line (what ``emit(msg)`` produced before ADR 0091).
LOG_KIND = "log"
#: Event kind of a run record's evidence on its way into the store (ADR 0091 stage 2).
RUN_RECORD_KIND = "run.record"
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
    payload (JSON-serializable values). ``state`` carries values a run reads back as they are (run
    and trigger variables): known secret values are redacted there too, but secret-looking *keys* are
    not masked — a masked value would break the resumed or queued run.
    """

    kind: str
    message: str = ""
    level: Level = Level.INFO
    correlation: Correlation = field(default_factory=Correlation)
    attributes: dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    state: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready representation (for structured sinks and process logging). ``state`` is left
        out: its secret-looking keys are not masked (see :class:`Event`), so no sink may serialize it."""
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


def _redact_value(value: Any, redact: Callable[[str], str]) -> Any:
    """Known secret values out of every string of ``value`` (recursively), string dict keys included:
    tool payloads carry arbitrary parsed JSON whose keys can quote a secret."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {redact(k) if isinstance(k, str) else k: _redact_value(v, redact) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_redact_value(v, redact) for v in value]
    return value


def redact_event(event: Event, redact: Callable[[str], str] | None = None) -> Event:
    """The single redaction step of the pipeline: known secret values out of the message and every
    string attribute (recursively), values of secret-looking keys masked; ``state`` gets the value
    redaction only (see :class:`Event`). ``redact`` replaces the value redaction (default: all secret
    sources; process logging passes the store-free :func:`fabrikant.secrets.redact_cached`)."""
    redact = redact or _redact
    attributes = _redact_value(redact_secret_keys(event.attributes), redact)
    state = _redact_value(event.state, redact)
    return replace(event, message=redact(event.message), attributes=attributes, state=state)


@dataclass(frozen=True)
class EvidenceFields:
    """Which fields of one run-record section carry free-text evidence (ADR 0091 stage 2).

    ``texts``: string fields; ``maps``: dicts carried whole (redacted recursively); ``nested``: child
    sections (a dict or a list of dicts) with their own field set; ``bare_text``: a plain string
    section is free text too (a review finding may be a bare string, stored as its ``text``).
    """

    texts: tuple[str, ...] = ()
    maps: tuple[str, ...] = ()
    nested: tuple[tuple[str, EvidenceFields], ...] = ()
    bare_text: bool = False

    def project(self, section: object) -> dict | str | None:
        """The evidence of ``section`` alone (list positions kept); a bare-text section as itself,
        None for any other non-dict section."""
        if self.bare_text and isinstance(section, str):
            return section
        if not isinstance(section, dict):
            return None
        out: dict[str, Any] = {k: section[k] for k in self.texts if isinstance(section.get(k), str)}
        out.update({k: section[k] for k in self.maps if isinstance(section.get(k), dict)})
        for key, fields in self.nested:
            child = section.get(key)
            if isinstance(child, list):
                out[key] = [fields.project(item) for item in child]
            elif isinstance(child, dict):
                out[key] = fields.project(child)
        return out

    def merge(self, section: object, evidence: object) -> None:
        """Write a (redacted) projection of :meth:`project` back into ``section`` in place."""
        if not isinstance(section, dict) or not isinstance(evidence, dict):
            return
        for key in (*self.texts, *self.maps):
            if key in evidence:
                section[key] = evidence[key]
        for key, fields in self.nested:
            child, part = section.get(key), evidence.get(key)
            if isinstance(child, list) and isinstance(part, list):
                for i, (item, item_part) in enumerate(zip(child, part, strict=False)):
                    if fields.bare_text and isinstance(item, str) and isinstance(item_part, str):
                        child[i] = item_part
                    else:
                        fields.merge(item, item_part)
            else:
                fields.merge(child, part)


_REVIEW_EVIDENCE = EvidenceFields(
    texts=("summary",),
    nested=(
        ("findings", EvidenceFields(texts=("text", "suggestion"), bare_text=True)),
        ("acceptance", EvidenceFields(texts=("criterion", "evidence"))),
    ),
)
_STEP_EVIDENCE = EvidenceFields(
    texts=("summary", "output"),
    nested=(("verify", EvidenceFields(texts=("output", "summary"))), ("review", _REVIEW_EVIDENCE)),
)
#: Evidence fields of a run record: free texts of steps (incl. verify checks and reviews), the run's
#: error/note and cleanup errors (exception and path messages), and the approval context. Ids,
#: statuses and timestamps are structure, not evidence.
RUN_RECORD_EVIDENCE = EvidenceFields(
    texts=("error", "note", "worktree_cleanup_error", "scratch_cleanup_error", "state_merge_error"),
    maps=("approval",),
    nested=(("steps", _STEP_EVIDENCE),),
)
#: Run-record variables the run reads back (resume, claim, queued start): the event's ``state``.
RUN_RECORD_STATE = ("vars", "queued_vars")


def run_record_event(record: dict) -> Event:
    """The ``run.record`` event of ``record``: its evidence as attributes, its variables as state."""
    state = {k: record[k] for k in RUN_RECORD_STATE if isinstance(record.get(k), dict)}
    correlation = Correlation(project=str(record.get("project") or ""), run_id=str(record.get("id") or ""))
    evidence = RUN_RECORD_EVIDENCE.project(record)
    return Event(
        kind=RUN_RECORD_KIND,
        correlation=correlation,
        attributes=evidence if isinstance(evidence, dict) else {},
        state=state,
    )


class RunRecordSink:
    """Run-record adapter (ADR 0091 stage 2): writes the redacted evidence and state of a
    ``run.record`` event back into the record about to be stored; other kinds are ignored."""

    def __init__(self, record: dict):
        self.record = record

    def handle(self, event: Event) -> None:
        """Merge the event's evidence and state into the record in place."""
        if event.kind != RUN_RECORD_KIND:
            return
        RUN_RECORD_EVIDENCE.merge(self.record, event.attributes)
        self.record.update(event.state)


def redact_run_record(record: dict) -> dict:
    """Redact ``record`` in place before it is stored (it is UI-readable via ``/api/run/{id}``) and
    return it: its ``run.record`` event goes through the emit redaction (:func:`redact_event`) into a
    :class:`RunRecordSink`. Called directly, not through :class:`EventPipeline`, so a failure is not
    swallowed: an unredacted record must never be stored."""
    RunRecordSink(record).handle(redact_event(run_record_event(record)))
    return record


def mask_run_state(record: dict) -> dict:
    """A copy of ``record`` for display, the values of secret-looking keys in its variables masked.
    The store keeps them (the run reads them back), so the API masks them on read."""
    masked = {k: redact_secret_keys(record[k]) for k in RUN_RECORD_STATE if isinstance(record.get(k), dict)}
    return {**record, **masked}


class EventSink(Protocol):
    """An adapter that receives already-redacted events (run log, session log, metrics, …)."""

    def handle(self, event: Event) -> None:
        """Consume one redacted event; may raise — the pipeline isolates sink failures."""
        ...  # pragma: no cover - protocol


class EventPipeline:
    """Fan-out of redacted events to sinks. ``emit`` never raises because of a sink.

    ``redact`` replaces the value redaction of :func:`redact_event` (the process-log bridge passes the
    store-free :func:`fabrikant.secrets.redact_cached`)."""

    def __init__(self, sinks: Iterable[EventSink] = (), redact: Callable[[str], str] | None = None):
        self._sinks: list[EventSink] = list(sinks)
        self._redact = redact

    def add_sink(self, sink: EventSink) -> None:
        """Register another sink; it sees every event emitted from now on."""
        self._sinks.append(sink)

    def remove_sink(self, sink: EventSink) -> None:
        """Unregister a sink added with :meth:`add_sink`; no-op when it is not registered."""
        self._sinks = [registered for registered in self._sinks if registered is not sink]

    def emit(self, event: Event) -> Event:
        """Redact ``event`` once and deliver it to every sink; returns the redacted event."""
        redacted = redact_event(event, self._redact)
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
