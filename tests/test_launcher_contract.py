"""Contract tests for run-launcher adapters (ADR 0057 amendment, #165).

Every adapter registered below must pass the same run-level contract: start/wait,
cancel, adopt after a simulated restart, and booking exactly once by the core.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace as NS
from typing import Any, cast

import pytest

from fabrikant import engine, runstore
from fabrikant.k8s.job_launcher import K8sJobLauncher
from fabrikant.k8s.settings import K8sSettings
from fabrikant.launcher import InProcessLauncher, RunHandle, RunOutcome
from fabrikant.launcher.inprocess import run_request as run_loop_request
from fabrikant.runrequest import RUN_REQUEST_ENV, RunRequest
from fabrikant.runstore import STORE, RunStoreError


def _write_spec(projects_dir, tmp_path, name, steps_yaml):
    root = tmp_path / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    body = "\n".join("    " + line for line in steps_yaml.strip().splitlines())
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {root}\nloops:\n  s:\n    steps:\n{body}\n"
    )


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class _FakeJobApi:
    """Fake Kubernetes Job API: creating a Job runs its serialized request like the orchestrator pod."""

    def __init__(self):
        self.jobs = {}
        self.threads = {}
        self.lock = threading.Lock()

    def _set(self, name, job):
        with self.lock:
            if name in self.jobs:
                self.jobs[name] = job

    def create_job(self, manifest):
        name = manifest["metadata"]["name"]
        env = manifest["spec"]["template"]["spec"]["containers"][0]["env"]
        raw = next(item["value"] for item in env if item["name"] == RUN_REQUEST_ENV)
        request = RunRequest.from_json(raw.replace("$$", "$"))
        job = NS(metadata=NS(name=name, resource_version="1"), status=NS(succeeded=0, failed=0, conditions=[]))
        with self.lock:
            self.jobs[name] = job

        def run():
            try:
                run_loop_request(request)
            except Exception:  # noqa: BLE001 - fake pod ended; the Job status still reaches the watcher
                pass
            finally:
                self._set(
                    name,
                    NS(metadata=NS(name=name, resource_version="2"), status=NS(succeeded=1, failed=0, conditions=[])),
                )

        thread = threading.Thread(target=run, daemon=True, name=f"fake-k8s-job-{name}")
        self.threads[name] = thread
        thread.start()
        return job

    def read_job(self, name):
        with self.lock:
            if name not in self.jobs:
                from fabrikant.k8s import cluster

                raise cluster.ClusterNotFound("job not found")
            return self.jobs[name]

    def watch_job(self, name, version, remaining):
        deadline = time.monotonic() + remaining
        while True:
            job = self.read_job(name)
            if job.status.succeeded or job.status.failed or time.monotonic() >= deadline:
                yield job
                return
            time.sleep(0.02)

    def delete_job(self, name):
        with self.lock:
            self.jobs.pop(name, None)


@pytest.fixture(params=["inprocess", "k8s-job"])
def launcher_factory(request):
    created = []
    if request.param == "k8s-job":
        settings = K8sSettings(namespace="ns", installation="inst", run_job_image="img@sha256:1")
        api = _FakeJobApi()

        def make_k8s():
            launcher = K8sJobLauncher(settings, cast(Any, api))
            created.append((launcher, None))
            return launcher

        yield make_k8s
    else:

        def make():
            pool = engine._WorkerPool(2)
            launcher = InProcessLauncher(pool_factory=lambda: pool, pool_or_none=lambda: pool)
            created.append((launcher, pool))
            return launcher

        yield make
    for launcher, pool in created:
        launcher.shutdown(timeout=0.1)
        if pool is not None:
            pool.shutdown()


def _request(project: str, *, run_id: str) -> RunRequest:
    return RunRequest(project=project, loop="s", trigger="manual", run_id=run_id)


def test_start_and_wait_passes_and_books_once(launcher_factory, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, "contract_pass", "- name: one\n  type: shell\n  cmd: echo hello\n")
    launcher = launcher_factory()
    request = _request("contract_pass", run_id="r-pass")
    assert RunRequest.from_json(request.to_json()) == request  # serialized form is exercised

    handle = launcher.start(request)
    outcome = launcher.wait(handle, 10)
    assert outcome is not None
    assert outcome.status == "pass"
    assert outcome.run_id == "r-pass"
    stored = STORE.get_record("r-pass", "contract_pass")
    assert stored is not None and stored["status"] == "pass"
    assert [s["status"] for s in stored["steps"]] == ["pass"]
    assert not launcher._active  # outcome consumed -> no retained in-memory entry
    # The second wait has no local outcome, so it reads the booked record from the store.
    finished = stored.get("finished")
    again = launcher.wait(handle, 1)
    assert again is not None and again.status == "pass"
    after = STORE.get_record("r-pass", "contract_pass")
    assert after is not None and after.get("finished") == finished
    assert [s["status"] for s in after["steps"]] == ["pass"]


def test_cancel_running_run_books_canceled_once(launcher_factory, projects_dir, tmp_path):
    started = tmp_path / "started"
    _write_spec(
        projects_dir,
        tmp_path,
        "contract_cancel",
        f"- name: long\n  type: shell\n  timeout: 20\n  cmd: touch {started}; sleep 30\n",
    )
    launcher = launcher_factory()
    handle = launcher.start(_request("contract_cancel", run_id="r-cancel"))
    assert _wait(started.exists), "shell step did not start"

    assert launcher.cancel(handle) is True
    outcome = launcher.wait(handle, 10)
    assert outcome is not None and outcome.status == "canceled"
    stored = STORE.get_record("r-cancel", "contract_cancel")
    assert stored is not None and stored["status"] == "canceled"
    assert "failure_kind" not in stored
    finished = stored.get("finished")
    assert launcher.cancel(handle) is False  # already terminal; nothing booked twice
    after = STORE.get_record("r-cancel", "contract_cancel")
    assert after is not None and after["status"] == "canceled"
    assert after.get("finished") == finished
    assert not launcher._active


def test_adopt_after_simulated_restart(launcher_factory, projects_dir, tmp_path):
    started = tmp_path / "restart-started"
    _write_spec(
        projects_dir,
        tmp_path,
        "contract_adopt",
        f"- name: wait\n  type: shell\n  timeout: 20\n  cmd: touch {started}; sleep 30\n",
    )
    first = launcher_factory()
    first.start(_request("contract_adopt", run_id="r-adopt"))
    assert _wait(started.exists), "shell step did not start"

    restarted = launcher_factory()
    assert not restarted._active  # a fresh process has no in-memory entry
    adopted = restarted.adopt("r-adopt")
    assert adopted is not None and adopted.run_id == "r-adopt"
    assert adopted.launcher == restarted.name
    assert restarted.cancel(adopted) is True
    outcome = restarted.wait(adopted, 10)
    assert outcome is not None and outcome.status == "canceled"


def test_adopt_unknown_and_finished_returns_none(launcher_factory, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, "contract_none", "- name: one\n  type: shell\n  cmd: 'true'\n")
    launcher = launcher_factory()
    assert launcher.adopt("does-not-exist") is None
    handle = launcher.start(_request("contract_none", run_id="r-done"))
    outcome = launcher.wait(handle, 10)
    assert outcome is not None and outcome.status == "pass"
    assert not launcher._active
    assert launcher.adopt("r-done") is None


def test_runner_error_and_non_dict_outcome_do_not_book(tmp_path):
    from types import SimpleNamespace

    def boom(_request):
        raise RuntimeError("boom")

    pool = engine._WorkerPool(1)
    launcher = InProcessLauncher(pool_factory=lambda: pool, pool_or_none=lambda: pool, runner=boom)
    try:
        handle = launcher.start(_request("contract_err", run_id="r-err"))
        outcome = launcher.wait(handle, 5)
        assert outcome is not None and outcome.status == "error"
        assert outcome.record == {"id": "r-err", "error": "boom"}
        assert STORE.get_record("r-err", "contract_err") is None
        assert not launcher._active
    finally:
        launcher.shutdown(timeout=0.1)
        pool.shutdown()

    pool2 = engine._WorkerPool(1)
    launcher2 = InProcessLauncher(
        pool_factory=lambda: pool2,
        pool_or_none=lambda: pool2,
        runner=lambda _request: SimpleNamespace(status="pass"),
    )
    try:
        handle = launcher2.start(_request("contract_obj", run_id="r-obj"))
        outcome = launcher2.wait(handle, 5)
        assert outcome is not None and outcome.status == "pass" and outcome.record is None
        assert not launcher2._active
    finally:
        launcher2.shutdown(timeout=0.1)
        pool2.shutdown()


def test_start_submit_failure_cleans_active_entry():
    def fail_pool():
        raise RuntimeError("no pool")

    launcher = InProcessLauncher(pool_factory=fail_pool, pool_or_none=lambda: None)
    with pytest.raises(RuntimeError, match="no pool"):
        launcher.start(_request("contract_submit", run_id="r-submit-fail"))
    assert not launcher._active


def test_wait_polls_store_for_adopted_foreign_run_and_timeout():
    from helpers import put_run

    from fabrikant.launcher import RunHandle

    launcher = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    put_run("contract_poll", {"id": "r-foreign-running", "status": "running", "loop": "s"})
    handle = RunHandle("r-foreign-running", "contract_poll", "inprocess")
    assert launcher.wait(handle, 0.02) is None
    put_run("contract_poll", {"id": "r-foreign-done", "status": "pass", "loop": "s"})
    outcome = launcher.wait(RunHandle("r-foreign-done", "contract_poll"), 1)
    assert outcome is not None and outcome.status == "pass"


def test_cancel_unknown_run_returns_false():
    launcher = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    from fabrikant.launcher import RunHandle

    assert launcher.cancel(RunHandle("no-such-run", "contract_missing")) is False


def test_adopt_requires_live_lease_for_running_record():
    from helpers import put_run

    launcher = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    put_run("contract_lease", {"id": "r-no-lease", "status": "running", "loop": "s"})
    assert launcher.adopt("r-no-lease") is None


@pytest.mark.parametrize("error", [RunStoreError("store down"), OSError("disk gone")])
def test_store_error_is_treated_as_unknown(monkeypatch, error):
    class _Boom:
        def get_record(self, *args, **kwargs):
            raise error

    monkeypatch.setattr(runstore, "STORE", _Boom())
    launcher = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    assert launcher.adopt("r-any") is None
    assert launcher.wait(RunHandle("r-any", "contract_boom"), 0.01) is None


def test_load_record_does_not_hide_unexpected_errors(monkeypatch):
    class _Boom:
        def get_record(self, *args, **kwargs):
            raise RuntimeError("programming error")

    monkeypatch.setattr(runstore, "STORE", _Boom())
    launcher = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    with pytest.raises(RuntimeError, match="programming error"):
        launcher.adopt("r-any")


def test_cancel_keeps_the_existing_requesters_audit_fields():
    from helpers import put_run

    from fabrikant import cancellation

    put_run("contract_audit", {"id": "r-cancel-audit", "project": "contract_audit", "loop": "s", "status": "running"})
    cancellation.request_cancel("contract_audit", "r-cancel-audit", actor="ann", note="wrong deploy")
    before = STORE.get_record("r-cancel-audit", "contract_audit")
    assert before is not None
    launcher = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    assert launcher.cancel(RunHandle("r-cancel-audit", "contract_audit", launcher.name)) is True
    after = STORE.get_record("r-cancel-audit", "contract_audit")
    assert after is not None
    assert after["cancel_requested_by"] == "ann"
    assert after["cancel_requested_note"] == "wrong deploy"
    assert after["cancel_requested_at"] == before["cancel_requested_at"]


def test_cancel_before_record_exists_waits_for_just_started_run():
    from helpers import put_run

    started = time.monotonic()

    def runner(req):
        # Simulate the startup window before engine.run_loop has written the run record.
        time.sleep(0.1)
        put_run("contract_early", {"id": req.run_id, "status": "running", "loop": "s"})
        assert _wait(lambda: bool((STORE.get_record(req.run_id, "contract_early") or {}).get("cancel_requested_at")))
        return {"id": req.run_id, "project": "contract_early", "status": "canceled"}

    pool = engine._WorkerPool(1)
    launcher = InProcessLauncher(pool_factory=lambda: pool, pool_or_none=lambda: pool, runner=runner)
    try:
        handle = launcher.start(_request("contract_early", run_id="r-early"))
        assert launcher.cancel(handle) is True  # retries until the record appears
        assert time.monotonic() - started >= 0.1
        outcome = launcher.wait(handle, 5)
        assert outcome is not None and outcome.status == "canceled"
        assert (STORE.get_record("r-early", "contract_early") or {}).get("cancel_requested_at")
        assert not launcher._active
    finally:
        launcher.shutdown(timeout=0.1)
        pool.shutdown()


def test_cancel_gives_up_when_no_record_appears(monkeypatch):
    from fabrikant.launcher import inprocess

    monkeypatch.setattr(inprocess, "_CANCEL_RECORD_WAIT_S", 0.05)
    release = threading.Event()

    def runner(_req):
        release.wait(2)
        return {"id": "r-never", "status": "pass"}

    pool = engine._WorkerPool(1)
    launcher = InProcessLauncher(pool_factory=lambda: pool, pool_or_none=lambda: pool, runner=runner)
    try:
        handle = launcher.start(_request("contract_never", run_id="r-never"))
        assert launcher.cancel(handle) is False
    finally:
        release.set()
        launcher.shutdown(timeout=0.5)
        pool.shutdown()


def test_wait_timeout_returns_none(launcher_factory, projects_dir, tmp_path):
    _write_spec(
        projects_dir,
        tmp_path,
        "contract_timeout",
        "- name: slow\n  type: shell\n  timeout: 20\n  cmd: sleep 30\n",
    )
    launcher = launcher_factory()
    handle = launcher.start(_request("contract_timeout", run_id="r-timeout"))
    assert launcher.wait(handle, 0.05) is None
    launcher.cancel(handle)
    assert launcher.wait(handle, 5) is not None
    assert not launcher._active


def test_cancel_queued_run_books_canceled_directly():
    from helpers import put_run

    put_run("contract_queued", {"id": "r-queued", "project": "contract_queued", "loop": "s", "status": "queued"})
    launcher = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    handle = RunHandle("r-queued", "contract_queued", launcher.name)
    assert launcher.cancel(handle) is True
    stored = STORE.get_record("r-queued", "contract_queued")
    assert stored is not None and stored["status"] == "canceled"
    assert stored["finished"]
    assert stored["cancel_requested_at"]
    outcome = launcher.wait(handle, 1)
    assert outcome is not None and outcome.status == "canceled"
    assert not launcher._active


def test_wait_and_cancel_honour_handle_launcher():
    from helpers import put_run

    started = threading.Event()
    release = threading.Event()

    def runner(req):
        started.set()
        assert release.wait(5)
        return {"id": req.run_id, "project": req.project, "status": "pass"}

    pool = engine._WorkerPool(1)
    launcher = InProcessLauncher(pool_factory=lambda: pool, pool_or_none=lambda: pool, runner=runner)
    try:
        handle = launcher.start(_request("contract_foreign", run_id="r-foreign"))
        assert started.wait(2)
        put_run("contract_foreign", {"id": "r-foreign", "project": "contract_foreign", "status": "pass"})
        foreign = RunHandle("r-foreign", "contract_foreign", "elsewhere")
        outcome = launcher.wait(foreign, 1)
        assert outcome is not None and outcome.status == "pass"  # store, not local state
        assert launcher.wait(handle, 0.05) is None  # local start still running
        release.set()
        local = launcher.wait(handle, 5)
        assert local is not None and local.status == "pass"
    finally:
        release.set()
        launcher.shutdown(timeout=0.1)
        pool.shutdown()

    started2 = threading.Event()
    release2 = threading.Event()

    def runner2(_req):
        started2.set()
        assert release2.wait(5)
        return {"id": "r-foreign-cancel", "status": "pass"}

    pool2 = engine._WorkerPool(1)
    launcher2 = InProcessLauncher(pool_factory=lambda: pool2, pool_or_none=lambda: pool2, runner=runner2)
    try:
        handle2 = launcher2.start(_request("contract_foreign", run_id="r-foreign-cancel"))
        assert started2.wait(2)
        t0 = time.monotonic()
        assert launcher2.cancel(RunHandle("r-foreign-cancel", "contract_foreign", "elsewhere")) is False
        assert time.monotonic() - t0 < 1  # no local retry window for a foreign handle
        release2.set()
        assert launcher2.wait(handle2, 5) is not None
    finally:
        release2.set()
        launcher2.shutdown(timeout=0.1)
        pool2.shutdown()


def test_nested_start_in_submitted_work_runs_inline_and_does_not_deadlock():
    """A work item invoked on a caller thread that then starts a run must run it inline."""
    jobs: list = []
    launcher = InProcessLauncher(
        pool_factory=lambda: type("P", (), {"submit": staticmethod(jobs.append)})(),
        pool_or_none=lambda: None,
        runner=lambda req: {"id": req.run_id, "project": req.project, "status": "pass"},
    )
    outcome: dict = {}
    done = threading.Event()

    def work():
        handle = launcher.start(_request("contract_nested", run_id="r-nested"))
        outcome["value"] = launcher.wait(handle, 5)
        done.set()

    launcher.submit(work)
    assert len(jobs) == 1
    runner = threading.Thread(target=jobs[0], daemon=True)
    runner.start()
    runner.join(2)
    assert done.is_set(), "nested start deadlocked in wait()"
    assert outcome["value"] is not None and outcome["value"].status == "pass"
    assert not launcher._active


def test_start_and_priority_after_shutdown_raise_and_submit_is_dropped():
    pool = engine._WorkerPool(1)
    launcher = InProcessLauncher(pool_factory=lambda: pool, pool_or_none=lambda: pool)
    launcher.shutdown(timeout=0.1)
    with pytest.raises(RuntimeError):
        launcher.start(_request("contract_closed", run_id="r-closed"))
    assert not launcher._active
    with pytest.raises(RuntimeError):
        launcher.submit_priority(lambda: None)
    ran = threading.Event()
    launcher.submit(ran.set)
    assert not ran.wait(0.2)
    pool.shutdown()


def test_shutdown_unblocks_wait_for_dropped_queued_run():
    started = threading.Event()
    release = threading.Event()

    def runner(req):
        if req.run_id == "r-first":
            started.set()
            assert release.wait(5)
        return {"id": req.run_id, "project": req.project, "status": "pass"}

    pool = engine._WorkerPool(1)
    launcher = InProcessLauncher(pool_factory=lambda: pool, pool_or_none=lambda: pool, runner=runner)
    outcome: dict[str, RunOutcome | None] = {}
    try:
        first = launcher.start(_request("contract_shutdown", run_id="r-first"))
        assert started.wait(2)
        second = launcher.start(_request("contract_shutdown", run_id="r-second"))
        assert len(launcher._active) == 2
        launcher.shutdown(timeout=0.1)

        waiter = threading.Thread(target=lambda: outcome.setdefault("second", launcher.wait(second, None)), daemon=True)
        waiter.start()
        waiter.join(2)
        assert not waiter.is_alive(), "wait(handle, None) blocked after shutdown"
        dropped = outcome["second"]
        assert dropped is not None and dropped.status == "error"
        assert len(launcher._active) == 1  # the dropped entry was consumed and popped

        release.set()
        first_outcome = launcher.wait(first, 5)
        assert first_outcome is not None and first_outcome.status == "pass"
        assert not launcher._active
    finally:
        release.set()
        launcher.shutdown(timeout=0.1)
        pool.shutdown()
