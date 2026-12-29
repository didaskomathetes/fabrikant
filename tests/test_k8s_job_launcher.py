"""Kubernetes Job launcher (#651): start/wait, watch expiry and reconnect, registry selection."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from types import SimpleNamespace as NS
from typing import Any, cast

import pytest
from helpers import put_run

from fabrikant import cancellation, run_lease
from fabrikant.k8s import cluster, job_launcher
from fabrikant.k8s.job_launcher import K8sJobLauncher, job_ended
from fabrikant.k8s.settings import K8sSettings
from fabrikant.launcher import RunHandle, RunLauncher, create_launcher, known_launchers
from fabrikant.launcher.inprocess import run_request as run_loop_request
from fabrikant.runrequest import RUN_REQUEST_ENV, RunRequest
from fabrikant.runstore import STORE, RunStoreError


def _request(project: str = "p", run_id: str = "r1") -> RunRequest:
    return RunRequest(project=project, loop="s", trigger="manual", run_id=run_id)


def _settings(**kw) -> K8sSettings:
    return K8sSettings(namespace="ns", installation="inst", run_job_image="img@sha256:1", **kw)


def _job(name: str, rv: str, *, succeeded: int = 0, failed: int = 0, conditions=()):
    return NS(
        metadata=NS(name=name, resource_version=rv),
        status=NS(succeeded=succeeded, failed=failed, conditions=list(conditions)),
    )


class FakeCluster:
    """Small fake of the Cluster job port, recording watches and manifest creations."""

    def __init__(self) -> None:
        self.jobs: dict[str, Any] = {}
        self.created: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.labels: dict[str, dict[str, str]] = {}
        self.watches: list[tuple[str, str]] = []
        self.script: list[list[Any] | BaseException] = []
        self.on_create: Callable[[dict[str, Any]], None] | None = None
        self.delete_error: Exception | None = None

    def create_job(self, manifest):
        self.created.append(manifest)
        name = manifest["metadata"]["name"]
        job = _job(name, "1")
        self.jobs[name] = job
        self.labels[name] = dict(manifest["metadata"].get("labels") or {})
        if self.on_create is not None:
            self.on_create(manifest)
        return job

    def list_jobs(self, label_selector: str):
        wanted = dict(part.split("=", 1) for part in label_selector.split(",") if "=" in part)
        return [
            job
            for name, job in self.jobs.items()
            if all((self.labels.get(name) or {}).get(k) == v for k, v in wanted.items())
        ]

    def delete_job(self, name):
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(name)
        self.jobs.pop(name, None)
        self.labels.pop(name, None)

    def read_job(self, name):
        if name not in self.jobs:
            raise cluster.ClusterNotFound("job not found")
        return self.jobs[name]

    def watch_job(self, name: str, version: str, remaining: float) -> Iterator[Any]:
        self.watches.append((name, version))
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, BaseException):
                raise step
            for event in step:
                self.jobs[name] = event
                yield event
        else:
            yield self.jobs[name]


def test_registry_lists_and_creates_k8s_job_launcher():
    assert "k8s-job" in known_launchers()
    fake = FakeCluster()
    launcher = create_launcher("k8s-job", settings=_settings(), cluster_=fake, pool_factory=lambda: None)
    assert isinstance(launcher, K8sJobLauncher) and isinstance(launcher, RunLauncher)
    assert launcher.name == "k8s-job"


def test_start_and_wait_books_once_against_a_fake_kubernetes_api(projects_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {root}\nloops:\n  s:\n    steps:\n      - {{"type": "shell", "cmd": "echo hi"}}\n'
    )
    fake = FakeCluster()

    def execute(manifest):
        env = manifest["spec"]["template"]["spec"]["containers"][0]["env"]
        raw = next(item["value"] for item in env if item["name"] == RUN_REQUEST_ENV)
        request = RunRequest.from_json(raw.replace("$$", "$"))
        outcome = run_loop_request(request)
        assert outcome["status"] == "pass"

    def finish(manifest):
        execute(manifest)
        name = manifest["metadata"]["name"]
        fake.jobs[name] = _job(name, "2", succeeded=1)

    fake.on_create = finish
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request("p", "r-pass"))
    assert handle == RunHandle("r-pass", "p", "k8s-job")
    assert len(fake.created) == 1
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "pass" and outcome.run_id == "r-pass"
    stored = STORE.get_record("r-pass", "p")
    assert stored is not None and stored["status"] == "pass"
    finished = stored.get("finished")
    assert not launcher._active
    again = launcher.wait(handle, 1)
    assert again is not None and again.status == "pass"
    after = STORE.get_record("r-pass", "p")
    assert after is not None and after.get("finished") == finished


def test_start_hands_a_remote_job_its_own_lease_and_claimed_record(projects_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {root}\nloops:\n  s:\n    steps:\n      - {{"type": "shell", "cmd": "echo hi"}}\n'
    )
    put_run(
        "p",
        {
            "id": "r-handoff",
            "project": "p",
            "loop": "s",
            "trigger": "manual",
            "status": "running",
            "steps": [],
        },
    )
    fake = FakeCluster()
    lease = run_lease.acquire("p", "r-handoff")
    seen: dict[str, Any] = {}

    def execute(manifest):
        env = manifest["spec"]["template"]["spec"]["containers"][0]["env"]
        raw = next(item["value"] for item in env if item["name"] == RUN_REQUEST_ENV)
        seen["raw"] = raw
        seen["dispatcher_owned"] = lease.is_owned()
        seen["dispatcher_held"] = run_lease.is_held("p", "r-handoff")
        # Simulate the Job pod as another process: no in-process handoff lease is adopted.
        parsed = RunRequest.from_json(raw.replace("$$", "$"))
        assert parsed.lease_token == ""
        assert parsed.record_claimed is True
        assert not run_lease._active_leases
        seen["outcome"] = run_loop_request(parsed)
        name = manifest["metadata"]["name"]
        fake.jobs[name] = _job(name, "2", succeeded=1)

    fake.on_create = execute
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    try:
        handle = launcher.start(
            RunRequest(project="p", loop="s", trigger="manual", run_id="r-handoff", lease_token=lease.token)
        )
        assert seen["dispatcher_owned"] is False
        assert seen["dispatcher_held"] is False
        assert "lease_token" not in seen["raw"]
        assert lease.handed_off is True and lease.can_book_failure() is True
        outcome = launcher.wait(handle, 5)
        assert seen["outcome"]["status"] == "pass"
        assert outcome is not None and outcome.status == "pass"
    finally:
        lease.release()


def test_watch_expiry_resumes_from_last_resource_version():
    fake = FakeCluster()

    def on_create(manifest):
        assert "value" in manifest["spec"]["template"]["spec"]["containers"][0]["env"][0]

    fake.on_create = on_create
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request())
    name = handle.run_id
    job_name = next(iter(fake.jobs))
    put_run("p", {"id": name, "project": "p", "status": "pass", "loop": "s"})
    fake.script = [
        [_job(job_name, "2", succeeded=0), _job(job_name, "3", succeeded=0)],  # ends: watch expiry
        [SimpleNamespace(metadata=SimpleNamespace(resource_version="4"), status={"succeeded": 1})],
    ]
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "pass"
    assert [v for _, v in fake.watches[:2]] == ["1", "3"]


def test_watch_reconnect_mid_run_does_not_lose_the_outcome():
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request())
    job_name = next(iter(fake.jobs))
    put_run("p", {"id": "r1", "project": "p", "status": "pass", "loop": "s"})
    fake.script = [
        [_job(job_name, "2")],
        cluster.ClusterUnavailable("connection reset"),
        [_job(job_name, "3", succeeded=1)],
    ]
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "pass"
    assert len(fake.watches) >= 2


def test_failed_job_without_store_record_returns_error_outcome():
    fake = FakeCluster()

    def fail(manifest):
        name = manifest["metadata"]["name"]
        fake.jobs[name] = _job(name, "2", failed=1)

    fake.on_create = fail
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    outcome = launcher.wait(launcher.start(_request()), 5)
    assert outcome is not None and outcome.status == "error"
    assert outcome.record is not None and outcome.record["error"]
    assert not launcher._active


def test_conditions_and_dict_jobs_are_recognised():
    assert job_ended({"status": {"conditions": [{"type": "Complete", "status": "True"}]}})
    assert job_ended({"status": {"failed": 1}})
    assert not job_ended({"status": {"conditions": [{"type": "Complete", "status": "False"}]}})
    assert not job_ended(NS(status=None))


def test_wait_timeout_keeps_active_and_watch_read_errors_retry(monkeypatch):
    monkeypatch.setattr(job_launcher, "_WATCH_BACKOFF_S", 0.0)
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request())
    job_name = next(iter(fake.jobs))
    calls = {"read": 0}
    real_read = fake.read_job

    def flaky_read(name):
        calls["read"] += 1
        if calls["read"] == 2:
            raise cluster.ClusterUnavailable("down")
        return real_read(name)

    fake.read_job = flaky_read
    assert launcher.wait(handle, 0.01) is None
    assert ("p", "r1") in launcher._active
    fake.script = [[]]
    put_run("p", {"id": "r1", "project": "p", "status": "pass", "loop": "s"})
    fake.jobs[job_name] = _job(job_name, "2", succeeded=1)
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "pass"
    assert not launcher._active
    assert launcher.status()["busy"] == 0


def test_wait_uses_exponential_backoff_and_resets_on_a_watch_event(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(job_launcher, "_WATCH_BACKOFF_S", 0.5)
    monkeypatch.setattr(job_launcher, "_WATCH_BACKOFF_MAX_S", 2.0)
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake), sleep=sleeps.append)
    handle = launcher.start(_request())
    job_name = next(iter(fake.jobs))
    put_run("p", {"id": "r1", "project": "p", "status": "pass", "loop": "s"})
    real_read = fake.read_job
    reads = {"n": 0}

    def flaky_read(name):
        reads["n"] += 1
        if reads["n"] <= 3:
            raise cluster.ClusterUnavailable("down")
        return real_read(name)

    fake.read_job = flaky_read
    fake.script = [
        [_job(job_name, "2")],  # successful event resets backoff
        cluster.ClusterUnavailable("watch reset"),
        cluster.ClusterUnavailable("watch reset again"),
        [_job(job_name, "3", succeeded=1)],
    ]
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "pass"
    assert sleeps == [0.5, 1.0, 2.0, 0.5, 1.0]


def test_deleted_job_returns_terminal_record_but_raises_without_one():
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request("p", "r-read-gone"))
    put_run("p", {"id": "r-read-gone", "project": "p", "status": "pass", "loop": "s"})

    def gone_read(name):
        raise cluster.ClusterNotFound("404 not found")

    fake.read_job = gone_read
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "pass"
    assert not launcher._active

    fake2 = FakeCluster()
    launcher2 = K8sJobLauncher(_settings(), cast(Any, fake2))
    handle2 = launcher2.start(_request("p", "r-watch-gone"))
    fake2.script = [cluster.ClusterNotFound("run Job deleted")]
    with pytest.raises(cluster.ClusterNotFound, match="deleted"):
        launcher2.wait(handle2, 5)

    fake3 = FakeCluster()
    launcher3 = K8sJobLauncher(_settings(), cast(Any, fake3))
    handle3 = launcher3.start(_request("p", "r-watch-terminal"))
    put_run("p", {"id": "r-watch-terminal", "project": "p", "status": "pass", "loop": "s"})
    fake3.script = [cluster.ClusterNotFound("run Job deleted")]
    outcome3 = launcher3.wait(handle3, 5)
    assert outcome3 is not None and outcome3.status == "pass"
    assert not launcher3._active


def test_start_shutdown_race_deletes_or_tracks_the_created_job():
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))

    def close_first(_manifest):
        launcher.shutdown(timeout=0)

    fake.on_create = close_first
    with pytest.raises(RuntimeError):
        launcher.start(_request("p", "r-race-delete"))
    assert fake.deleted and not launcher._active

    fake2 = FakeCluster()
    launcher2 = K8sJobLauncher(_settings(), cast(Any, fake2))
    fake2.delete_error = cluster.ClusterUnavailable("delete failed")

    def close_second(_manifest):
        launcher2.shutdown(timeout=0)

    fake2.on_create = close_second
    with pytest.raises(RuntimeError):
        launcher2.start(_request("p", "r-race-keep"))
    assert ("p", "r-race-keep") in launcher2._active


def test_shutdown_waits_for_submitted_work_and_reports_busy():
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    started, release = threading.Event(), threading.Event()

    def work():
        started.set()
        release.wait(5)

    launcher.submit_system(work)
    assert started.wait(2)
    assert launcher.shutdown(timeout=0.05) is False
    with pytest.raises(RuntimeError):
        launcher.submit_system(lambda: None)
    release.set()
    assert launcher.shutdown(timeout=5) is True
    assert launcher.shutdown(timeout=5) is True  # idempotent
    launcher.submit(lambda: (_ for _ in ()).throw(RuntimeError("work failed")))
    assert launcher.shutdown(timeout=2) is True


def test_start_validation_and_shutdown_and_placeholder_methods():
    fake = FakeCluster()
    with pytest.raises(Exception, match="FABRIKANT_K8S_RUN_JOB_IMAGE"):
        K8sJobLauncher(K8sSettings(namespace="ns", installation="inst"), cast(Any, fake)).start(_request())
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    assert launcher.cancel(RunHandle("r", "p")) is False
    assert launcher.adopt("r") is None
    assert launcher.stop("r") is False
    launcher.register_run("r", lambda: None)
    launcher.unregister_run("r")
    assert launcher.status()["busy"] == 0
    done = []
    launcher.submit(lambda: done.append(1))
    launcher.submit_priority(lambda: done.append(2))
    launcher.submit_system(lambda: done.append(3))
    import time

    deadline = time.monotonic() + 2
    while len(done) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sorted(done) == [1, 2, 3]
    assert launcher.shutdown() is True
    launcher.submit(lambda: None)  # dropped after shutdown
    with pytest.raises(RuntimeError):
        launcher.submit_priority(lambda: None)
    with pytest.raises(RuntimeError):
        launcher.start(_request())


def test_store_error_paths_are_tolerated(assets=None):
    # _terminal_record ignores store errors and treats the run as unbooked.
    assert job_launcher._terminal_record("missing", "p") is None


class _BatchApi:
    def __init__(self, *, fail=None, fail_delete=None, list_response=None):
        self.fail = fail
        self.fail_delete = fail_delete
        self.list_response = list_response
        self.created = []
        self.deleted = []
        self.delete_kwargs = []

    def create_namespaced_job(self, ns, manifest, **kw):
        if self.fail:
            raise self.fail
        self.created.append((ns, manifest))
        return _job(manifest["metadata"]["name"], "1")

    def read_namespaced_job(self, name, ns, **kw):
        if self.fail:
            raise self.fail
        return _job(name, "7")

    def delete_namespaced_job(self, name, ns, **kw):
        if self.fail_delete:
            raise self.fail_delete
        self.deleted.append((ns, name))
        self.delete_kwargs.append(kw)

    def list_namespaced_job(self, *a, **k):
        if self.fail:
            raise self.fail
        return self.list_response if self.list_response is not None else NS(items=[])


def test_cluster_job_methods_map_errors_and_watch_events(monkeypatch):
    from kubernetes.client.exceptions import ApiException

    batch = _BatchApi()
    c = cluster.Cluster(cast(Any, NS()), "ns", cast(Any, batch))
    created = c.create_job({"metadata": {"name": "j"}})
    assert created.metadata.name == "j" and c.read_job("j").metadata.resource_version == "7"
    c.delete_job("j")
    assert batch.deleted == [("ns", "j")]
    assert batch.delete_kwargs[0]["propagation_policy"] == "Background"  # pods go with the Job
    cluster.Cluster(
        cast(Any, NS()), "ns", cast(Any, _BatchApi(fail_delete=ApiException(status=404, reason="gone")))
    ).delete_job("j")  # already gone is fine
    with pytest.raises(cluster.ClusterError):
        cluster.Cluster(
            cast(Any, NS()), "ns", cast(Any, _BatchApi(fail_delete=ApiException(status=403, reason="no")))
        ).delete_job("j")

    with pytest.raises(cluster.ClusterUnavailable):
        cluster.Cluster(
            cast(Any, NS()), "ns", cast(Any, _BatchApi(fail=ApiException(status=503, reason="down")))
        ).create_job({})
    with pytest.raises(cluster.ClusterError):
        cluster.Cluster(
            cast(Any, NS()), "ns", cast(Any, _BatchApi(fail=ApiException(status=403, reason="no")))
        ).read_job("j")
    with pytest.raises(cluster.ClusterNotFound):
        cluster.Cluster(
            cast(Any, NS()), "ns", cast(Any, _BatchApi(fail=ApiException(status=404, reason="gone")))
        ).read_job("j")
    with pytest.raises(cluster.ClusterError) as conflict:
        cluster.Cluster(
            cast(Any, NS()), "ns", cast(Any, _BatchApi(fail=ApiException(status=409, reason="conflict")))
        ).read_job("j")
    assert not isinstance(conflict.value, cluster.ClusterNotFound)  # only a missing Job is "not found"
    c.list_jobs("a=b")  # empty list response is tolerated
    with pytest.raises(cluster.ClusterUnavailable):
        cluster.Cluster(
            cast(Any, NS()), "ns", cast(Any, _BatchApi(fail=ApiException(status=503, reason="down")))
        ).list_jobs("a=b")
    assert cluster.Cluster(cast(Any, NS()), "ns", cast(Any, _BatchApi(list_response=NS(items=["j1"])))).list_jobs(
        "a=b"
    ) == ["j1"]

    class _W:
        def stream(self, *a, **k):
            yield {"type": "MODIFIED", "object": "job1"}

        def stop(self):
            pass

    monkeypatch.setattr(cluster.watch, "Watch", _W)
    assert list(c.watch_job("j", "1", 5)) == ["job1"]

    class _Gone(_W):
        def stream(self, *a, **k):
            raise ApiException(status=410, reason="Gone")
            yield

    monkeypatch.setattr(cluster.watch, "Watch", _Gone)
    assert list(c.watch_job("j", "1", 5)) == []

    class _Deleted(_W):
        def stream(self, *a, **k):
            yield {"type": "DELETED", "object": _job("j", "2")}

    monkeypatch.setattr(cluster.watch, "Watch", _Deleted)
    with pytest.raises(cluster.ClusterNotFound, match="j"):
        list(c.watch_job("j", "1", 5))


def test_default_cluster_comes_from_runtime_api(monkeypatch):
    from fabrikant.k8s import runtime

    fake = FakeCluster()
    seen = []
    monkeypatch.setattr(runtime, "runtime_api", lambda settings: seen.append(settings) or cast(Any, fake))
    launcher = K8sJobLauncher(_settings())
    assert launcher._cluster is fake and seen == [_settings()]


def test_default_cluster_uses_the_run_jobs_namespace(monkeypatch):
    """The run Jobs are created in their own namespace (the run namespace, where the chart's Role lives),
    which may differ from the step namespace of the execution pods (ADR 0075 §4)."""
    from fabrikant.k8s import runtime

    fake = FakeCluster()
    seen = []
    monkeypatch.setattr(runtime, "runtime_api", lambda settings: seen.append(settings) or cast(Any, fake))
    launcher = K8sJobLauncher(_settings(run_job_namespace="run-ns"))
    assert launcher._cluster is fake
    assert seen == [
        K8sSettings(namespace="run-ns", installation="inst", run_job_image="img@sha256:1", run_job_namespace="run-ns")
    ]


def test_store_errors_and_foreign_handle_fallback(monkeypatch):
    class _Boom:
        def get_record(self, *args, **kwargs):
            raise OSError("disk gone")

    monkeypatch.setattr(job_launcher, "STORE", _Boom())
    assert job_launcher._terminal_record("r", "p") is None

    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    from fabrikant.k8s import manifests

    job_name = manifests.job_name("ghost")
    fake.jobs[job_name] = _job(job_name, "2", succeeded=1)
    monkeypatch.setattr(job_launcher, "STORE", type("S", (), {"get_record": lambda *a, **k: None})())
    outcome = launcher.wait(RunHandle("ghost", "p", "k8s-job"), 5)
    assert outcome is not None and outcome.status == "error"


def test_killed_job_books_interrupted_and_makes_retry_decision_once(monkeypatch):
    import time

    from fabrikant import retry_chains

    calls = []
    real = retry_chains.record_run_end

    def spy(project, record, projects=None):
        calls.append((project, record.get("status")))
        return real(project, record, projects)

    monkeypatch.setattr(retry_chains, "record_run_end", spy)
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request("p", "r-killed"))
    job_name = next(iter(fake.jobs))
    put_run(
        "p",
        {
            "id": "r-killed",
            "project": "p",
            "loop": "s",
            "status": "running",
            "trigger_key": "issue:o/r#1",
        },
    )
    assert STORE.run_lease_claim("p", "r-killed", "dead-host:1:x", time.time()) is True
    fake.jobs[job_name] = _job(job_name, "2", failed=1)
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "error"
    stored = STORE.get_record("r-killed", "p")
    assert stored is not None and stored["status"] == "error"
    assert stored["failure_kind"] == "interrupted"
    assert "r-killed" not in str(stored.get("error", "")) or job_name in stored["error"]
    assert STORE.run_lease("p", "r-killed") is None  # the dead owner's lease row is forgotten
    assert calls == [("p", "error")]
    again = launcher.wait(handle, 1)
    assert again is not None and again.status == "error"
    assert calls == [("p", "error")]  # booked and decided once


def test_killed_job_records_last_completed_and_inflight_step():
    """#788: the k8s reaper also names the step progress from the session log in the interrupted record."""
    from fabrikant import sessionlog
    from fabrikant.i18n import t

    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request("p", "r-step"))
    job_name = next(iter(fake.jobs))
    put_run("p", {"id": "r-step", "project": "p", "loop": "s", "status": "running"})
    lg = sessionlog.SessionLog("r-step", "p", "s")
    lg.start()
    lg.event("step_start", step_name="develop", step_type="agent")
    lg.event("step_done", step_name="develop", step_type="agent", status="pass")
    lg.event("step_start", step_name="test", step_type="shell")
    fake.jobs[job_name] = _job(job_name, "2", failed=1)

    outcome = launcher.wait(handle, 5)

    assert outcome is not None and outcome.status == "error"
    stored = STORE.get_record("r-step", "p")
    assert stored is not None
    assert stored["failure_kind"] == "interrupted"
    assert stored["error"] == (
        f"{t('k8s.launcher.job_interrupted', name=job_name)} — "
        f"{t('runs.interrupted_last_completed', step='develop')}; "
        f"{t('runs.interrupted_during', step='test')}"
    )


