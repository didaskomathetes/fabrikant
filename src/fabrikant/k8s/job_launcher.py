"""Kubernetes Job run launcher (``FABRIKANT_LAUNCHER=k8s-job``, ADR 0075 stage 3, #651).

Starts one run orchestrator Job per run request (manifest from :func:`fabrikant.k8s.manifests.run_job`)
and watches it through the Kubernetes watch API until it ends. The Job status only says *that* it ended;
the run outcome itself is read from the run store, where the orchestrator books it. Watch expiry, HTTP
410 Gone and a broken connection re-read the Job and resume watching instead of losing the outcome.

``cancel`` records the ADR 0098 cancel request and deletes the Job if it does not end within
:data:`_CANCEL_GRACE_S`; ``adopt`` re-attaches to a running Job of a run by its ``run-id`` label.
A Job that ends without a terminal run record (pod killed, node lost) books its still-running run
as ``interrupted`` (with an ADR 0098 cancel request: ``canceled``) and asks ADR 0036 about a retry.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, TypeAlias

from urllib3.exceptions import HTTPError as Urllib3Error

from .. import cancellation, config, retry_chains, run_lease, sessionlog, spec_env
from ..i18n import t
from ..launcher.port import LauncherStatus, RunHandle, RunOutcome
from ..runmodel import TERMINAL_RUN_STATUS_VALUES, FailureKind, RunStatus
from ..runstore import STORE, RunStoreError
from . import cluster, manifests
from .settings import K8sSettings, run_job_env_names

if TYPE_CHECKING:
    from ..runrequest import RunRequest

log = logging.getLogger(__name__)

_WATCH_BACKOFF_S = 0.5  # initial pause after an empty watch or a failed read/watch
_WATCH_BACKOFF_MAX_S = 30.0  # cap of the exponential backoff
_CANCEL_RECORD_WAIT_S = cancellation.CANCEL_RECORD_WAIT_S
_CANCEL_GRACE_S = 30.0  # wait for the Job to end on its own after a cancel request before deleting it
_JOB_CLEANUP_FAILED = "k8s.launcher.job_cleanup_failed"
_WatchAction: TypeAlias = Literal["done", "timeout", "reconnect", "events", "empty"]


@dataclass
class _WatchPacing:
    """Deadline-aware sleep and exponential reconnect backoff of one ``wait`` call."""

    deadline: float | None
    sleep: Callable[[float], None]
    initial: float
    backoff: float

    def pause(self, delay: float) -> None:
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                return
            delay = min(delay, remaining)
        if delay > 0:
            self.sleep(delay)

    def grow(self) -> None:
        if self.backoff > 0:
            self.backoff = min(self.backoff * 2, _WATCH_BACKOFF_MAX_S)

    def reset(self) -> None:
        self.backoff = self.initial


def _field(obj: Any, name: str) -> Any:
    """Read a field from a Kubernetes model object or a plain duck-typed fake."""
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _metadata(obj: Any) -> Any:
    return _field(obj, "metadata")


def _resource_version(obj: Any) -> str:
    value = _field(_metadata(obj), "resource_version")
    return str(value) if value else ""


def job_ended(job: Any) -> bool:
    """Whether the Job has reached a terminal state (Complete or Failed)."""
    status = _field(job, "status")
    if status is None:
        return False
    if (_field(status, "succeeded") or 0) > 0 or (_field(status, "failed") or 0) > 0:
        return True
    for condition in _field(status, "conditions") or []:
        if _field(condition, "type") in ("Complete", "Failed") and _field(condition, "status") == "True":
            return True
    return False


def _load_record(run_id: str, project: str | None = None) -> dict[str, Any] | None:
    try:
        return STORE.get_record(run_id, project) if project else STORE.get_record(run_id)
    except (RunStoreError, OSError):
        return None


def _terminal_record(run_id: str, project: str) -> dict[str, Any] | None:
    record = _load_record(run_id, project)
    if record is not None and str(record.get("status") or "") in TERMINAL_RUN_STATUS_VALUES:
        return record
    return None


def _record_outcome(record: dict[str, Any]) -> RunOutcome:
    return RunOutcome(
        run_id=str(record.get("id") or ""),
        project=str(record.get("project") or ""),
        status=str(record.get("status") or ""),
        record=record,
    )


@dataclass
class _Job:
    """State of one Job started or adopted by this launcher instance."""

    name: str
    version: str = ""
    finished: threading.Event = field(default_factory=threading.Event)
    cancel_cleanup: bool = False


class K8sJobLauncher:
    """Run launcher that creates a Kubernetes Job per run and watches it to completion.

    ``start`` renders :func:`fabrikant.k8s.manifests.run_job` and creates the Job; ``wait`` watches the
    Job (resuming from the last resourceVersion after expiry/reconnect) and returns the outcome booked
    in the run store. ``cancel`` requests cancellation; ``adopt`` re-attaches by the ``run-id`` label.
    """

    name = "k8s-job"

    def __init__(
        self,
        settings: K8sSettings | None = None,
        cluster_: Any = None,
        *,
        cluster: Any = None,
        api: Any = None,
        sleep: Callable[[float], None] | None = None,
        **_: Any,
    ) -> None:
        self._settings = settings or K8sSettings.from_env()
        self._sleep = sleep or time.sleep
        target = cluster_ if cluster_ is not None else cluster if cluster is not None else api
        if target is None:
            from .runtime import runtime_api

            # The run Jobs are created in their own namespace (the run namespace, where the chart's Role
            # lives), which may differ from the step namespace of the execution pods (ADR 0075 §4).
            target = runtime_api(replace(self._settings, namespace=self._settings.run_jobs_namespace))
        self._cluster = target
        self._active: dict[tuple[str, str], _Job] = {}
        self._runs: dict[str, Callable[[], None]] = {}
        self._runs_guard = threading.Lock()
        self._submit_threads: set[threading.Thread] = set()
        self._active_guard = threading.Lock()
        self._closed = False

    def _check_spec_env(self, request: RunRequest) -> None:
        """Refuse a run Job whose loop references env vars its pod will not receive (before any run work).

        Resumes use the spec snapshot stored at start, not the current spec; the pod's engine checks
        that snapshot at setup."""
        if request.resume_id:
            return
        from ..specs import load_project

        spec = load_project(request.project)
        if not spec or spec.get("_error"):
            return
        missing = spec_env.missing_env_references(spec, run_job_env_names(self._settings), loop_name=request.loop)
        if missing:
            raise spec_env.MissingEnvError(spec_env.missing_env_message(missing))

    def start(self, request: RunRequest) -> RunHandle:
        """Create the run orchestrator Job for ``request`` and return its handle immediately."""
        with self._active_guard:
            if self._closed:
                raise RuntimeError(t("launcher.shut_down"))
        self._check_spec_env(request)
        if request.lease_token:
            # The Job pod is another process: it cannot adopt the dispatcher's in-process lease.
            # Release it now so the orchestrator can acquire its own, and keep the record claim.
            run_lease.release_handoff(request.project, request.run_id, request.lease_token)
            request = replace(request, lease_token="", record_claimed=True)  # nosec B106 - lease handoff, not a secret
        manifest = manifests.run_job(self._settings, request)
        job_name = str(manifest["metadata"]["name"])
        created = self._cluster.create_job(manifest)
        key = (request.project, request.run_id)
        entry = _Job(job_name, _resource_version(created))
        cleanup = False
        with self._active_guard:
            if self._closed:
                cleanup = True
            else:
                self._active[key] = entry
        if cleanup:
            # Shutdown raced the creation: never leave a Job untracked and running.
            delete = getattr(self._cluster, "delete_job", None)
            deleted = False
            if delete is not None:
                try:
                    delete(job_name)
                    deleted = True
                except Exception as e:  # noqa: BLE001 - shutting down; keep the Job tracked instead
                    log.warning("%s", t(_JOB_CLEANUP_FAILED, name=job_name, error=e))
            if not deleted:
                with self._active_guard:
                    self._active[key] = entry
            raise RuntimeError(t("launcher.shut_down"))
        return RunHandle(request.run_id, request.project, self.name)

    def _missing_job_has_outcome(self, handle: RunHandle, owned: bool) -> bool:
        """Whether a gone Job still has an outcome to finish (terminal or active running record)."""
        return _terminal_record(handle.run_id, handle.project) is not None or (
            owned and self._running_record(handle.run_id, handle.project) is not None
        )

    def _watch_once(
        self,
        handle: RunHandle,
        entry: _Job,
        job_name: str,
        key: tuple[str, str],
        version: str,
        deadline: float | None,
    ) -> tuple[RunOutcome | None, str, _WatchAction, bool]:
        """Watch one event stream; returns (outcome, version, action, yielded_any_event).

        ``action`` is ``done``/``timeout`` with an outcome or None, ``reconnect`` on a transport error,
        or ``events``/``empty`` for a normally ended watch; ``ClusterNotFound`` propagates to the caller.
        """
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return None, version, "timeout", False
        yielded = False
        try:
            for event_job in self._cluster.watch_job(
                job_name, version, remaining if remaining is not None else float(cluster.WATCH_WINDOW_S)
            ):
                yielded = True
                version = _resource_version(event_job) or version
                entry.version = version
                if job_ended(event_job):
                    return self._finish(handle, entry, job_name, key), version, "done", yielded
                if deadline is not None and time.monotonic() >= deadline:
                    return None, version, "timeout", yielded
        except (cluster.ClusterUnavailable, Urllib3Error, OSError) as e:
            log.warning("%s", t("k8s.launcher.watch_reconnect", name=job_name, error=e))
            if deadline is not None and time.monotonic() >= deadline:
                return None, version, "timeout", yielded
            return None, version, "reconnect", yielded
        return None, version, "events" if yielded else "empty", yielded

    def wait(self, handle: RunHandle, timeout: float | None = None) -> RunOutcome | None:
        """Watch the Job until it ends and return the run-store outcome; ``None`` when ``timeout`` expires."""
        key = (handle.project, handle.run_id)
        entry: _Job | None = None
        if handle.launcher == self.name:
            with self._active_guard:
                entry = self._active.get(key)
        owned = entry is not None
        if entry is None:
            record = _terminal_record(handle.run_id, handle.project)
            if record is not None:
                return _record_outcome(record)
            entry = _Job(manifests.job_name(handle.run_id))
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        job_name = entry.name
        version = entry.version
        initial = max(0.0, _WATCH_BACKOFF_S)
        pacing = _WatchPacing(deadline=deadline, sleep=self._sleep, initial=initial, backoff=initial)

        while True:
            if deadline is not None and time.monotonic() >= deadline:
                return None
            try:
                job = self._cluster.read_job(job_name)
            except (cluster.ClusterUnavailable, Urllib3Error, OSError):
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                pacing.pause(pacing.backoff)
                pacing.grow()
                continue
            except cluster.ClusterNotFound:
                # The Job is gone (404/deleted); a terminal store record still holds the outcome,
                # and an active Job whose run is still running is booked interrupted/canceled.
                if self._missing_job_has_outcome(handle, owned):
                    return self._finish(handle, entry, job_name, key)
                raise
            if job_ended(job):
                return self._finish(handle, entry, job_name, key)
            version = _resource_version(job) or version
            entry.version = version
            try:
                outcome, version, action, yielded = self._watch_once(handle, entry, job_name, key, version, deadline)
            except cluster.ClusterNotFound:
                if self._missing_job_has_outcome(handle, owned):
                    return self._finish(handle, entry, job_name, key)
                raise
            if outcome is not None:
                return outcome
            if action == "timeout":
                return None
            if action == "reconnect":
                if yielded:
                    pacing.reset()
                pacing.pause(pacing.backoff)
                pacing.grow()
                continue
            pacing.reset()
            if action == "empty":
                pacing.pause(pacing.initial)

    def _running_record(self, run_id: str, project: str) -> dict[str, Any] | None:
        """The stored run record if it exists and is still ``running``."""
        record = _load_record(run_id, project)
        if record is not None and str(record.get("status") or "") == RunStatus.RUNNING.value:
            return record
        return None

    def _book_unbooked(self, handle: RunHandle, current: dict[str, Any], job_name: str) -> dict[str, Any] | None:
        """Book a still-running record whose Job ended without booking (canceled or interrupted)."""
        try:
            if current.get("cancel_requested_at"):
                record = STORE.book_canceled(handle.project, handle.run_id)
            else:
                error = sessionlog.interrupted_error(t("k8s.launcher.job_interrupted", name=job_name), handle.run_id)
                record = STORE.reap(handle.project, handle.run_id, error=error)
        except (RunStoreError, OSError):
            # Another process may have booked it meanwhile; only a terminal record is a usable outcome.
            return _terminal_record(handle.run_id, handle.project)
        run_lease.forget(handle.project, handle.run_id)  # the dead owner's store lease row goes with the run
        if str(record.get("status") or "") in TERMINAL_RUN_STATUS_VALUES:
            try:
                retry_chains.record_run_end(handle.project, record)
            except (RunStoreError, OSError, ValueError) as e:
                log.warning(
                    "%s",
                    t(
                        "retry_chains.fabrikant_retry_chain_run_end",
                        project=handle.project,
                        loop_name=str(record.get("loop") or ""),
                        e=e,
                    ),
                )
        return record

    def _finish(self, handle: RunHandle, entry: _Job, job_name: str, key: tuple[str, str]) -> RunOutcome:
        """Read the booked outcome after the Job ended, booking an unbooked running run first."""
        try:
            record = _terminal_record(handle.run_id, handle.project)
            if record is None:
                current = self._running_record(handle.run_id, handle.project)
                if current is not None:
                    record = self._book_unbooked(handle, current, job_name)
                    if record is not None and str(record.get("status") or "") not in TERMINAL_RUN_STATUS_VALUES:
                        record = None
            if record is not None:
                outcome = _record_outcome(record)
            else:
                outcome = RunOutcome(
                    handle.run_id,
                    handle.project,
                    RunStatus.ERROR.value,
                    {
                        "id": handle.run_id,
                        "project": handle.project,
                        "error": t("k8s.launcher.job_failed", name=job_name),
                        "failure_kind": FailureKind.INTERRUPTED.value,
                    },
                )
        finally:
            entry.finished.set()
            with self._active_guard:
                if self._active.get(key) is entry:
                    self._active.pop(key, None)
        if outcome.status == RunStatus.CANCELED.value:
            self._delete_finished_job(job_name)
        return outcome

    def _delete_finished_job(self, job_name: str) -> None:
        """Delete a finished canceled Job so it does not linger until ``ttlSecondsAfterFinished`` (best effort)."""
        delete = getattr(self._cluster, "delete_job", None)
        if delete is None:
            return
        try:
            delete(job_name)
        except Exception as e:  # noqa: BLE001 - best effort cleanup after a canceled outcome
            log.warning("%s", t(_JOB_CLEANUP_FAILED, name=job_name, error=e))

    def _schedule_cancel_delete(self, handle: RunHandle, entry: _Job, key: tuple[str, str]) -> None:
        """Delete the Job if it is still alive after :data:`_CANCEL_GRACE_S` (best effort)."""
        with self._active_guard:
            if entry.cancel_cleanup or entry.finished.is_set() or self._active.get(key) is not entry:
                return
            entry.cancel_cleanup = True

        def cleanup() -> None:
            if entry.finished.wait(max(0.0, _CANCEL_GRACE_S)):
                return  # the orchestrator ended on its own after the cancel request
            try:
                job = self._cluster.read_job(entry.name)
                if job_ended(job):
                    return
            except (cluster.ClusterUnavailable, Urllib3Error, OSError):
                pass  # cannot read it: delete best effort
            except cluster.ClusterError:
                return  # already gone
            delete = getattr(self._cluster, "delete_job", None)
            if delete is None:
                return
            try:
                delete(entry.name)
            except Exception as e:  # noqa: BLE001 - best effort cancel cleanup
                log.warning("%s", t(_JOB_CLEANUP_FAILED, name=entry.name, error=e))

        threading.Thread(target=cleanup, daemon=True, name=f"fabrikant-k8s-cancel-{handle.run_id}").start()

    def cancel(self, handle: RunHandle) -> bool:
        """Record the ADR 0098 cancel request; delete the Job if it does not end within the grace period.

        A run that was just started may not have written its record yet: while its active entry is
        alive the request is retried until the record exists or the run ended. A record whose cancel
        request is already present keeps its requester's audit fields; a terminal or unknown run
        returns ``False``."""
        local = handle.launcher == self.name
        key = (handle.project, handle.run_id)
        entry: _Job | None = None
        if local:
            with self._active_guard:
                entry = self._active.get(key)
        deadline = time.monotonic() + max(0.0, _CANCEL_RECORD_WAIT_S)
        finished = entry.finished if entry is not None else None
        if not cancellation.ensure_cancel_requested(
            handle.project, handle.run_id, finished=finished, deadline=deadline
        ):
            return False
        if entry is not None:
            self._schedule_cancel_delete(handle, entry, key)
        return True

    def adopt(self, run_id: str) -> RunHandle | None:
        """Re-attach to a live Job of the running run ``run_id`` by its ``run-id`` label."""
        record = _load_record(run_id)
        if record is None or str(record.get("status") or "") != RunStatus.RUNNING.value:
            return None
        project = str(record.get("project") or "")
        if not project:
            return None
        selector = manifests.run_job_selector(self._settings, run_id)
        try:
            lister = getattr(self._cluster, "list_jobs", None)
            jobs = lister(selector) if lister is not None else [self._cluster.read_job(manifests.job_name(run_id))]
        except (cluster.ClusterError, Urllib3Error, OSError):
            return None
        live = next((job for job in jobs if not job_ended(job)), None)
        if live is None:
            return None
        name = str(_field(_metadata(live), "name") or manifests.job_name(run_id))
        key = (project, run_id)
        entry = _Job(name, _resource_version(live))
        with self._active_guard:
            if key in self._active:
                return RunHandle(run_id, project, self.name)
            self._active[key] = entry
        return RunHandle(run_id, project, self.name)

    def _spawn(self, work: Callable[[], None]) -> None:
        with self._active_guard:
            if self._closed:
                raise RuntimeError(t("launcher.shut_down"))

            def run() -> None:
                try:
                    work()
                except Exception:
                    log.exception("k8s launcher work item failed")
                finally:
                    with self._active_guard:
                        self._submit_threads.discard(threading.current_thread())

            thread = threading.Thread(target=run, daemon=True, name="fabrikant-k8s-submit")
            self._submit_threads.add(thread)
            try:
                thread.start()
            except BaseException:
                self._submit_threads.discard(thread)
                raise

    def submit(self, work: Callable[[], None]) -> None:
        """Run a work item on a daemon thread (it starts and waits for its own Job)."""
        try:
            self._spawn(work)
        except RuntimeError:
            log.warning("%s", t("launcher.shut_down"))

    def submit_system(self, work: Callable[[], None]) -> None:
        """Run a system-lane work item on a daemon thread."""
        self._spawn(work)

    def submit_priority(self, work: Callable[[], None]) -> None:
        """Run a priority work item on a daemon thread."""
        self._spawn(work)

    def status(self) -> LauncherStatus:
        """Capacity figures are not tracked by this adapter yet (all zero)."""
        with self._active_guard:
            busy = len(self._active)
        return {
            "workers": 0,
            "busy": busy,
            "queue": 0,
            "beside": 0,
            "system_workers": 0,
            "system_busy": 0,
            "system_queue": 0,
        }

    def register_run(self, run_id: str, stop: Callable[[], None]) -> None:
        """Remember the stop callback of an active in-process run (ADR 0098)."""
        with self._runs_guard:
            self._runs[run_id] = stop

    def unregister_run(self, run_id: str) -> None:
        """Forget the stop callback of a run that ended."""
        with self._runs_guard:
            self._runs.pop(run_id, None)

    def stop(self, run_id: str) -> bool:
        """Stop a run (ADR 0098): invoke its registered stop callback, or delete its active Job."""
        with self._runs_guard:
            stop = self._runs.get(run_id)
        if stop is not None:
            stop()
            return True
        with self._active_guard:
            entries = [entry for (_, rid), entry in self._active.items() if rid == run_id]
        delete = getattr(self._cluster, "delete_job", None)
        if not entries or delete is None:
            return False
        stopped = False
        for entry in entries:
            try:
                delete(entry.name)
                stopped = True
            except Exception as e:  # noqa: BLE001 - best effort stop by run id
                log.warning("%s", t(_JOB_CLEANUP_FAILED, name=entry.name, error=e))
        return stopped

    def shutdown(self, timeout: float = config.SYSTEM_LANE_DRAIN_S) -> bool:
        """Refuse new starts/submissions and wait up to ``timeout`` s for submitted work; True if idle.

        Submitted work runs on its own daemon thread; a thread still blocked in its work item
        counts as busy. Already running Jobs are left to the cluster. Idempotent."""
        with self._active_guard:
            self._closed = True
            threads = list(self._submit_threads)
        deadline = time.monotonic() + max(0.0, timeout)
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        return not any(thread.is_alive() for thread in threads)
