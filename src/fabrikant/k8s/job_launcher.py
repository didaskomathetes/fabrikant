"""Kubernetes Job run launcher (``FABRIKANT_LAUNCHER=k8s-job``, ADR 0075 stage 3, #651).

Starts one run orchestrator Job per run request (manifest from :func:`fabrikant.k8s.manifests.run_job`)
and watches it through the Kubernetes watch API until it ends. The Job status only says *that* it ended;
the run outcome itself is read from the run store, where the orchestrator books it. Watch expiry, HTTP
410 Gone and a broken connection re-read the Job and resume watching instead of losing the outcome.

Cancel and adoption are out of scope here (#652); the methods are present for the port contract only.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from urllib3.exceptions import HTTPError as Urllib3Error

from .. import config, run_lease
from ..i18n import t
from ..launcher.port import LauncherStatus, RunHandle, RunOutcome
from ..runmodel import TERMINAL_RUN_STATUSES, RunStatus
from ..runstore import STORE, RunStoreError
from . import cluster, manifests
from .settings import K8sSettings

if TYPE_CHECKING:
    from ..runrequest import RunRequest

log = logging.getLogger(__name__)

_TERMINAL = frozenset(status.value for status in TERMINAL_RUN_STATUSES)
_WATCH_BACKOFF_S = 0.5  # initial pause after an empty watch or a failed read/watch
_WATCH_BACKOFF_MAX_S = 30.0  # cap of the exponential backoff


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


def _load_record(run_id: str, project: str) -> dict[str, Any] | None:
    try:
        return STORE.get_record(run_id, project) if project else STORE.get_record(run_id)
    except (RunStoreError, OSError):
        return None


def _terminal_record(run_id: str, project: str) -> dict[str, Any] | None:
    record = _load_record(run_id, project)
    if record is not None and str(record.get("status") or "") in _TERMINAL:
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
    """State of one Job started by this launcher instance."""

    name: str
    version: str = ""


class K8sJobLauncher:
    """Run launcher that creates a Kubernetes Job per run and watches it to completion.

    ``start`` renders :func:`fabrikant.k8s.manifests.run_job` and creates the Job; ``wait`` watches the
    Job (resuming from the last resourceVersion after expiry/reconnect) and returns the outcome booked
    in the run store. ``cancel``/``adopt`` belong to #652.
    """

    name = "k8s-job"

    def __init__(
        self,
        settings: K8sSettings | None = None,
        cluster_: Any = None,
        *,
        cluster: Any = None,
        api: Any = None,
        **_: Any,
    ) -> None:
        self._settings = settings or K8sSettings.from_env()
        target = cluster_ if cluster_ is not None else cluster if cluster is not None else api
        if target is None:
            from .runtime import runtime_api

            # The run Jobs are created in their own namespace (the run namespace, where the chart's Role
            # lives), which may differ from the step namespace of the execution pods (ADR 0075 §4).
            target = runtime_api(replace(self._settings, namespace=self._settings.run_jobs_namespace))
        self._cluster = target
        self._active: dict[tuple[str, str], _Job] = {}
        self._submit_threads: set[threading.Thread] = set()
        self._active_guard = threading.Lock()
        self._closed = False

    def start(self, request: RunRequest) -> RunHandle:
        """Create the run orchestrator Job for ``request`` and return its handle immediately."""
        with self._active_guard:
            if self._closed:
                raise RuntimeError(t("launcher.shut_down"))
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
                    log.warning("%s", t("k8s.launcher.job_cleanup_failed", name=job_name, error=e))
            if not deleted:
                with self._active_guard:
                    self._active[key] = entry
            raise RuntimeError(t("launcher.shut_down"))
        return RunHandle(request.run_id, request.project, self.name)

    def wait(self, handle: RunHandle, timeout: float | None = None) -> RunOutcome | None:
        """Watch the Job until it ends and return the run-store outcome; ``None`` when ``timeout`` expires."""
        key = (handle.project, handle.run_id)
        entry: _Job | None = None
        if handle.launcher == self.name:
            with self._active_guard:
                entry = self._active.get(key)
        if entry is None:
            record = _terminal_record(handle.run_id, handle.project)
            if record is not None:
                return _record_outcome(record)
            entry = _Job(manifests.job_name(handle.run_id))
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        job_name = entry.name
        version = entry.version
        initial_backoff = max(0.0, _WATCH_BACKOFF_S)
        backoff = initial_backoff

        def pause(delay: float) -> None:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                delay = min(delay, remaining)
            if delay > 0:
                time.sleep(delay)

        def grow() -> None:
            nonlocal backoff
            if backoff > 0:
                backoff = min(backoff * 2, _WATCH_BACKOFF_MAX_S)

        while True:
            if deadline is not None and time.monotonic() >= deadline:
                return None
            try:
                job = self._cluster.read_job(job_name)
            except (cluster.ClusterUnavailable, Urllib3Error, OSError):
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                pause(backoff)
                grow()
                continue
            except cluster.ClusterError:
                # The Job is gone (404/deleted); a terminal store record still holds the outcome.
                record = _terminal_record(handle.run_id, handle.project)
                if record is not None:
                    return self._finish(handle, entry, job_name, key)
                raise
            if job_ended(job):
                return self._finish(handle, entry, job_name, key)
            version = _resource_version(job) or version
            entry.version = version
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return None
            try:
                yielded = False
                for event_job in self._cluster.watch_job(
                    job_name, version, remaining if remaining is not None else float(cluster.WATCH_WINDOW_S)
                ):
                    yielded = True
                    backoff = initial_backoff
                    version = _resource_version(event_job) or version
                    entry.version = version
                    if job_ended(event_job):
                        return self._finish(handle, entry, job_name, key)
                    if deadline is not None and time.monotonic() >= deadline:
                        return None
            except (cluster.ClusterUnavailable, Urllib3Error, OSError) as e:
                log.warning("%s", t("k8s.launcher.watch_reconnect", name=job_name, error=e))
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                pause(backoff)
                grow()
                continue
            except cluster.ClusterError:
                record = _terminal_record(handle.run_id, handle.project)
                if record is not None:
                    return self._finish(handle, entry, job_name, key)
                raise
            if not yielded:
                backoff = initial_backoff
                pause(initial_backoff)

    def _finish(self, handle: RunHandle, entry: _Job, job_name: str, key: tuple[str, str]) -> RunOutcome:
        """Read the booked outcome after the Job ended, or report an error if it booked none."""
        record = _terminal_record(handle.run_id, handle.project)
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
                },
            )
        with self._active_guard:
            if self._active.get(key) is entry:
                self._active.pop(key, None)
        return outcome

    def cancel(self, handle: RunHandle) -> bool:
        """Not implemented until #652; the Job is left running (returns False)."""
        return False

    def adopt(self, run_id: str) -> RunHandle | None:
        """Not implemented until #652; returns ``None``."""
        return None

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
        """Ignored until #652 (cancel stops the Job by run id)."""

    def unregister_run(self, run_id: str) -> None:
        """Ignored until #652."""

    def stop(self, run_id: str) -> bool:
        """Not implemented until #652; returns ``False``."""
        return False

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