def test_killed_canceled_job_books_canceled_and_never_retries(projects_dir, tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from fabrikant import retry_chains
    from fabrikant.retry_chain_store import ChainState, ChainStore

    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {root}\nloops:\n  s:\n    retry: {{max: 3, backoff: [1m]}}\n"
        '    steps:\n      - {type: shell, cmd: "true"}\n'
    )
    now = datetime.now(UTC)
    chains = ChainStore()
    chains.create("p", "s", "issue:o/r#2", next_attempt_at=now, last_run_id="r0", now=now)
    assert chains.claim("p", "s", "issue:o/r#2", "r-cancel-kill", now) is True

    calls = []
    real = retry_chains.record_run_end

    def spy(project, record, projects=None):
        calls.append((project, record.get("status")))
        return real(project, record, projects)

    monkeypatch.setattr(retry_chains, "record_run_end", spy)
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request("p", "r-cancel-kill"))
    job_name = next(iter(fake.jobs))
    put_run(
        "p",
        {
            "id": "r-cancel-kill",
            "project": "p",
            "loop": "s",
            "status": "running",
            "trigger_key": "issue:o/r#2",
            "cancel_requested_at": "2026-12-18T00:00:00",
        },
    )
    fake.jobs[job_name] = _job(job_name, "2", failed=1)
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "canceled"
    stored = STORE.get_record("r-cancel-kill", "p")
    assert stored is not None and stored["status"] == "canceled" and "failure_kind" not in stored
    assert calls == [("p", "canceled")]
    chain = chains.get("p", "s", "issue:o/r#2")
    assert chain is not None and chain.state is ChainState.DISMISSED
    assert not chain.claimed_run_id and not chain.next_attempt_at  # no retry planned or claimed
    again = launcher.wait(handle, 1)
    assert again is not None and again.status == "canceled"
    assert calls == [("p", "canceled")]  # the retry decision is recorded once


