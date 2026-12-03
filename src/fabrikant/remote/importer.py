"""Consumer side of result delivery: apply a remote run's parts to the server's run store.

The import is idempotent and keeps no state of its own, so a restarted server can fetch the parts
again from the start: the record is replaced as a whole, log and files are written at the offsets
the parts name, session events are skipped up to the highest stored sequence, and a run that has
already ended is left alone.

The content comes from a pod that executed repository code, so it is treated as untrusted: identity
fields stay the server's, only known record fields are taken over, file names are restricted to the
run's own, and the total size is bounded.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import config, sessionlog
from ..failures import Failure
from ..i18n import t
from ..launcher.request import RunRequest
from ..runmodel import FAILED_RUN_STATUSES, FailureKind, RunStatus
from ..runs import CLAIM_KEY_VAR, dedupe_key, runs_dir_for
from ..runstore import STORE, PreconditionError, RunStoreError
from ..secrets import _redact
from .delivery import DeliveryError, FileChunk, Part, PartKind
from .publisher import RESULT_REF_PREFIX

# Record fields a run produces; everything else (identity, audit) is the server's.
_RESULT_FIELDS = (
    "steps",
    "vars",
    "error",
    "failure_kind",
    "retry_after",
    "scratch_cleanup_error",
    "state_merge_error",
    "worktree_cleanup_error",
    # A parked run (ADR 0073 §6): the pod's human_gate delivers the pause state.
    "waiting_step",
    "approval",
    # A resumed run (ADR 0073 §6): the pod's record carries the resume marker.
    "resumed",
)
_FINAL_STATUSES = (RunStatus.PASS.value, RunStatus.FAIL.value, RunStatus.ERROR.value)
DEFAULT_MAX_BYTES = 1024 * 1024 * 1024
GIT_BUNDLE_ARTIFACT = "git-bundle"
RUN_FILE_ARTIFACT = "run-file"


class RunImporter:
    """Import of one run. Call :meth:`open` first, then :meth:`apply` per part, then :meth:`finish` or :meth:`fail`."""

    def __init__(self, request: RunRequest, spec_hash: str, trigger_key: str, max_bytes: int = DEFAULT_MAX_BYTES):
        self.request = request
        self.spec_hash = spec_hash
        self.trigger_key = trigger_key
        self.max_bytes = max_bytes
        self.record: dict[str, Any] = {}
        self.ended = False  # the stored run has a final status: nothing more is imported
        self.ended_externally = False  # someone else ended it while it was being imported
        self._result: dict[str, Any] = {}
        self._status = ""
        self._files: set[str] = set()
        self._bytes = 0
        # Resume dispatch (ADR 0073 §6): the stored record is `needs_approval` and the pod's
        # first record part flips it to `running` — a compare-and-set, so a concurrent
        # reject wins and exactly one resume starts.
        self._expect = (
            RunStatus.RUNNING if not (request.resume_id and request.resume_bundle) else RunStatus.NEEDS_APPROVAL
        )
        self._log = sessionlog.SessionLog(request.run_id, request.project, request.loop, request.trigger, spec_hash)

    @property
    def log_path(self) -> Path:
        return runs_dir_for(self.request.project) / f"{self.request.run_id}.log"

    def open(self) -> dict:
        """The server's record of the run: kept if it is already running, otherwise created."""
        r = self.request
        stored = STORE.get_record(r.run_id, r.project)
        if stored and (stored.get("status") == RunStatus.RUNNING or self._expect is RunStatus.NEEDS_APPROVAL):
            # Running: an import that continues. needs_approval (resume dispatch, ADR 0073 §6):
            # the pod flips it to running with its first record part.
            self.record = stored
        elif stored and stored.get("status") != RunStatus.QUEUED:
            self.record, self.ended = stored, True
            return self.record
        else:
            self.record = {
                "id": r.run_id,
                "project": r.project,
                "loop": r.loop,
                "trigger": r.trigger,
                "note": r.note,
                "spec_hash": self.spec_hash,
                "started": config.utcnow().isoformat(),
                "status": RunStatus.RUNNING.value,
                "steps": [],
                "vars": {CLAIM_KEY_VAR: dedupe_key(r.initial_vars)},
                "started_by": r.actor,
                "approved_by": None,
                "rejected_by": None,
                "attempt": r.attempt,
                "retry_of": r.retry_of,
                "replay_of": r.replay_of,
                "trigger_key": r.chain_key or self.trigger_key,
            }
            STORE.write(r.project, r.run_id, self.record, allow_missing=True)
        self._log.ensure_session()
        return self.record

    # ------------------------------------------------------------ parts
    def apply(self, part: Part) -> None:
        """Import one part; :class:`DeliveryError` if it is malformed or the run delivers too much."""
        if self.ended:
            return
        self._bytes += len(part.data)
        if self._bytes > self.max_bytes:
            raise DeliveryError(t("remote.importer.too_large", limit=self.max_bytes))
        if part.kind is PartKind.FILE:
            self._apply_file(FileChunk.decode(part.data))
            return
        try:
            data = json.loads(part.data)
            if part.kind is PartKind.RECORD:
                self._apply_record(data)
            elif part.kind is PartKind.LOG:
                self._write_at(self.log_path, int(data["offset"]), str(data["text"]).encode())
            else:
                self._apply_session(data)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise DeliveryError(f"invalid {part.kind} part: {e}") from e

    def _apply_record(self, data: Mapping[str, Any]) -> None:
        self._status = str(data.get("status") or "")
        self._result = {k: data[k] for k in _RESULT_FIELDS if k in data}
        self._store(self._merged(RunStatus.RUNNING.value))

    def _merged(self, status: str) -> dict:
        claim = (self.record.get("vars") or {}).get(CLAIM_KEY_VAR, "")
        merged = {**self.record, **self._result, "status": status}
        if status not in FAILED_RUN_STATUSES:  # only failed runs carry a class (ADR 0035)
            for key in ("failure_kind", "retry_after"):
                merged.pop(key, None)
        merged["vars"] = {**(self._result.get("vars") or {}), CLAIM_KEY_VAR: claim}
        return merged

    def _store(self, record: dict) -> None:
        expect, self._expect = self._expect, None  # only the first write is a compare-and-set
        try:
            STORE.write(self.request.project, self.request.run_id, record, expect=expect)
        except PreconditionError:  # ended from outside (stale reaper): that record applies
            self.ended = self.ended_externally = True
            self.record = STORE.get_record(self.request.run_id, self.request.project) or self.record
            return
        except RunStoreError as e:
            raise DeliveryError(f"the run record cannot be stored: {e}") from e
        self.record = record

    def _apply_session(self, data: Mapping[str, Any]) -> None:
        last = self._log.last_seq()
        for e in data.get("events", []):
            if int(e["seq"]) > last:
                self._log.import_event(
                    int(e["seq"]),
                    str(e["ts"]),
                    str(e["kind"]),
                    str(e.get("step_name", "")),
                    str(e.get("step_type", "")),
                    str(e.get("status", "")),
                    str(e.get("data", "{}")),
                )
        for c in data.get("checkpoints", []):
            # A second insert for the same step is rejected by the store (append-only).
            self._log.checkpoint(
                int(c["step_idx"]), str(c["step_name"]), str(c["status"]), **json.loads(c.get("data") or "{}")
            )

    def _apply_file(self, chunk: FileChunk) -> None:
        # The rest may come from a step name; anything but separators and control characters.
        pattern = re.escape(self.request.run_id) + r"[^/\\\x00-\x1f\x7f]*"
        if not re.fullmatch(pattern, chunk.name) or Path(chunk.name).suffix in (".json", ".log", ".lock"):
            raise DeliveryError(f"invalid run file name: {chunk.name!r}")
        self._write_at(runs_dir_for(self.request.project) / chunk.name, chunk.offset, chunk.data)
        self._files.add(chunk.name)

    def _write_at(self, path: Path, offset: int, data: bytes) -> None:
        """Replace everything from ``offset`` on with ``data`` (repeating a part changes nothing)."""
        size = path.stat().st_size if path.is_file() else 0
        if not 0 <= offset <= size:
            raise DeliveryError(f"gap in {path.name}: offset {offset}, size {size}")
        with path.open("r+b" if path.is_file() else "wb") as f:
            f.truncate(offset)
            f.seek(offset)
            f.write(data)

    # ------------------------------------------------------------ end of the run
    def finish(self, error: str = "", repo_root: Path | None = None) -> dict:
        """The delivery is complete: register the files and write the final record."""
        if self.ended:
            return self.record
        self._register_files(repo_root)
        if error:
            return self.fail(error, FailureKind.ENVIRONMENT)
        if self._status == RunStatus.NEEDS_APPROVAL:
            return self._park()
        if self._status not in _FINAL_STATUSES:
            return self.fail(t("remote.importer.no_final_status"), FailureKind.UNKNOWN)
        return self._end(self._merged(self._status))

    def _park(self) -> dict:
        """The pod's human_gate parked the run (ADR 0073 §6): store it as `needs_approval`.

        Not a final status: no `finished`, the session log stays open for the resume job.
        The pause state (``waiting_step``, ``approval``, the ``human_gate_passed`` var) comes
        from the pod's record."""
        record = self._merged(RunStatus.NEEDS_APPROVAL.value)
        self._store(record)
        self._log.set_status(RunStatus.NEEDS_APPROVAL.value)
        self.ended = True
        return self.record

    def fail(self, error: str, kind: FailureKind) -> dict:
        """End the run as ``error`` with what has been imported so far."""
        if self.ended:
            return self.record
        record = self._merged(RunStatus.ERROR.value)
        record["error"] = _redact(error)
        record.update(Failure(kind).fields())
        for step in record["steps"]:
            if step.get("status") == "running":
                step.update(status="error", **Failure(kind).fields())
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(f"■ ERROR — {_redact(error)}\n")
        return self._end(record)

    def _end(self, record: dict) -> dict:
        record["finished"] = config.utcnow().isoformat()
        try:
            self._store(record)
        except DeliveryError as e:  # unwritable result: end the run instead of leaving it `running`
            self.record = STORE.abort(
                self.request.project, self.request.run_id, error=str(e), failure=Failure(FailureKind.ENVIRONMENT)
            )
        self.ended = True
        self._log.close_session(self.record["status"])
        return self.record

    def _register_files(self, repo_root: Path | None) -> None:
        directory = runs_dir_for(self.request.project)
        known = {a["path"] for a in sessionlog.session_log_dump(self.request.run_id)["artifacts"]}
        for name in sorted(self._files):
            path = directory / name
            is_bundle = path.suffix == ".bundle"
            if str(path) not in known:
                self._log.artifact("", GIT_BUNDLE_ARTIFACT if is_bundle else RUN_FILE_ARTIFACT, str(path))
            if is_bundle and repo_root is not None:
                fetch_result(repo_root, path, self.request.run_id)


def fetch_result(repo_root: Path, bundle: Path, run_id: str) -> bool:
    """Make the code result available in the server's repository as ``refs/fabrikant/runs/<id>``.

    Only this ref is written (no branch, no worktree). False if the repository refuses the bundle;
    the bundle file stays either way."""
    ref = f"{RESULT_REF_PREFIX}{run_id}"
    p = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "-c",
            "fetch.fsckObjects=true",
            "fetch",
            "-q",
            "--no-tags",
            str(bundle),
            f"+{ref}:{ref}",
        ],
        capture_output=True,
        check=False,
    )
    return p.returncode == 0
