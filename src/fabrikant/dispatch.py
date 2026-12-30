"""Dispatcher process: claims persisted queued runs from the store and starts them through the launcher.

``fabrikant dispatch`` is the standalone orchestration loop (ADR 0075 stage 3, #165.3): it talks only to the
run store and the configured run launcher (in-process for now), opens no listening socket and serves no HTTP.
Claiming is the existing store transition ``queued → running`` with compare-and-set on the record status
(ADR 0075: "queued records are the queue; claiming is a transition"), combined with the existing run-slot
claim (:func:`fabrikant.runs.claim_run`) and the run liveness lease held by the engine around every run.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from dataclasses import dataclass, field
from typing import Any

from . import config, retry_attempts, runs
from .context import note_origin_for_record
from .engine_worker import _is_trigger_origin, _once_trigger_already_ran, _start_block_reason
from .failures import Failure, classify_exception
from .gitops import LeaseHeldError
from .i18n import t
from .launcher.port import RunHandle, RunLauncher
from .runmodel import RunStatus
from .runrequest import RunRequest, decode_queued_vars
from .runs import RunClaim
from .runs import lease as run_lease
from .runstore import STORE, BaseRunStore, PreconditionError, RunStoreError

_log = logging.getLogger(__name__)


def _default_launcher() -> RunLauncher:
    """The configured launcher singleton (FABRIKANT_LAUNCHER)."""
    from .engine_worker import _get_launcher

    return _get_launcher()


@dataclass
class _Active:
    handle: RunHandle
    claim: RunClaim
    lease: run_lease.RunLease | None = None
    thread: threading.Thread | None = field(default=None)
    cancel_sent: bool = False


class Dispatcher:
    """Claims queued run records and starts them through a :class:`RunLauncher`.

    ``run_once`` drains the currently queued records once; ``run_forever`` polls until :meth:`request_stop`
    (or :meth:`stop`) and waits for the runs it started before releasing their claims. Safe to run several
    dispatchers against one store: the compare-and-set ``queued → running`` transition lets exactly one win.
    """

    def __init__(
        self,
        launcher: RunLauncher | None = None,
        *,
        poll_interval: float | None = None,
        store: BaseRunStore | None = None,
    ):
        self.launcher = launcher if launcher is not None else _default_launcher()
        self.poll_interval = config.configured_dispatch_poll_interval() if poll_interval is None else poll_interval
        if self.poll_interval <= 0:
            raise ValueError(t("config.dispatch_poll_interval_invalid", env="poll_interval", value=self.poll_interval))
        self._store = store
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._active: dict[tuple[str, str], _Active] = {}

    @property
    def store(self) -> BaseRunStore:
        """The run store used for polling and claims."""
        return STORE if self._store is None else self._store

    def request_stop(self) -> None:
        """Ask the loop to stop after the current tick (graceful; waits for started runs in :meth:`stop`)."""
        self._stop.set()

    @staticmethod
    def _is_approved_resume(record: dict[str, Any]) -> bool:
        """Is this an approved run waiting to resume (``needs_approval`` + ``approval_queued``)?"""
        return record.get("status") == RunStatus.NEEDS_APPROVAL.value and bool(record.get("approval_queued"))

    def _request_for(  # nosec B107 # empty default: no lease token, not a password
        self, record: dict[str, Any], claim: RunClaim, lease_token: str = "", *, resume: bool = False
    ) -> RunRequest:
        """Serializable run request built from a claimed queued record (or an approved resume)."""
        variables, operator_note = decode_queued_vars(record.get("queued_vars") or record.get("vars"))
        attempt = record.get("attempt")
        run_id = str(record.get("id") or "")
        return RunRequest(
            project=str(record.get("project") or ""),
            loop=str(record.get("loop") or ""),
            trigger="approve" if resume else str(record.get("trigger") or "manual"),
            run_id=run_id,
            initial_vars=dict(variables),
            attempt=attempt if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt >= 0 else 0,
            retry_of=str(record.get("retry_of") or ""),
            replay_of=str(record.get("replay_of") or ""),
            note=str(record.get("note") or ""),
            operator_note=operator_note,
            note_origin=note_origin_for_record(record),
            actor=record.get("started_by") or None,
            resume_id=run_id if resume else None,
            chain_key=str(record.get("trigger_key") or ""),
            held_scope=claim.scope,
            claim_held=True,
            lease_token=lease_token,
        )

    def _claim_record(self, record: dict[str, Any]) -> dict[str, Any] | None:
        """Atomically move a queued record (or approved resume) to ``running``; None if another claim won."""
        project, run_id = str(record.get("project") or ""), str(record.get("id") or "")
        expected = RunStatus.NEEDS_APPROVAL if self._is_approved_resume(record) else RunStatus.QUEUED
        claimed = dict(record)
        claimed["status"] = RunStatus.RUNNING.value
        if expected is RunStatus.NEEDS_APPROVAL:
            # The queued marker belongs to the claim only; `approved_by` stays as audit.
            claimed.pop("approval_queued", None)
        try:
            return self.store.write(project, run_id, claimed, expect=expected)
        except PreconditionError:
            return None

    def _book_failure(
        self,
        project: str,
        run_id: str,
        error: BaseException | str,
        lease: run_lease.RunLease | None = None,
    ) -> None:
        """Fail a run that never reached its own engine booking (still ``running`` from our claim).

        Only the live owner of the run lease may book the failure: a dispatcher that lost
        ownership (or watched a run another dispatcher now owns) must not abort the winner."""
        if lease is not None and lease.can_book_failure():
            failure = classify_exception(error) if isinstance(error, BaseException) else Failure()
            message = str(error)
            try:
                current = self.store.get_record(run_id, project)
                if current is not None and current.get("status") == RunStatus.RUNNING.value:
                    aborted = self.store.abort(project, run_id, error=message, failure=failure)
                    if current.get("trigger_key"):
                        # Retry attempt that never booked its own end: book the chain like _Attempt._finish_crashed.
                        from . import retry_chains

                        retry_chains.record_run_end(project, aborted)
            except (RunStoreError, OSError) as e:  # best effort: a store failure must not kill the dispatcher
                _log.warning("%s", t("dispatch.book_failure_failed", run_id=run_id, error=e))

    def _watch(self, handle: RunHandle, claim: RunClaim, lease: run_lease.RunLease) -> None:
        """Wait for a dispatched run, book an unbooked failure, and release its slot claim and lease."""
        key = (handle.project, handle.run_id)
        try:
            error: BaseException | None = None
            try:
                outcome = self.launcher.wait(handle)
            except BaseException as e:  # noqa: BLE001 - reported through the store, claim always released
                error = e
            else:
                if outcome is None:
                    error = RuntimeError(t("dispatch.run_outcome_missing", run_id=handle.run_id))
                elif outcome.exception is not None:
                    error = outcome.exception
                elif outcome.status == RunStatus.ERROR.value:
                    raw_error = outcome.record.get("error") if outcome.record is not None else None
                    if raw_error:
                        error = RuntimeError(str(raw_error))
                    else:
                        error = RuntimeError(t("dispatch.run_failed_no_record", run_id=handle.run_id))
            if error is not None:
                self._book_failure(handle.project, handle.run_id, error, lease)
        finally:
            try:
                claim.release()
            finally:
                try:
                    lease.release()
                finally:
                    with self._lock:
                        self._active.pop(key, None)

    def _fail_blocked_record(self, record: dict[str, Any], reason: str, *, trigger_origin: bool) -> None:
        """Book a queued record that may not start at execution time (paused/disabled) as ``error``."""
        project, run_id = str(record.get("project") or ""), str(record.get("id") or "")
        failed = dict(record)
        failed["status"] = RunStatus.ERROR.value
        failed["error"] = reason
        if trigger_origin:
            failed["trigger"] = ""
        failed.update(Failure().fields())
        with contextlib.suppress(PreconditionError):
            self.store.write(project, run_id, failed, expect=RunStatus.QUEUED)

    def _start(self, record: dict[str, Any]) -> bool:
        """Try to claim and start one queued record or approved resume; True if started."""
        project, run_id = str(record.get("project") or ""), str(record.get("id") or "")
        resume = config.execution_is_dispatcher() and self._is_approved_resume(record)
        is_retry = not resume and bool(record.get("trigger_key"))
        if is_retry:
            # Retry attempts are enqueued without code-host calls; refresh their trigger
            # variables here (on the dispatcher, never the server's scheduler/HTTP thread).
            prepared, reason = retry_attempts.prepare_queued_attempt(record)
            if prepared is None:
                if retry_attempts.queued_attempt_deferred(record):
                    if reason:
                        _log.info("%s", t("dispatch.start_blocked", run_id=run_id, reason=reason))
                    return False
                trigger = str(record.get("trigger") or "manual")
                manual_retry = record.get("attempt", 0) == 0 and bool(record.get("retry_of"))
                _log.info("%s", t("dispatch.start_blocked", run_id=run_id, reason=reason))
                self._fail_blocked_record(
                    record,
                    reason or t("engine.trigger_discarded"),
                    trigger_origin=not manual_retry and _is_trigger_origin(trigger),
                )
                return False
            record = prepared
        trigger = "approve" if resume else str(record.get("trigger") or "manual")
        # A manual retry (`retry_now`, attempt 0 with a predecessor) runs with manual priority semantics even
        # though its trigger string names the original trigger event.
        manual_retry = not resume and record.get("attempt", 0) == 0 and bool(record.get("retry_of"))
        trigger_origin = False if resume or manual_retry else _is_trigger_origin(trigger)
        loop = str(record.get("loop") or "")
        blocked = _start_block_reason(project, loop, trigger_origin=trigger_origin)
        if blocked:
            _log.info("%s", t("dispatch.start_blocked", run_id=run_id, reason=blocked))
            if resume:
                # A disabled loop leaves an approved resume waiting (ADR 0019): revoke the queued approval so the
                # run can be approved again after the loop resumes, and do not consume the run.
                with contextlib.suppress(PreconditionError):
                    self.store.revoke_approval(project, run_id)
            else:
                if is_retry:
                    retry_attempts.abort_queued_attempt(record, blocked)
                self._fail_blocked_record(record, blocked, trigger_origin=trigger_origin)
            return False
        claim_vars, _ = decode_queued_vars(record.get("queued_vars") or record.get("vars"))
        variables = claim_vars or None
        claim = runs.claim_run(project, loop, variables, exclude_run_id=run_id if resume else None)
        if claim is None:
            return False
        if trigger_origin and not is_retry and _once_trigger_already_ran(project, loop, trigger):
            claim.release()
            reason = t("engine.trigger_already_ran")
            _log.info("%s", t("dispatch.start_blocked", run_id=run_id, reason=reason))
            self._fail_blocked_record(record, reason, trigger_origin=True)
            return False
        lease: run_lease.RunLease | None = None
        started = False
        try:
            try:
                # The run lease exists before the record says `running`: a starting server
                # then never reaps this run as an orphan while it is alive.
                lease = run_lease.acquire(project, run_id)
            except LeaseHeldError:
                return False
            claimed_record = self._claim_record(record)
            if claimed_record is None:
                return False
            try:
                request = self._request_for(claimed_record, claim, lease.token, resume=resume)
                handle = self.launcher.start(request)
            except Exception as e:  # noqa: BLE001 - one bad run must not stop the dispatcher
                _log.error("%s", t("dispatch.start_failed", run_id=run_id, error=e))
                self._book_failure(project, run_id, e, lease)
                return False
            key = (handle.project, handle.run_id)
            thread = threading.Thread(
                target=self._watch,
                args=(handle, claim, lease),
                daemon=True,
                name=f"fabrikant-dispatch-{handle.run_id}",
            )
            with self._lock:
                self._active[key] = _Active(handle=handle, claim=claim, lease=lease, thread=thread)
            try:
                thread.start()
            except Exception as e:  # noqa: BLE001 - one bad run must not stop the dispatcher
                with self._lock:
                    self._active.pop(key, None)
                _log.error("%s", t("dispatch.start_failed", run_id=run_id, error=e))
                self._book_failure(project, run_id, e, lease)
                return False
            started = True
            return True
        finally:
            if not started:
                try:
                    claim.release()
                finally:
                    if lease is not None:
                        lease.release()

    def _poll_cancel_requests(self) -> None:
        """Forward cancel requests of active runs to the launcher once per run (best effort)."""
        with self._lock:
            pending = [
                ((project, run_id), entry) for (project, run_id), entry in self._active.items() if not entry.cancel_sent
            ]
        for (project, run_id), entry in pending:
            self._forward_cancel(project, run_id, entry)

    def _forward_cancel(self, project: str, run_id: str, entry: _Active) -> bool:
        """Forward one active run's cancel request to the launcher, retrying on the next tick on failure.

        Returns True when the launcher accepted the cancel; False when there was nothing to send or it failed."""
        try:
            record = self.store.get_record(run_id, project)
        except (RunStoreError, OSError) as e:
            _log.warning("%s", t("dispatch.cancel_poll_failed", run_id=run_id, error=e))
            return False
        if (
            record is None
            or str(record.get("status") or "") != RunStatus.RUNNING.value
            or not record.get("cancel_requested_at")
        ):
            return False
        cancel = getattr(self.launcher, "cancel", None)
        if not callable(cancel):
            return False
        with self._lock:
            if entry.cancel_sent:
                return False
            entry.cancel_sent = True
        sent: object = False
        try:
            sent = cancel(entry.handle)
        except Exception as e:  # noqa: BLE001 - one bad cancel must not stop the dispatcher
            with self._lock:
                entry.cancel_sent = False  # retry on the next tick
            _log.warning("%s", t("dispatch.cancel_failed", run_id=run_id, error=e))
        else:
            if not sent:
                with self._lock:
                    entry.cancel_sent = False  # retry on the next tick
        return bool(sent)

    def run_once(self) -> int:
        """Claim and start every queued run that fits the slots; returns how many started."""
        self._poll_cancel_requests()
        started = 0
        records = self.store.load_records(status=RunStatus.QUEUED)
        if config.execution_is_dispatcher():
            # Approved resumes are the dispatcher's queue only in dispatcher mode; in the default
            # inprocess mode the server's own resume worker handles them.
            resumes = [r for r in self.store.load_records(status=RunStatus.NEEDS_APPROVAL) if r.get("approval_queued")]
            records.extend(resumes)
        records.sort(key=lambda r: (str(r.get("started") or ""), str(r.get("id") or "")))
        for record in records:
            if self._stop.is_set():
                break
            if self._start(record):
                started += 1
        return started

    def run_forever(self) -> None:
        """Poll the store forever (until :meth:`request_stop`) and start queued runs; drains on exit."""
        try:
            while not self._stop.is_set():
                try:
                    self.run_once()
                except (RunStoreError, OSError) as e:
                    _log.warning("%s", t("dispatch.tick_failed", error=e))
                self._stop.wait(self.poll_interval)
        finally:
            self.stop()

    def stop(self) -> None:
        """Stop claiming and wait for started runs so their claims are released (idempotent)."""
        self._stop.set()
        while True:
            with self._lock:
                threads = [entry.thread for entry in self._active.values() if entry.thread is not None]
            if not threads:
                break
            for thread in threads:
                thread.join()