def test_cancel_records_request_and_deletes_job_after_grace(monkeypatch):
    import time

    project, run_id = "p-cancel-grace", "r-cancel-grace"
    monkeypatch.setattr(job_launcher, "_CANCEL_GRACE_S", 0.02)
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request(project, run_id))
    job_name = next(iter(fake.jobs))
    put_run(project, {"id": run_id, "project": project, "loop": "s", "status": "running"})
    assert launcher.cancel(handle) is True
    stored = STORE.get_record(run_id, project)
    assert stored is not None and stored.get("cancel_requested_at")
    deadline = time.monotonic() + 2
    while job_name not in fake.deleted and time.monotonic() < deadline:
        time.sleep(0.01)
    assert job_name in fake.deleted
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "canceled"
    assert launcher.cancel(handle) is False  # terminal now
    assert launcher.cancel(RunHandle("missing", project, "k8s-job")) is False


def test_cancel_waits_for_just_started_record_and_handles_delete_error(monkeypatch):
    project, run_id = "p-cancel-wait", "r-cancel-wait"
    monkeypatch.setattr(job_launcher, "_CANCEL_GRACE_S", 0.0)
    # Warm the store first: on PostgreSQL the first access creates the schema and migrates it.
    assert STORE.get_record(run_id, project) is None
    delete_attempted = threading.Event()
    cleanup_threads: list[threading.Thread] = []

    class _FailingDeleteCluster(FakeCluster):
        def delete_job(self, name):
            cleanup_threads.append(threading.current_thread())
            delete_attempted.set()
            raise cluster.ClusterUnavailable("delete failed")

    fake = _FailingDeleteCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request(project, run_id))

    record_missing = threading.Event()
    record_written = threading.Event()
    real_request_cancel = cancellation.request_cancel

    def request_cancel(proj, rid, **kw):
        try:
            return real_request_cancel(proj, rid, **kw)
        except (RunStoreError, ValueError):
            record_missing.set()  # record not written yet: let the writer seed it, then retry
            raise

    def write_record():
        assert record_missing.wait(10)
        put_run(project, {"id": run_id, "project": project, "loop": "s", "status": "running"})
        record_written.set()

    monkeypatch.setattr(cancellation, "request_cancel", request_cancel)
    writer = threading.Thread(target=write_record, name="write-cancel-record")
    writer.start()
    try:
        assert launcher.cancel(handle) is True
    finally:
        writer.join(10)
    assert not writer.is_alive()
    assert record_written.is_set()
    assert (STORE.get_record(run_id, project) or {}).get("cancel_requested_at")
    # The cleanup thread fails to delete; the Job stays active until it ends.
    assert delete_attempted.wait(10)
    (cleanup,) = cleanup_threads
    assert cleanup.name == f"fabrikant-k8s-cancel-{run_id}"
    cleanup.join(10)
    assert not cleanup.is_alive()
    assert not fake.deleted


