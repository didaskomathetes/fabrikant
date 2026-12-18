"""Kubernetes Job launcher (#651): start/wait, watch expiry and reconnect, registry selection."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from types import SimpleNamespace as NS
from typing import Any, cast

import pytest
from helpers import put_run

from fabrikant import run_lease
from fabrikant.k8s import cluster, job_launcher
from fabrikant.k8s.job_launcher import K8sJobLauncher, job_ended
from fabrikant.k8s.settings import K8sSettings
from fabrikant.launcher import RunHandle, RunLauncher, create_launcher, known_launchers
from fabrikant.launcher.inprocess import run_request as run_loop_request
from fabrikant.runrequest import RUN_REQUEST_ENV, RunRequest
from fabrikant.runstore import STORE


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
        self.watches: list[tuple[str, str]] = []
        self.script: list[list[Any] | BaseException] = []
        self.on_create: Callable[[dict[str, Any]], None] | None = None
        self.delete_error: Exception | None = None

    def create_job(self, manifest):
        self.created.append(manifest)
        name = manifest["metadata"]["name"]
        job = _job(name, "1")
        self.jobs[name] = job
        if self.on_create is not None:
            self.on_create(manifest)
        return job

    def delete_job(self, name):
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(name)
        self.jobs.pop(name, None)

    def read_job(self, name):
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
    monkeypatch.setattr(job_launcher.time, "sleep", sleeps.append)
    fake = FakeCluster()
    launcher = K8sJobLauncher(_settings(), cast(Any, fake))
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
        raise cluster.ClusterError("404 not found")

    fake.read_job = gone_read
    outcome = launcher.wait(handle, 5)
    assert outcome is not None and outcome.status == "pass"
    assert not launcher._active

    fake2 = FakeCluster()
    launcher2 = K8sJobLauncher(_settings(), cast(Any, fake2))
    handle2 = launcher2.start(_request("p", "r-watch-gone"))
    fake2.script = [cluster.ClusterError("run Job deleted")]
    with pytest.raises(cluster.ClusterError, match="deleted"):
        launcher2.wait(handle2, 5)

    fake3 = FakeCluster()
    launcher3 = K8sJobLauncher(_settings(), cast(Any, fake3))
    handle3 = launcher3.start(_request("p", "r-watch-terminal"))
    put_run("p", {"id": "r-watch-terminal", "project": "p", "status": "pass", "loop": "s"})
    fake3.script = [cluster.ClusterError("run Job deleted")]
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
    def __init__(self, *, fail=None, fail_delete=None):
        self.fail = fail
        self.fail_delete = fail_delete
        self.created = []
        self.deleted = []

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

    def list_namespaced_job(self, *a, **k):
        return None


def test_cluster_job_methods_map_errors_and_watch_events(monkeypatch):
    from kubernetes.client.exceptions import ApiException

    batch = _BatchApi()
    c = cluster.Cluster(cast(Any, NS()), "ns", cast(Any, batch))
    created = c.create_job({"metadata": {"name": "j"}})
    assert created.metadata.name == "j" and c.read_job("j").metadata.resource_version == "7"
    c.delete_job("j")
    assert batch.deleted == [("ns", "j")]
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
    with pytest.raises(cluster.ClusterError, match="j"):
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
