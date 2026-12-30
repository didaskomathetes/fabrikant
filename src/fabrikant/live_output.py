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


def _mask_pending_prefix(text: str, secrets: list[str]) -> str:
    """Mask a trailing partial secret prefix before the final flush; ordinary text is redacted as usual."""
    hold = _partial_secret_prefix(text, secrets)
    if hold >= _MIN_FLUSH_HOLD:
        return text[: len(text) - hold] + REDACTED
    return text


class LiveOutput:
    """Line-buffered, redaction-safe forwarding of a running command's stdout/stderr to ``emit``.

    ``feed`` may be called from several reader threads (one per stream) and ``flush`` from the waiting
    thread; all calls are serialized. ``stream`` is ``"stdout"`` or ``"stderr"``. Unknown attributes
    are none: callers only need :meth:`feed` and :meth:`flush` (a duck-typed output sink).
    """

    def __init__(self, emit: Callable[[str], object] | None):
        self._emit = emit
        self._lock = threading.RLock()
        self._pending: dict[str, str] = {"stdout": "", "stderr": ""}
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
            # Redact complete values before holding a trailing prefix: a secret's tail can itself
            # be the proper prefix of a secret (e.g. a key ending in ``-----``) and must not be cut.
            buf = _redact_values(self._pending.get(stream, "") + text, secrets)
            hold = _partial_secret_prefix(buf, secrets)
            safe = buf[: len(buf) - hold]
            held = buf[len(buf) - hold :]
            cut = safe.rfind("\n")
            if cut < 0:
                self._pending[stream] = buf
                return
            complete = safe[: cut + 1]
            self._pending[stream] = safe[cut + 1 :] + held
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
            for stream, buf in self._pending.items():
                buf += self._decoders[stream].decode(b"", final=True)
                if not buf:
                    continue
                buf = _mask_pending_prefix(_redact_values(buf, secrets), secrets)
                for line in buf.splitlines() or [buf]:
                    self._emit(line)
                self._pending[stream] = ""