def test_adopt_by_run_id_label_and_fallback(monkeypatch):
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    launcher.start(_request("p", "r-adopt-label"))
    put_run("p", {"id": "r-adopt-label", "project": "p", "loop": "s", "status": "running"})
    restarted = K8sJobLauncher(_settings(), cast(Any, fake))
    adopted = restarted.adopt("r-adopt-label")
    assert adopted == RunHandle("r-adopt-label", "p", "k8s-job")
    assert ("p", "r-adopt-label") in restarted._active
    assert restarted.adopt("r-adopt-label") == adopted

    # Fallback for a duck-typed fake without list_jobs: read the canonical Job name.
    fallback = FakeCluster()
    fallback.list_jobs = None  # type: ignore[method-assign]
    fallback_launcher = K8sJobLauncher(_settings(), cast(Any, fallback))
    fallback_launcher.start(_request("p", "r-fallback"))
    put_run("p", {"id": "r-fallback", "project": "p", "loop": "s", "status": "running"})
    assert K8sJobLauncher(_settings(), cast(Any, fallback)).adopt("r-fallback") is not None

    # No live Job / ended Job / missing record / cluster error all yield None.
    put_run("p", {"id": "r-ended", "project": "p", "loop": "s", "status": "running"})
    assert restarted.adopt("r-ended") is None
    put_run("p", {"id": "r-terminal", "project": "p", "loop": "s", "status": "pass"})
    assert restarted.adopt("r-terminal") is None
    put_run("p", {"id": "r-noproject", "loop": "s", "status": "running"})
    assert restarted.adopt("r-noproject") is None
    put_run("p", {"id": "r-cluster-down", "project": "p", "loop": "s", "status": "running"})

    def boom(_selector):
        raise cluster.ClusterUnavailable("down")

    monkeypatch.setattr(fake, "list_jobs", boom)
    assert restarted.adopt("r-cluster-down") is None


