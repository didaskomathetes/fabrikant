"""Run launcher on Kubernetes (``FABRIKANT_LAUNCHER=k8s``): one Job per run, supervised by the server.

The server keeps the scheduling policy: its worker threads claim a slot, call
:meth:`KubernetesLauncher.execute` and block until the run in the cluster has ended, so
``FABRIKANT_WORKERS`` and ``max_parallel`` cap the number of Jobs. All traffic goes from the server
to the Kubernetes API (poll, results, sandbox requests); pods never call the server.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from .. import config, hosting, retry_chains
from ..failures import SetupError
from ..gitops import project_github
from ..i18n import t
from ..launcher.inprocess import InProcessLauncher
from ..launcher.request import RunRequest
from ..remote import runinput
from ..remote.delivery import DeliveryError
from ..remote.importer import RunImporter
from ..remote.support import unsupported_reasons
from ..runmodel import FailureKind
from ..secrets import scrub_text
from ..specs import load_projects
from .broker import SandboxBroker, SandboxLayout
from .cluster import AlreadyExists, Cluster, ClusterError, JobState, KubernetesCluster, PodState
from .manifests import (
    ANNOTATION_CANCEL,
    ANNOTATION_REQUEST,
    LABEL_INSTALLATION,
    LABEL_RUN,
    WORKER_CONTAINER,
    job_name,
    run_hash,
    worker_job,
)
from .settings import CONFIG_ENV, RunnerSettings
from .transfer import AgentChannel

log = logging.getLogger(__name__)

_INPUT_PATH = "inbox/input.tar.gz"
_START_PATH = "inbox/start"
_ACK_PATH = "ack"
_LOG_LINES = 20
_API_ATTEMPTS = 5

T = TypeVar("T")


class RunFailed(Exception):
    """The substrate could not complete the run; carries the failure class (ADR 0035)."""

    def __init__(self, message: str, kind: FailureKind = FailureKind.ENVIRONMENT):
        super().__init__(message)
        self.kind = kind


class RunSupervisor:
    """Drive one run: create or find its Job, deliver the input, import the results until the marker."""

    def __init__(
        self,
        cluster: Cluster,
        settings: RunnerSettings,
        spec: dict,
        request: RunRequest,
        importer: RunImporter,
        layout: SandboxLayout | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.cluster = cluster
        self.settings = settings
        self.spec = spec
        self.request = request
        self.importer = importer
        self.layout = layout
        self.clock = clock
        self.sleep = sleep
        self.name = job_name(settings, request.run_id)
        self._proxy_url: str | None = None
        self._broker: SandboxBroker | None = None
        self._cursor = 0
        self._last_error = ""

    @property
    def proxy_url(self) -> str:
        if self._proxy_url is None:
            s = self.settings
            if s.proxy_url:
                self._proxy_url = s.proxy_url
            elif s.proxy_service:
                self._proxy_url = f"http://{self.cluster.service_ip(s.proxy_service)}:{s.proxy_port}"
            else:
                self._proxy_url = ""
        return self._proxy_url

    def run(self) -> dict:
        """Supervise to the end; returns the final record. The Job is deleted afterwards."""
        try:
            job, attached = self._ensure_job()
            pod = self._wait_until_running(job, attached)
            if pod is not None:
                channel = AgentChannel(self.cluster, pod.name, WORKER_CONTAINER)
                self._deliver_input(channel, attached)
                self._watch(job, channel, attached)
        except RunFailed as e:
            self.importer.fail(str(e), e.kind)
        except Exception as e:  # whatever happens, the run must not stay `running`
            if not isinstance(e, ClusterError | DeliveryError | SetupError | OSError | RuntimeError):
                log.exception("run %s: unexpected error", self.request.run_id)
            self.importer.fail(scrub_text(f"{type(e).__name__}: {e}"), FailureKind.ENVIRONMENT)
        finally:
            self._cleanup()
        return self.importer.record

    def _ensure_job(self) -> tuple[JobState, bool]:
        job = self._retrying(lambda: self.cluster.get_job(self.name))
        if job is not None:
            return job, True
        if reasons := unsupported_reasons(self.spec, self.request.loop, self.request):
            raise RunFailed(t("k8s.launcher.unsupported", reasons="; ".join(reasons)))
        try:
            return self.cluster.create_job(worker_job(self.settings, self.request, self.proxy_url)), False
        except AlreadyExists:
            existing = self.cluster.get_job(self.name)
            if existing is None:
                raise
            return existing, True

    def _deadline(self, job: JobState, budget: float, attached: bool) -> float:
        """Deadline (on ``self.clock``) of a time budget that started when the Job was created.

        A Job taken over after a server restart gets at least the startup time again: an old Job
        must not fail on the first API error."""
        age = (datetime.now(UTC) - job.created).total_seconds() if job.created else 0.0
        deadline = self.clock() + budget - max(age, 0.0)
        return max(deadline, self.clock() + self.settings.startup_timeout_seconds) if attached else deadline

    def _retrying(self, call: Callable[[], T]) -> T:
        """``call`` with a few attempts over transient cluster errors."""
        for _ in range(_API_ATTEMPTS - 1):
            try:
                return call()
            except ClusterError as e:
                self._note(e)
                self.sleep(self.settings.poll_interval_seconds)
        return call()

    def _cancel_requested(self, job: JobState) -> None:
        actor = job.annotations.get(ANNOTATION_CANCEL)
        if actor is not None:
            # UNKNOWN: a cancelled run must not be retried automatically.
            raise RunFailed(t("k8s.launcher.cancelled", actor=actor), FailureKind.UNKNOWN)

    def _current_job(self) -> JobState:
        job = self.cluster.get_job(self.name)
        if job is None:
            raise RunFailed(t("k8s.launcher.job_gone", job=self.name), FailureKind.INTERRUPTED)
        return job

    def _pod_failure(self, pod: PodState | None, job: JobState) -> str:
        reason = ": ".join(p for p in (job.failed, pod.reason if pod else "") if p) or t("k8s.launcher.no_reason")
        if pod is not None:
            with contextlib.suppress(ClusterError):
                if tail := self.cluster.pod_log(pod.name, _LOG_LINES).strip():
                    reason += "\n" + scrub_text(tail)
        return reason

    def _wait_until_running(self, job: JobState, attached: bool) -> PodState | None:
        """The running run pod (startup timeout, separate from the run timeout)."""
        deadline = self._deadline(job, self.settings.startup_timeout_seconds, attached)
        pod: PodState | None = None
        while True:
            try:
                job = self._current_job()
                self._cancel_requested(job)
                pod = self.cluster.job_pod(self.name)
            except ClusterError as e:
                self._note(e)
            if pod is not None and pod.phase == "Running":
                return pod
            if (pod is not None and pod.ended) or job.failed:
                raise RunFailed(t("k8s.launcher.pod_failed", reason=self._pod_failure(pod, job)))
            if self.clock() > deadline:
                state = (pod.reason or pod.phase) if pod else self._last_error or t("k8s.launcher.no_pod")
                raise RunFailed(
                    t("k8s.launcher.startup_timeout", seconds=int(self.settings.startup_timeout_seconds), reason=state)
                )
            self.sleep(self.settings.poll_interval_seconds)

    def _deliver_input(self, channel: AgentChannel, attached: bool) -> None:
        if self._retrying(lambda: channel.has(_START_PATH)):
            return  # delivered before a server restart
        if attached:
            # A recovered request carries no free text: the input cannot be rebuilt faithfully.
            raise RunFailed(t("k8s.launcher.input_lost"), FailureKind.INTERRUPTED)
        with tempfile.TemporaryDirectory(prefix="fabrikant-dispatch-") as tmp:
            archive = Path(tmp) / "input.tar.gz"
            runinput.pack(self.spec, self.request, archive)
            data = archive.read_bytes()

        def upload() -> None:
            channel.remove(_INPUT_PATH)  # a failed attempt may have left a part of it
            channel.put(_INPUT_PATH, data)
            channel.touch(_START_PATH)

        self._retrying(upload)

    def _note(self, error: Exception) -> None:
        """Remember a transient error (logged once per message); the deadlines bound the retries."""
        message = scrub_text(str(error))
        if message != self._last_error:
            log.warning("run %s: %s", self.request.run_id, message)
            self._last_error = message

    def _watch(self, job: JobState, channel: AgentChannel, attached: bool) -> None:
        self._broker = SandboxBroker(
            self.cluster,
            self.settings,
            self.request.run_id,
            job,
            channel,
            self.proxy_url,
            self.layout,
            self.clock,
        )
        budget = self.settings.startup_timeout_seconds + self.settings.run_timeout_seconds
        deadline = self._deadline(job, budget, attached)
        while True:
            more = False
            try:
                job = self._current_job()
                pod = self.cluster.job_pod(self.name)
                if pod is not None and pod.phase == "Running":
                    done, more = self._sync(channel)
                    if done:
                        return
                elif job.failed or pod is None or pod.ended:
                    raise RunFailed(
                        t("k8s.launcher.pod_lost", reason=self._pod_failure(pod, job)), FailureKind.INTERRUPTED
                    )
            except ClusterError as e:
                self._note(e)
            # After the sync, so that what the run produced is kept, but also when the sync fails.
            self._cancel_requested(job)
            if self.clock() > deadline:
                raise RunFailed(
                    t(
                        "k8s.launcher.run_timeout",
                        seconds=int(self.settings.run_timeout_seconds),
                        error=self._last_error,
                    ),
                    FailureKind.UNKNOWN,
                )
            if not more:
                self.sleep(self.settings.poll_interval_seconds)

    def _sync(self, channel: AgentChannel) -> tuple[bool, bool]:
        """Import new parts and serve sandbox requests; returns (complete, more parts waiting)."""
        poll = channel.poll(self._cursor)
        for part in poll.delivery.parts:
            self.importer.apply(part)
            self._cursor = part.seq
        if self.importer.ended:  # ended from outside: stop supervising
            return True, False
        completion = poll.delivery.completion
        if completion is not None and self._cursor >= completion.parts:
            repo = Path(self.spec["root"]) if self.spec.get("repo") else None
            self.importer.finish(completion.error, repo)
            with contextlib.suppress(ClusterError):  # the Job is deleted anyway
                channel.touch(_ACK_PATH)
            return True, False
        if self._broker is not None:
            self._broker.tick(poll.sandboxes)
        return False, poll.delivery.more

    def _cleanup(self) -> None:
        if self._broker is not None:
            self._broker.close()
        try:
            self.cluster.delete_job(self.name)
        except ClusterError as e:  # activeDeadlineSeconds and ttlSecondsAfterFinished end it
            log.warning("cannot delete job %s: %s", self.name, e)


class KubernetesLauncher(InProcessLauncher):
    """Runs execute as Kubernetes Jobs; the server-side supervising work stays on the in-process pool."""

    name = "k8s"
    # ADR 0073 §6 (#302): a parked run resumes as a new job whose input carries the parked
    # run's record, log and — when the run delivered one — its worktree bundle (a run with
    # no changes resumes from the branch base). Resumes that would re-run agent steps start
    # those sessions without their history (agent state in the input is a follow-up) — the
    # develop loop's gate sits after all agent steps, so gate-resume suffices there.
    supports_resume = True

    def __init__(
        self,
        pool_factory: Callable[[], Any],
        pool_or_none: Callable[[], Any | None],
        settings: RunnerSettings,
        cluster: Cluster,
        layout: SandboxLayout | None = None,
    ):
        super().__init__(pool_factory, pool_or_none)
        self.settings = settings
        self.cluster = cluster
        self.layout = layout

    @classmethod
    def from_env(cls, pool_factory, pool_or_none, run_local=None) -> KubernetesLauncher:
        """Settings from ``FABRIKANT_K8S_CONFIG``; ``ValueError`` if unset or invalid."""
        path = os.environ.get(CONFIG_ENV, "").strip()
        if not path:
            raise ValueError(t("k8s.launcher.no_settings", var=CONFIG_ENV))
        settings = RunnerSettings.load(path)
        return cls(pool_factory, pool_or_none, settings, KubernetesCluster(settings.namespace, settings.kube_context))

    def execute(self, request: RunRequest) -> dict:
        request = request.with_run_id()
        spec = load_projects().get(request.project)
        if not spec or spec.get("_error") or request.loop not in spec.get("loops", {}):
            reason = (spec.get("_error") if spec else None) or t(
                "k8s.launcher.unknown_loop", project=request.project, loop=request.loop
            )
            if self.cluster.get_job(job_name(self.settings, request.run_id)) is None:
                raise SetupError(reason)
            return self._abandon(request, reason)  # taken over after a restart: it cannot be supervised
        spec_hash = ""
        with contextlib.suppress(OSError, KeyError):
            spec_hash = hashlib.sha256(Path(spec["_path"]).read_bytes()).hexdigest()[:12]
        key = retry_chains.trigger_key(spec, request.loop, request.trigger) or ""
        importer = RunImporter(request, spec_hash, key, self.settings.max_result_bytes)
        importer.open()
        if importer.ended:
            self._delete(request.run_id)  # imported before a restart; only the Job is left
            return importer.record
        with project_github(spec), hosting.spec_context(spec):
            RunSupervisor(self.cluster, self.settings, spec, request, importer, layout=self.layout).run()
            if not importer.ended_externally:  # whoever ended it has booked it
                self._book(spec, request, importer.record)
        return importer.record

    def _abandon(self, request: RunRequest, reason: str) -> dict:
        """End a run whose spec no longer allows supervising it, and remove its Job."""
        importer = RunImporter(request, "", request.chain_key, self.settings.max_result_bytes)
        importer.open()
        if not importer.ended:
            importer.fail(reason, FailureKind.ENVIRONMENT)
            if not importer.ended_externally:
                retry_chains.record_run_end(request.project, importer.record, load_projects())
        self._delete(request.run_id)
        return importer.record

    def _book(self, spec: dict, request: RunRequest, record: dict) -> None:
        """Retry chain and alerts: server state, so booked here and not in the pod."""
        from ..engine import book_run_end  # local: the engine builds the launcher

        def emit(message: str) -> None:
            path = config.RUNS_DIR / request.project / f"{request.run_id}.log"
            with config._log_lock, path.open("a", encoding="utf-8") as f:
                f.write(f"[{datetime.now(UTC).strftime('%H:%M:%S')}] {scrub_text(message)}\n")

        book_run_end(spec, request.project, request.loop, record, emit)

    def _delete(self, run_id: str) -> None:
        with contextlib.suppress(ClusterError):
            self.cluster.delete_job(job_name(self.settings, run_id))

    def _selector(self, run_id: str | None = None) -> str:
        selector = f"{LABEL_INSTALLATION}={self.settings.installation}"
        return f"{selector},{LABEL_RUN}={run_hash(self.settings, run_id)}" if run_id else selector

    def cancel(self, run_id: str, actor: str | None = None) -> bool:
        """Mark the run's Job; the supervising server imports what is there and ends the run."""
        jobs = self.cluster.list_jobs(self._selector(run_id))
        for job in jobs:
            self.cluster.annotate_job(job.name, {ANNOTATION_CANCEL: actor or "unknown"})
        return bool(jobs)

    def recover(self) -> list[RunRequest]:
        requests = []
        for job in self.cluster.list_jobs(self._selector()):
            try:
                requests.append(RunRequest.from_dict(json.loads(job.annotations[ANNOTATION_REQUEST])))
            except (KeyError, TypeError, ValueError) as e:
                log.warning("job %s has no usable run request: %s", job.name, e)
        return requests
