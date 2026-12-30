"""Stream a running command's output into the run log, redacted and safe across chunks.

Shell steps and one-shot CLI agents forward their stdout/stderr while the process runs, through the
ordinary run-log ``emit`` (and therefore through the run-log port, ADR 0083). Output is line-buffered:
complete lines reach the log promptly as one append per chunk, an unfinished line waits for its
newline or for :meth:`LiveOutput.flush` (end, timeout or cancel, ADR 0081).

Redaction is applied before the callback sees a line. In addition, a suffix that is a proper prefix
of a known secret is held back until the next chunk shows whether the secret continues: a secret
split across two reads never reaches the log, not even for a moment. At :meth:`flush` a still
pending secret prefix (of at least :data:`_MIN_FLUSH_HOLD` characters) is masked rather than emitted.
"""

from __future__ import annotations

import codecs
import threading
from collections.abc import Callable

from .secrets import REDACTED, _redact_values, _secrets

#: At flush, shorter prefixes of a secret are ordinary text (a coincidence, not a leaked secret).
_MIN_FLUSH_HOLD = 3


def _partial_secret_prefix(text: str, secrets: list[str]) -> int:
    """Length of the longest suffix of ``text`` that is a proper prefix of a known secret."""
    if not text:
        return 0
    limit = min(len(text), max((len(value) for value in secrets), default=0) - 1)
    for length in range(limit, 0, -1):
        suffix = text[-length:]
        if any(len(value) > length and value.startswith(suffix) for value in secrets):
            return length
    return 0


def _safe_cut(raw: str, secrets: list[str]) -> int:
    """Index up to which ``raw`` can be redacted without cutting a complete or still incomplete secret."""
    cut = len(raw) - _partial_secret_prefix(raw, secrets)
    moved = True
    while moved:
        moved = False
        for value in secrets:
            start = raw.find(value, max(0, cut - len(value) + 1)) if value else -1
            if 0 <= start < cut:  # a complete secret straddles the cut: hold it back as a whole
                cut, moved = start, True
    return cut


def _redact(text: str, secrets: list[str]) -> str:
    """Redact values longest first so a shorter contained secret cannot split a longer one."""
    return _redact_values(text, sorted(secrets, key=len, reverse=True))


class LiveOutput:
    """Line-buffered, redaction-safe forwarding of a running command's stdout/stderr to ``emit``.

    ``feed`` may be called from several reader threads (one per stream) and ``flush`` from the waiting
    thread; all calls are serialized. ``stream`` is ``"stdout"`` or ``"stderr"``. Unknown attributes
    are none: callers only need :meth:`feed` and :meth:`flush` (a duck-typed output sink).
    """

    def __init__(self, emit: Callable[[str], object] | None):
        self._emit = emit
        self._lock = threading.RLock()
        # Per stream: the unfinished line as far as it is redacted, and the raw rest that may still become a secret.
        # Only the rest is looked at again, so a long line without a newline costs no more than any other output.
        self._line: dict[str, list[str]] = {"stdout": [], "stderr": []}
        self._held: dict[str, str] = {"stdout": "", "stderr": ""}
        self._decoders = {
            "stdout": codecs.getincrementaldecoder("utf-8")("replace"),
            "stderr": codecs.getincrementaldecoder("utf-8")("replace"),
        }
        self._closed = False

    def feed(self, stream: str, data: bytes | str) -> None:
        """Consume a chunk of raw output for ``stream`` and emit the safe complete lines."""
        if self._emit is None:
            return
        with self._lock:
            if self._closed:
                return
            text = self._decoders[stream].decode(data) if isinstance(data, bytes) else data
            if not text:
                return
            secrets = _secrets()
            raw = self._held[stream] + text
            cut = _safe_cut(raw, secrets)
            self._held[stream] = raw[cut:]
            lines, newline, rest = _redact(raw[:cut], secrets).rpartition("\n")
            if not newline:
                self._line[stream].append(rest)
                return
            complete = "".join([*self._line[stream], lines, newline])
            self._line[stream] = [rest]
            self._emit("\n".join(complete.splitlines()))

    def flush(self) -> None:
        """Emit whatever is pending (end, timeout, cancel, ADR 0081) and close the sink."""
        if self._emit is None:
            return
        with self._lock:
            if self._closed:
                return
            self._closed = True
            secrets = _secrets()
            for stream, held in self._held.items():
                raw = held + self._decoders[stream].decode(b"", final=True)
                cut = _safe_cut(raw, secrets)
                tail = raw[cut:]
                masked = REDACTED if len(tail) >= _MIN_FLUSH_HOLD else tail
                for line in "".join([*self._line[stream], _redact(raw[:cut], secrets), masked]).splitlines():
                    self._emit(line)