def test_stop_uses_registered_callback_or_deletes_active_job():
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    called = []
    launcher.register_run("r-cb", lambda: called.append(1))
    assert launcher.stop("r-cb") is True and called == [1]
    launcher.unregister_run("r-cb")
    assert launcher.stop("r-cb") is False

    launcher.start(_request("p", "r-stop-job"))
    job_name = next(iter(fake.jobs))
    assert launcher.stop("r-stop-job") is True
    assert fake.deleted == [job_name]

    fake.delete_error = cluster.ClusterUnavailable("down")
    launcher2 = K8sJobLauncher(_settings(), cast(Any, fake))
    launcher2.start(_request("p", "r-stop-fail"))
    assert launcher2.stop("r-stop-fail") is False


def test_book_unbooked_tolerates_store_errors_and_nonterminal(monkeypatch):
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request("p", "r-store-err"))
    put_run("p", {"id": "r-store-err", "project": "p", "loop": "s", "status": "running"})

    class _Store:
        def get_record(self, *a, **k):
            return {"id": "r-store-err", "project": "p", "status": "running"}

        def reap(self, *a, **k):
            raise RuntimeError("unexpected")  # not RunStoreError/OSError: must surface

    monkeypatch.setattr(job_launcher, "STORE", _Store())
    job_name = next(iter(fake.jobs))
    fake.jobs[job_name] = _job(job_name, "2", failed=1)
    with pytest.raises(RuntimeError, match="unexpected"):
        launcher.wait(handle, 5)
    assert not launcher._active  # still cleaned up in _finish finally

    fake2 = FakeCluster()
    launcher2 = K8sJobLauncher(_settings(), cast(Any, fake2))
    handle2 = launcher2.start(_request("p", "r-store-err2"))
    put_run("p", {"id": "r-store-err2", "project": "p", "loop": "s", "status": "running"})
    job_name2 = next(iter(fake2.jobs))
    fake2.jobs[job_name2] = _job(job_name2, "2", failed=1)
    monkeypatch.setattr(job_launcher, "STORE", type("S", (), {"get_record": lambda *a, **k: None})())
    outcome = launcher2.wait(handle2, 5)
    assert outcome is not None and outcome.status == "error"


