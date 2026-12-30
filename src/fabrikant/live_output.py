"""Stream a running command's output into the run log, redacted and safe across chunks.

Shell steps and one-shot CLI agents forward their stdout/stderr while the process runs, through the
ordinary run-log ``emit`` (and therefore through the run-log port, ADR 0083). Output is line-buffered:
complete lines reach the log promptly, an unfinished line waits for its newline or for
:meth:`LiveOutput.flush` (end, timeout or cancel, ADR 0081).

Redaction is applied before the callback sees a line. In addition, a suffix that is a proper prefix
of a known secret is held back until the next chunk shows whether the secret continues: a secret
split across two reads never reaches the log, not even for a moment. At :meth:`flush` a still
pending secret prefix is masked rather than emitted.
"""

from __future__ import annotations

import codecs
import threading
from collections.abc import Callable

from .secrets import REDACTED, _redact, _secrets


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
    if hold:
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
            buf = self._pending.get(stream, "") + text
            secrets = _secrets()
            hold = _partial_secret_prefix(buf, secrets)
            safe = buf[: len(buf) - hold]
            held = buf[len(buf) - hold :]
            cut = safe.rfind("\n")
            if cut < 0:
                self._pending[stream] = safe + held
                return
            complete = _redact(safe[: cut + 1])
            self._pending[stream] = safe[cut + 1 :] + held
            for line in complete.splitlines():
                self._emit(line)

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
                buf = _redact(_mask_pending_prefix(buf, secrets))
                for line in buf.splitlines() or [buf]:
                    self._emit(line)
                self._pending[stream] = ""
