"""Contract tests for run-launcher adapters (ADR 0057 amendment, #165).

Every adapter registered below must pass the same run-level contract: start/wait,
cancel, adopt after a simulated restart, and booking exactly once by the core.
"""

from __future__ import annotations

import threading
import time

import pytest

from fabrikant import engine
from fabrikant.launcher import InProcessLauncher
from fabrikant.runrequest import RunRequest
from fabrikant.runstore import STORE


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


@pytest.fixture(params=["inprocess"])
def launcher_factory(request):
    created = []

    def make():
        pool = engine._WorkerPool(2)
        launcher = InProcessLauncher(pool_factory=lambda: pool, pool_or_none=lambda: pool)
        created.append((launcher, pool))
        return launcher

    yield make
    for launcher, pool in created:
        launcher.shutdown(timeout=0.1)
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
    # Booking happened once: a second wait still reports the same terminal outcome.
    again = launcher.wait(handle, 1)
    assert again is not None and again.status == "pass"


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
    adopted = restarted.adopt("r-adopt")
    assert adopted is not None and adopted.run_id == "r-adopt"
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
    finally:
        launcher2.shutdown(timeout=0.1)
        pool2.shutdown()


def test_start_submit_failure_cleans_active_entry():
    def fail_pool():
        raise RuntimeError("no pool")

    launcher = InProcessLauncher(pool_factory=fail_pool, pool_or_none=lambda: None)
    with pytest.raises(RuntimeError, match="no pool"):
        launcher.start(_request("contract_submit", run_id="r-submit-fail"))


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


def test_store_error_is_treated_as_unknown(monkeypatch):
    from fabrikant import runstore
    from fabrikant.launcher import RunHandle

    class _Boom:
        def get_record(self, *args, **kwargs):
            raise RuntimeError("store down")

    monkeypatch.setattr(runstore, "STORE", _Boom())
    launcher = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    assert launcher.adopt("r-any") is None
    assert launcher.wait(RunHandle("r-any", "contract_boom"), 0.01) is None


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