def test_book_unbooked_handles_store_race_and_nonterminal_record(monkeypatch):
    from fabrikant.runstore import RunStoreError

    running = {"id": "r-race", "project": "p", "status": "running"}
    passed = {"id": "r-race", "project": "p", "status": "pass"}

    class _RaceStore:
        calls = 0

        def get_record(self, *a, **k):
            self.calls += 1
            return running if self.calls <= 2 else passed

        def reap(self, *a, **k):
            raise RunStoreError("another process booked it")

    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request("p", "r-race"))
    job_name = next(iter(fake.jobs))
    fake.jobs[job_name] = _job(job_name, "2", failed=1)
    store = _RaceStore()
    monkeypatch.setattr(job_launcher, "STORE", store)
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "pass"
    assert store.calls == 3

    class _NonTerminalStore:
        def get_record(self, *a, **k):
            return {**running, "id": "r-nonterminal"}

        def reap(self, *a, **k):
            return {**running, "id": "r-nonterminal"}

    fake2 = FakeCluster()
    launcher2 = K8sJobLauncher(_settings(), cast(Any, fake2))
    handle2 = launcher2.start(_request("p", "r-nonterminal"))
    job_name2 = next(iter(fake2.jobs))
    fake2.jobs[job_name2] = _job(job_name2, "2", failed=1)
    monkeypatch.setattr(job_launcher, "STORE", _NonTerminalStore())
    outcome2 = launcher2.wait(handle2, 5)
    assert outcome2 is not None and outcome2.status == "error"


