"""Producer side of result delivery: publish a running run's record, log, session log and files.

Everything is scrubbed here (:func:`fabrikant.secrets.scrub`), before it leaves the run pod.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import config, sandbox, sessionlog
from ..runstore import STORE, RunStoreError
from ..secrets import scrub, scrub_text
from .delivery import MAX_PART_BYTES, FileChunk, PartKind, ResultSink

# Payload of log, session and file parts.
CHUNK_BYTES = 128 * 1024
# A record above the part limit loses the longest step outputs, down to this many characters each.
TRIMMED_OUTPUT_CHARS = 4000
RESULT_REF_PREFIX = "refs/fabrikant/runs/"
# Files of the run directory that travel as their own kind, or not at all.
_NOT_RUN_FILES = (".json", ".log", ".lock", ".tmp")
MAX_RUN_FILE_BYTES = 64 * 1024 * 1024


class RunPublisher:
    """Publishes what has changed since the previous call. Not thread-safe: one caller at a time."""

    def __init__(self, sink: ResultSink, project: str, run_id: str):
        self.sink = sink
        self.project = project
        self.run_id = run_id
        self._record = ""
        self._log_read = 0  # bytes of the local log consumed
        self._log_sent = 0  # bytes of the scrubbed log published
        self._events = 0
        self._checkpoints: set[int] = set()

    @property
    def run_dir(self) -> Path:
        return config.RUNS_DIR / self.project

    def publish(self, *, final: bool = False) -> None:
        """One round: log, session log, record. ``final`` also sends an unterminated last log line."""
        self._publish_log(final)
        self._publish_session()
        self._publish_record()

    def _publish_record(self) -> None:
        try:
            record = STORE.get_record(self.run_id, self.project)
        except RunStoreError:
            return
        if record is None:
            return
        data = _record_json(scrub(record))
        if data != self._record:
            self.sink.publish(PartKind.RECORD, data.encode())
            self._record = data

    def _publish_log(self, final: bool) -> None:
        path = self.run_dir / f"{self.run_id}.log"
        if not path.is_file():
            return
        with path.open("rb") as f:
            f.seek(self._log_read)
            new = f.read()
        if not final:
            new = new[: new.rfind(b"\n") + 1]  # whole lines: a secret is never split across parts
        self._log_read += len(new)
        for text in _split_lines(scrub_text(new.decode(errors="replace")), CHUNK_BYTES):
            part = {"offset": self._log_sent, "text": text}
            self.sink.publish(PartKind.LOG, json.dumps(part, ensure_ascii=False).encode())
            self._log_sent += len(text.encode())

    def _publish_session(self) -> None:
        dump = sessionlog.session_log_dump(self.run_id)
        events = [_scrubbed_entry(e) for e in dump["events"] if e["seq"] > self._events]
        checkpoints = [_scrubbed_entry(c) for c in dump["checkpoints"] if c["step_idx"] not in self._checkpoints]
        for kind, entries in (("events", events), ("checkpoints", checkpoints)):
            for batch in _batches(entries, CHUNK_BYTES):
                self.sink.publish(PartKind.SESSION, json.dumps({kind: batch}, ensure_ascii=False).encode())
        self._events = max([self._events, *(e["seq"] for e in events)])
        self._checkpoints.update(c["step_idx"] for c in checkpoints)

    def publish_file(self, name: str, data: bytes) -> None:
        """Publish a run file (stored next to the run record on the server)."""
        for offset in range(0, max(len(data), 1), CHUNK_BYTES):
            chunk = FileChunk(name, offset, data[offset : offset + CHUNK_BYTES])
            self.sink.publish(PartKind.FILE, chunk.encode())

    def publish_run_files(self, warn: Callable[[str], None]) -> None:
        """Files the steps left in the run directory (e.g. rendered prompts), scrubbed."""
        for path in sorted(self.run_dir.glob(f"{self.run_id}*")):
            if not path.is_file() or path.suffix in _NOT_RUN_FILES:
                continue
            if path.stat().st_size > MAX_RUN_FILE_BYTES:
                warn(f"⚠ run file {path.name} is too large to deliver")
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                warn(f"⚠ run file {path.name} is not text and cannot be checked for secrets: not delivered")
                continue
            self.publish_file(path.name, scrub_text(text).encode())


def _record_json(record: dict[str, Any]) -> str:
    """JSON of a record that fits into one part: too large, step outputs keep only their end."""
    data = json.dumps(record, ensure_ascii=False)
    if len(data.encode()) <= MAX_PART_BYTES:
        return data
    for step in record.get("steps", []):
        if len(step.get("output") or "") > TRIMMED_OUTPUT_CHARS:
            step["output"] = "[...]\n" + step["output"][-TRIMMED_OUTPUT_CHARS:]
    return json.dumps(record, ensure_ascii=False)


def _split_lines(text: str, limit: int) -> list[str]:
    """``text`` in pieces of at most ``limit`` characters, cut after newlines where possible."""
    pieces = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit) + 1 or limit
        pieces.append(text[:cut])
        text = text[cut:]
    return [*pieces, text] if text else pieces


def _scrubbed_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """A session-log row with its JSON ``data`` scrubbed value by value (stays valid JSON)."""
    try:
        data = json.dumps(scrub(json.loads(entry.get("data") or "{}")), ensure_ascii=False)
    except ValueError:
        data = "{}"
    if len(data.encode()) > CHUNK_BYTES:
        data = json.dumps({"truncated": True, "text": data[: CHUNK_BYTES // 4]}, ensure_ascii=False)
    return {**scrub(entry), "data": data}


def _batches(entries: list[dict], limit: int) -> list[list[dict]]:
    batches: list[list[dict]] = []
    size = 0
    for entry in entries:
        length = len(json.dumps(entry, ensure_ascii=False).encode())
        if not batches or size + length > limit:
            batches.append([])
            size = 0
        batches[-1].append(entry)
        size += length
    return batches


def result_bundle(workdir: Path, base: str, run_id: str, warn: Callable[[str], None]) -> bytes | None:
    """Code result of the run: a git bundle of ``base..<worktree state>`` under ``refs/fabrikant/runs/<id>``.

    None if nothing changed, or if the commits contain a secret: a bundle cannot be redacted."""

    def git(*args: str) -> str:
        p = subprocess.run(["git", "-C", str(top), *args], capture_output=True, check=False)
        if p.returncode != 0:
            raise sandbox.SandboxError(f"git {args[0]} failed: {p.stderr.decode(errors='replace').strip()}")
        return p.stdout.decode(errors="replace").strip()

    top = workdir  # may be a subdirectory (`repo.subpath`): continue from the worktree root
    top = Path(git("rev-parse", "--show-toplevel"))
    ref = f"{RESULT_REF_PREFIX}{run_id}"
    with tempfile.TemporaryDirectory(prefix="fabrikant-result-") as tmp:
        result = sandbox.snapshot_worktree(str(top), Path(tmp))
        if result == base or not git("rev-list", f"{base}..{result}"):
            return None
        # Every commit message and every line a patch adds (binary files as text). Deleted lines are not
        # scanned: they are already in `base`, and a secret added and removed again is in an earlier patch.
        messages = git("log", "--format=%B", f"{base}..{result}")
        patches = git("log", "-p", "-m", "--text", "--format=", f"{base}..{result}")
        history = messages + "\n" + "\n".join(line for line in patches.splitlines() if not line.startswith("-"))
        if scrub_text(history) != history:
            warn("⚠ code result not delivered: the commits contain a secret or something that looks like one")
            return None
        git("update-ref", ref, result)
        bundle = Path(tmp) / "result.bundle"
        git("bundle", "create", "-q", str(bundle), ref, f"^{base}")
        return bundle.read_bytes()