def test_book_unbooked_logs_retry_decision_error(monkeypatch):
    from fabrikant import retry_chains
    from fabrikant.runstore import RunStoreError

    def boom(*a, **k):
        raise RunStoreError("chain store down")

    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request("p", "r-chain-err"))
    put_run("p", {"id": "r-chain-err", "project": "p", "loop": "s", "status": "running"})
    job_name = next(iter(fake.jobs))
    fake.jobs[job_name] = _job(job_name, "2", failed=1)
    monkeypatch.setattr(retry_chains, "record_run_end", boom)
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "error"
    stored = STORE.get_record("r-chain-err", "p")
    assert stored is not None and stored["failure_kind"] == "interrupted"


def test_read_error_with_running_record_books_interrupted():
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request("p", "r-read-running"))
    put_run("p", {"id": "r-read-running", "project": "p", "loop": "s", "status": "running"})

    def gone_read(name):
        raise cluster.ClusterNotFound("404 not found")

    fake.read_job = gone_read
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "error"
    stored = STORE.get_record("r-read-running", "p")
    assert stored is not None and stored["failure_kind"] == "interrupted"
    assert not launcher._active


def test_non_not_found_cluster_error_never_books_a_running_run():
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request("p", "r-forbidden"))
    put_run("p", {"id": "r-forbidden", "project": "p", "loop": "s", "status": "running"})

    def forbidden(name):
        raise cluster.ClusterError("403 forbidden")

    fake.read_job = forbidden
    with pytest.raises(cluster.ClusterError, match="403"):
        launcher.wait(handle, 5)
    stored = STORE.get_record("r-forbidden", "p")
    assert stored is not None and stored["status"] == "running"
    assert ("p", "r-forbidden") in launcher._active

    fake2 = FakeCluster()
    launcher2 = K8sJobLauncher(_settings(), cast(Any, fake2))
    handle2 = launcher2.start(_request("p", "r-conflict-watch"))
    put_run("p", {"id": "r-conflict-watch", "project": "p", "loop": "s", "status": "running"})
    fake2.script = [cluster.ClusterError("409 conflict")]
    with pytest.raises(cluster.ClusterError, match="409"):
        launcher2.wait(handle2, 5)
    stored2 = STORE.get_record("r-conflict-watch", "p")
    assert stored2 is not None and stored2["status"] == "running"
    assert ("p", "r-conflict-watch") in launcher2._active


def test_not_found_foreign_handle_does_not_book_running_record():
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    put_run("p", {"id": "r-foreign", "project": "p", "loop": "s", "status": "running"})
    with pytest.raises(cluster.ClusterNotFound):
        launcher.wait(RunHandle("r-foreign", "p", "k8s-job"), 5)
    stored = STORE.get_record("r-foreign", "p")
    assert stored is not None and stored["status"] == "running"
    assert not launcher._active


def test_cancel_gives_up_when_active_run_ends_while_waiting(monkeypatch):
    project, run_id = "p-cancel-end", "r-cancel-end"
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request(project, run_id))
    entry = launcher._active[(project, run_id)]

    record_missing = threading.Event()
    real_request_cancel = cancellation.request_cancel

    def request_cancel(proj, rid, **kw):
        try:
            return real_request_cancel(proj, rid, **kw)
        except (RunStoreError, ValueError):
            record_missing.set()
            raise

    monkeypatch.setattr(cancellation, "request_cancel", request_cancel)

    def finish_entry():
        assert record_missing.wait(10)
        entry.finished.set()

    thread = threading.Thread(target=finish_entry, name="finish-cancel-entry")
    thread.start()
    try:
        assert launcher.cancel(handle) is False
    finally:
        thread.join(10)
    assert not thread.is_alive()
    assert launcher._active[(project, run_id)] is entry


def test_cancel_cleanup_skips_ended_gone_missing_and_finishing_jobs(monkeypatch):
    monkeypatch.setattr(job_launcher, "_CANCEL_GRACE_S", 0.0)

    class _InlineThread:
        def __init__(self, target: Callable[[], None], **kw):
            self._target = target

        def start(self):
            self._target()

    real_thread = threading.Thread
    monkeypatch.setattr(job_launcher.threading, "Thread", _InlineThread)

    def make_case(run_id):
        fake = FakeCluster()
        launcher = K8sJobLauncher(_settings(), cast(Any, fake))
        handle = launcher.start(_request("p", run_id))
        put_run("p", {"id": run_id, "project": "p", "loop": "s", "status": "running"})
        return fake, launcher, handle, next(iter(fake.jobs))

    fake, launcher, handle, job_name = make_case("r-clean-ended")
    fake.jobs[job_name] = _job(job_name, "2", succeeded=1)
    assert launcher.cancel(handle) is True
    assert not fake.deleted and job_name in fake.jobs

    fake, launcher, handle, job_name = make_case("r-clean-down")
    fake.read_job = lambda name: (_ for _ in ()).throw(cluster.ClusterUnavailable("down"))
    assert launcher.cancel(handle) is True
    assert fake.deleted == [job_name]

    fake, launcher, handle, job_name = make_case("r-clean-gone")
    fake.read_job = lambda name: (_ for _ in ()).throw(cluster.ClusterError("gone"))
    assert launcher.cancel(handle) is True
    assert fake.deleted == []

    fake, launcher, handle, job_name = make_case("r-clean-nodelete")
    fake.delete_job = None  # type: ignore[method-assign]
    assert launcher.cancel(handle) is True
    assert job_name in fake.jobs

    created = []

    class _CaptureThread:
        def __init__(self, target=None, **kw):
            self.thread = real_thread(target=target, **kw)
            created.append(self.thread)

        def start(self):
            self.thread.start()

    monkeypatch.setattr(job_launcher.threading, "Thread", _CaptureThread)
    monkeypatch.setattr(job_launcher, "_CANCEL_GRACE_S", 1.0)
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request("p", "r-clean-finish"))
    put_run("p", {"id": "r-clean-finish", "project": "p", "loop": "s", "status": "running"})
    entry = launcher._active[("p", "r-clean-finish")]
    assert launcher.cancel(handle) is True
    assert len(created) == 1
    assert launcher.cancel(handle) is True
    assert len(created) == 1  # cleanup already scheduled
    entry.finished.set()
    created[0].join(2)
    assert not fake.deleted
    assert STORE.get_record("r-clean-finish", "p") is not None


def test_cancel_preserves_existing_requester_audit_fields(monkeypatch):
    project, run_id = "p-cancel-audit", "r-cancel-audit"
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request(project, run_id))
    put_run(project, {"id": run_id, "project": project, "loop": "s", "status": "running"})
    cancellation.request_cancel(project, run_id, actor="ann", note="wrong deploy")
    before = STORE.get_record(run_id, project)
    assert before is not None
    scheduled = []
    monkeypatch.setattr(launcher, "_schedule_cancel_delete", lambda *args: scheduled.append(args))
    assert launcher.cancel(handle) is True
    assert len(scheduled) == 1 and scheduled[0][0] == handle
    after = STORE.get_record(run_id, project)
    assert after is not None
    assert after["cancel_requested_by"] == "ann"
    assert after["cancel_requested_note"] == "wrong deploy"
    assert after["cancel_requested_at"] == before["cancel_requested_at"]


def test_canceled_finish_deletes_the_run_job():
    project, run_id = "p-cancel-ended", "r-cancel-ended"
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
    handle = launcher.start(_request(project, run_id))
    job_name = next(iter(fake.jobs))
    put_run(
        project,
        {
            "id": run_id,
            "project": project,
            "loop": "s",
            "status": "running",
            "cancel_requested_at": "2026-12-18T00:00:00",
        },
    )
    fake.jobs[job_name] = _job(job_name, "2", succeeded=1)
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "canceled"
    assert job_name in fake.deleted
    assert not launcher._active

    # A failed delete is best effort: the canceled booking still wins.
    fake2 = FakeCluster()
    fake2.delete_error = cluster.ClusterUnavailable("delete failed")
    launcher2 = K8sJobLauncher(_settings(), cast(Any, fake2))
    handle2 = launcher2.start(_request(project, "r-cancel-ended-err"))
    job_name2 = next(iter(fake2.jobs))
    put_run(
        project,
        {
            "id": "r-cancel-ended-err",
            "project": project,
            "loop": "s",
            "status": "running",
            "cancel_requested_at": "2026-12-18T00:00:00",
        },
    )
    fake2.jobs[job_name2] = _job(job_name2, "2", succeeded=1)
    outcome2 = launcher2.wait(handle2, 5)
    assert outcome2 is not None and outcome2.status == "canceled"
    assert not launcher2._active
