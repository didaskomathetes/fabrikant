"""Runs on the Kubernetes launcher, end to end against a fake cluster whose pods are real processes (ADR 0073)."""

from __future__ import annotations

import contextlib
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from k8s_fake import FakeCluster

from fabrikant import config, engine, runstore, sessionlog
from fabrikant.failures import SetupError
from fabrikant.k8s import broker
from fabrikant.k8s.cluster import JobState
from fabrikant.k8s.launcher import KubernetesLauncher, RunSupervisor
from fabrikant.k8s.manifests import ANNOTATION_CANCEL, worker_job
from fabrikant.k8s.settings import RunnerSettings
from fabrikant.launcher import RunRequest
from fabrikant.runs import get_run, get_run_log, reap_orphaned_runs

SECRET = "s3cr3t-value-for-the-run-pod"
LOOPS = {
    "shell": {
        "steps": [
            {"name": "write", "type": "shell", "cmd": 'echo "token is $RUN_API_TOKEN"; echo hello > result.txt'},
            {"name": "script", "type": "shell", "cmd": "sh scripts/helper.sh"},
        ]
    },
    "failing": {"steps": [{"name": "boom", "type": "shell", "cmd": "echo bad >&2; exit 3"}]},
    "slow": {"steps": [{"name": "wait", "type": "shell", "cmd": "echo started; sleep 60"}]},
    "agent": {
        "steps": [
            {
                "name": "develop",
                "type": "agent",
                "backend": "claude_code",
                "model": "m",
                "prompt_file": "prompts/dev.md",
            },
            {
                "name": "test",
                "type": "shell",
                "sandboxed": True,
                "cmd": 'grep -q "answer = 42" app.py && echo "tests green"; echo "pwd=$(pwd)"; echo made > made.txt',
            },
            {"name": "check", "type": "shell", "cmd": "cat app.py made.txt"},
        ]
    },
    "gated": {
        "steps": [
            {"name": "work", "type": "shell", "cmd": "echo hello > result.txt"},
            {"name": "ask", "type": "shell", "cmd": "true", "approval": True},
        ]
    },
    "gated_plain": {"steps": [{"name": "ask", "type": "shell", "cmd": "true", "approval": True}]},
    "failing_approval": {"steps": [{"name": "esc", "type": "escalation"}]},
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def project(tmp_path, monkeypatch, projects_dir, runs_dir):
    """A project with a repository whose origin is a local bare repository."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    root = tmp_path / "root"
    subprocess.run(["git", "clone", "-q", str(origin), str(root)], check=True, capture_output=True)
    _git(root, "config", "user.name", "t")
    _git(root, "config", "user.email", "t@example.com")
    (root / "README.md").write_text("demo\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    _git(root, "push", "-q", "origin", "main")
    (projects_dir / "scripts").mkdir()
    (projects_dir / "scripts" / "helper.sh").write_text("echo from-the-helper\n")
    (projects_dir / "prompts").mkdir()
    (projects_dir / "prompts" / "dev.md").write_text("You are the developer.\n")
    spec = {"name": "demo", "root": str(root), "repo": {"branch": "main"}, "loops": LOOPS}
    (projects_dir / "demo.fabrikant.yaml").write_text(yaml.safe_dump(spec))
    return root


@pytest.fixture
def cluster(tmp_path):
    fake = FakeCluster(tmp_path / "cluster")
    yield fake
    fake.close()


def _settings(**overrides) -> RunnerSettings:
    values = {
        "namespace": "runs",
        "workerImage": "img/worker",
        "sandboxImage": "img/sandbox",
        "pollIntervalSeconds": 0.1,
        "startupTimeoutSeconds": 20,
        "runTimeoutSeconds": 60,
        "resultRetentionSeconds": 20,
        "env": {"RUN_API_TOKEN": SECRET},
    }
    return RunnerSettings.from_mapping({**values, **overrides})


def _launcher(cluster, settings=None, monkeypatch=None) -> KubernetesLauncher:
    launcher = KubernetesLauncher(
        engine._get_run_pool, lambda: None, settings or _settings(), cluster, layout=cluster.layout
    )
    if monkeypatch:
        monkeypatch.setattr(engine, "_launcher", launcher)
    return launcher


def _wait(condition, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while not (value := condition()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)
    return value


@pytest.mark.run_stores
def test_shell_run_is_executed_in_a_job_and_imported(project, cluster):
    launcher = _launcher(cluster)
    record = launcher.execute(RunRequest("demo", "shell", run_id="r-1", actor="alice", note="n"))

    assert record["status"] == "pass", record
    stored = get_run("r-1", "demo")
    assert stored is not None
    assert stored["status"] == "pass"
    assert stored["started_by"] == "alice"
    assert [s["status"] for s in stored["steps"]] == ["pass", "pass"]
    assert stored["steps"][1]["summary"] == "from-the-helper"
    log = get_run_log("r-1", "demo")
    assert log is not None
    assert stored["steps"][0]["summary"] == "token is [REDACTED]"
    assert SECRET not in log + str(stored)
    assert "■ PASS" in log
    dump = sessionlog.session_log_dump("r-1")
    assert [e["kind"] for e in dump["events"]].count("step_done") == 2
    assert {c["step_name"] for c in dump["checkpoints"]} == {"write", "script"}
    # The code result: a bundle next to the record, and a ref in the server's repository.
    bundle = config.RUNS_DIR / "demo" / "r-1.bundle"
    assert bundle.is_file()
    assert _git(project, "show", "refs/fabrikant/runs/r-1:result.txt") == "hello"
    assert [a["kind"] for a in dump["artifacts"]] == ["git-bundle"]
    assert not cluster.jobs, "the Job is deleted after the import"
    assert _git(project, "status", "--porcelain") == ""


def test_a_second_dispatch_of_an_ended_run_changes_nothing(project, cluster):
    launcher = _launcher(cluster)
    launcher.execute(RunRequest("demo", "shell", run_id="r-1"))
    events = len(sessionlog.session_log_dump("r-1")["events"])
    log = get_run_log("r-1", "demo")

    again = launcher.execute(RunRequest("demo", "shell", run_id="r-1"))

    assert again["status"] == "pass"
    assert len(sessionlog.session_log_dump("r-1")["events"]) == events
    assert get_run_log("r-1", "demo") == log
    assert not cluster.jobs


def test_failing_step_ends_the_run_as_fail(project, cluster):
    record = _launcher(cluster).execute(RunRequest("demo", "failing", run_id="r-f"))
    assert record["status"] == "fail", record.get("error")
    assert record["failure_kind"] == "unknown"
    assert "bad" in record["steps"][0]["output"]
    assert not (config.RUNS_DIR / "demo" / "r-f.bundle").exists()


def test_agent_and_sandboxed_steps_run_in_separate_pods(project, cluster):
    record = _launcher(cluster).execute(RunRequest("demo", "agent", run_id="r-a"))

    assert record["status"] == "pass", (record, get_run_log("r-a", "demo"))
    outputs = {s["name"]: s["summary"] for s in record["steps"]}
    assert outputs["test"] == f"pwd={cluster.layout.work}/repo"
    assert outputs["check"] == "made", "sandbox changes come back into the run pod's worktree"
    assert len(cluster.created_pods) == 2
    for pod in cluster.created_pods:
        assert pod["spec"]["automountServiceAccountToken"] is False
        assert "envFrom" not in pod["spec"]["containers"][0]
        assert "env" not in pod["spec"]["containers"][0], "nothing of the run pod's environment is copied"
    assert not cluster.pods, "sandbox pods are deleted"
    assert _git(project, "show", "refs/fabrikant/runs/r-a:app.py") == "answer = 42"


def test_sandbox_pod_that_cannot_be_created_fails_the_step(project, cluster, monkeypatch):
    monkeypatch.setattr(broker, "ERROR_WINDOW_S", 0.0)
    cluster.fail_next["create_pod"] = 99
    record = _launcher(cluster).execute(RunRequest("demo", "agent", run_id="r-s"))
    assert record["status"] == "fail" or record["status"] == "error"
    assert "sandbox pod" in (get_run_log("r-s", "demo") or "")


def test_cancel_keeps_the_partial_results_and_ends_the_run(project, cluster, monkeypatch):
    launcher = _launcher(cluster, monkeypatch=monkeypatch)
    result: dict = {}
    thread = threading.Thread(target=lambda: result.update(launcher.execute(RunRequest("demo", "slow", run_id="r-c"))))
    thread.start()
    _wait(lambda: "sleep 60" in (get_run_log("r-c", "demo") or ""))

    engine.cancel_run("r-c", "demo", actor="user:bob")
    thread.join(30)

    assert not thread.is_alive()
    assert result["status"] == "error"
    assert "user:bob" in result["error"]
    assert result["failure_kind"] == "unknown", "a cancelled run is never retried automatically"
    assert "$ echo started; sleep 60" in (get_run_log("r-c", "demo") or "")
    assert not cluster.jobs
    with pytest.raises(engine.CancelError, match="r-c"):
        engine.cancel_run("r-c", "demo")


def test_cancel_unknown_run(runs_dir):
    with pytest.raises(engine.CancelError) as e:
        engine.cancel_run("nope")
    assert e.value.not_found


def test_run_pod_that_never_starts_times_out(project, cluster):
    cluster.run_worker = False
    cluster.pod_phase = "Pending"
    record = _launcher(cluster, _settings(startupTimeoutSeconds=0.5)).execute(RunRequest("demo", "shell", run_id="r-p"))
    assert record["status"] == "error"
    assert record["failure_kind"] == "environment"
    assert "phase Pending" in record["error"]
    assert not cluster.jobs


def test_run_timeout(project, cluster):
    settings = _settings(startupTimeoutSeconds=10, runTimeoutSeconds=2)
    record = _launcher(cluster, settings).execute(RunRequest("demo", "slow", run_id="r-t"))
    assert record["status"] == "error"
    assert "2s" in record["error"] and record["failure_kind"] == "unknown"


def test_run_pod_that_dies_is_an_interrupted_run(project, cluster):
    launcher = _launcher(cluster)
    result: dict = {}
    thread = threading.Thread(target=lambda: result.update(launcher.execute(RunRequest("demo", "slow", run_id="r-d"))))
    thread.start()
    _wait(lambda: "sleep 60" in (get_run_log("r-d", "demo") or ""))
    next(iter(cluster.jobs.values()))["process"].kill()
    thread.join(30)
    assert result["status"] == "error"
    assert result["failure_kind"] == "interrupted"


def test_deleted_job_is_an_interrupted_run(project, cluster):
    launcher = _launcher(cluster)
    result: dict = {}
    thread = threading.Thread(target=lambda: result.update(launcher.execute(RunRequest("demo", "slow", run_id="r-g"))))
    thread.start()
    _wait(lambda: "sleep 60" in (get_run_log("r-g", "demo") or ""))
    cluster.delete_job(next(iter(cluster.jobs)))
    thread.join(30)
    assert result["failure_kind"] == "interrupted"


def test_transient_api_errors_are_ridden_out(project, cluster):
    cluster.fail_next.update(exec=0, get_job=0)
    launcher = _launcher(cluster)
    original = cluster.exec
    calls = {"n": 0}

    def flaky(pod, container, argv, stdin=b""):
        if argv[-2:-1] == ["poll"]:
            calls["n"] += 1
            if calls["n"] in (1, 3):
                from fabrikant.k8s.cluster import ClusterError

                raise ClusterError("temporarily unavailable")
        return original(pod, container, argv, stdin)

    cluster.exec = flaky
    assert launcher.execute(RunRequest("demo", "shell", run_id="r-x"))["status"] == "pass"


def test_job_creation_failure(project, cluster):
    cluster.fail_next["create_job"] = 1
    record = _launcher(cluster).execute(RunRequest("demo", "shell", run_id="r-j"))
    assert record["status"] == "error"
    assert "create_job" in record["error"]
    assert record["failure_kind"] == "environment"


def test_loops_needing_approval_are_refused_before_dispatch(project, cluster):
    record = _launcher(cluster).execute(RunRequest("demo", "failing_approval", run_id="r-ap"))
    assert record["status"] == "error"
    assert "escalation" in record["error"].lower() or "state" in record["error"].lower()


def test_an_approval_gate_parks_and_resumes_from_the_bundle(project, cluster):
    """ADR 0073 §6 (#302): the pod's gate parks the run (needs_approval + worktree bundle,
    nothing waits in the cluster); the approved resume job continues from the bundle."""
    launcher = _launcher(cluster)
    record = launcher.execute(RunRequest("demo", "gated", run_id="r-g"))
    assert record["status"] == "needs_approval", record
    stored = get_run("r-g", "demo")
    assert stored["waiting_step"] == "ask"
    assert stored["approval"]["reason"] in ("gate", "step")
    bundle = config.RUNS_DIR / "demo" / "r-g.bundle"
    assert bundle.is_file(), "the parked run delivers its worktree"
    assert _git(project, "show", "refs/fabrikant/runs/r-g:result.txt") == "hello", "the worktree state is the bundle"
    assert not cluster.jobs, "nothing waits in the cluster during the pause"

    # A human approves → the server dispatches a resume job with the parked run as input.
    resumed = launcher.execute(
        RunRequest("demo", "gated", run_id="r-g", resume_id="r-g", resume_bundle=True, trigger="approve")
    )
    assert resumed["status"] == "pass", resumed
    final = get_run("r-g", "demo")
    assert final["status"] == "pass"
    assert [s["status"] for s in final["steps"]] == ["pass", "pass"]
    assert final.get("resumed") is True
    assert not cluster.jobs


def test_an_approval_gate_without_changes_resumes_from_the_branch_base(project, cluster):
    """A parked run that delivered no worktree bundle resumes from the branch base."""
    launcher = _launcher(cluster)
    record = launcher.execute(RunRequest("demo", "gated_plain", run_id="r-g0"))
    assert record["status"] == "needs_approval"
    assert not (config.RUNS_DIR / "demo" / "r-g0.bundle").is_file()
    resumed = launcher.execute(
        RunRequest("demo", "gated_plain", run_id="r-g0", resume_id="r-g0", resume_bundle=True, trigger="approve")
    )
    assert resumed["status"] == "pass", resumed.get("error")
    assert not cluster.jobs


def test_server_restart_takes_over_running_jobs(project, cluster, monkeypatch):
    """A new launcher (restarted server) does not reap the run, and supervising it again completes it."""
    first = _launcher(cluster)
    request = RunRequest("demo", "slow", run_id="r-r")
    stop = threading.Event()

    def die(_seconds):  # the first server "dies" once the run is visibly running
        if stop.is_set():
            raise SystemExit
        time.sleep(0.1)

    from fabrikant.k8s import launcher as launcher_module

    original_run = launcher_module.RunSupervisor.__init__

    def init(self, *args, **kwargs):
        original_run(self, *args, **kwargs)
        self.sleep = die
        self._cleanup = lambda: None  # a dead server deletes nothing

    with monkeypatch.context() as m:
        m.setattr(launcher_module.RunSupervisor, "__init__", init)

        def run() -> None:
            with contextlib.suppress(SystemExit):
                first.execute(request)

        thread = threading.Thread(target=run)
        thread.start()
        _wait(lambda: "sleep 60" in (get_run_log("r-r", "demo") or ""))
        stop.set()
        thread.join(30)

    second = _launcher(cluster, monkeypatch=monkeypatch)
    assert [r.run_id for r in second.recover()] == ["r-r"]
    assert reap_orphaned_runs() == []
    assert get_run("r-r", "demo")["status"] == "running"  # type: ignore[index]

    assert engine.recover_runs() == {"r-r"}
    _wait(lambda: engine.pool_status() is not None)
    second.cancel("r-r", "test")
    _wait(lambda: get_run("r-r", "demo")["status"] == "error")  # type: ignore[index]
    log = get_run_log("r-r", "demo") or ""
    assert log.count("$ echo started; sleep 60") == 1, "fetching the parts again does not duplicate the log"


def _in_thread(launcher, request):
    result: dict = {}
    thread = threading.Thread(target=lambda: result.update(launcher.execute(request)))
    thread.start()
    return thread, result


def test_cancel_works_while_the_pod_cannot_be_synced(project, cluster):
    launcher = _launcher(cluster)
    thread, result = _in_thread(launcher, RunRequest("demo", "slow", run_id="r-cs"))
    _wait(lambda: "sleep 60" in (get_run_log("r-cs", "demo") or ""))
    cluster.fail_next["exec"] = 10_000
    assert launcher.cancel("r-cs", "test")
    thread.join(30)
    assert result["status"] == "error" and "test" in result["error"]


def test_a_run_ended_from_outside_is_not_booked_again(project, cluster, monkeypatch):
    launcher = _launcher(cluster)
    booked: list = []
    monkeypatch.setattr(engine, "book_run_end", lambda *a: booked.append(a))
    thread, result = _in_thread(launcher, RunRequest("demo", "slow", run_id="r-e"))
    _wait(lambda: "sleep 60" in (get_run_log("r-e", "demo") or ""))
    runstore.STORE.reap("demo", "r-e", error="stale")
    # The next record part meets the ended record; cancelling makes sure there is a write.
    launcher.cancel("r-e", "test")
    thread.join(30)
    assert result["error"] == "stale" and not booked and not cluster.jobs


def test_a_job_whose_spec_is_gone_is_ended_after_a_restart(project, cluster, projects_dir):
    launcher = _launcher(cluster)
    request = RunRequest("demo", "slow", run_id="r-bs")
    cluster.run_worker = False
    cluster.create_job(worker_job(launcher.settings, request, ""))
    (projects_dir / "demo.fabrikant.yaml").unlink()
    record = launcher.execute(request)
    assert record["status"] == "error" and not cluster.jobs
    with pytest.raises(SetupError):
        launcher.execute(RunRequest("demo", "slow", run_id="r-new"))


def test_an_old_job_survives_an_api_error_after_a_restart(project, cluster):
    settings = _settings()
    supervisor = RunSupervisor(cluster, settings, {}, RunRequest("demo", "slow", run_id="r-o"), None, clock=lambda: 0.0)  # type: ignore[arg-type]
    old = JobState("j", "u", created=datetime(2000, 1, 1, tzinfo=UTC))
    assert supervisor._deadline(old, 100, attached=True) == settings.startup_timeout_seconds
    assert supervisor._deadline(old, 100, attached=False) < 0
    cluster.fail_next["get_job"] = 2
    assert supervisor._retrying(lambda: cluster.get_job("j")) is None


def test_reaper_leaves_records_alone_when_the_cluster_cannot_be_asked(runs_dir, cluster, monkeypatch):
    from helpers import put_run

    put_run("demo", {"id": "r-u", "project": "demo", "status": "running", "started": "2026", "steps": []})
    _launcher(cluster, monkeypatch=monkeypatch)
    cluster.fail_next["list_jobs"] = 1
    assert reap_orphaned_runs() == []
    assert reap_orphaned_runs() == ["r-u"], "once the cluster answers, orphans without a Job are reaped"


def test_cancel_marks_only_the_runs_job(project, cluster):
    launcher = _launcher(cluster)
    assert launcher.cancel("unknown") is False
    cluster.run_worker = False
    from fabrikant.k8s.manifests import worker_job

    cluster.create_job(worker_job(launcher.settings, RunRequest("demo", "shell", run_id="r-1"), ""))
    cluster.create_job(worker_job(launcher.settings, RunRequest("demo", "shell", run_id="r-2"), ""))
    assert launcher.cancel("r-2", "me") is True
    marked = [j for j in cluster.jobs.values() if ANNOTATION_CANCEL in j["annotations"]]
    assert len(marked) == 1


def test_scheduler_paths_go_through_the_launcher(project, cluster, monkeypatch):
    """A manual run started like the API does it executes in the cluster."""
    _launcher(cluster, monkeypatch=monkeypatch)
    engine.start_priority_run("demo", "shell", "manual", run_id="r-api")
    record = _wait(lambda: (r := get_run("r-api", "demo")) and r["status"] == "pass" and r)
    assert record["loop"] == "shell"


def test_cancel_route_cli_and_resume(project, cluster, monkeypatch, capsys, live_server):
    import json
    import urllib.error
    import urllib.request

    from fabrikant import chat, cli

    def post(path: str) -> tuple[int, dict]:
        request = urllib.request.Request(base + path, data=b"{}", method="POST")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    base = live_server()
    launcher = _launcher(cluster, monkeypatch=monkeypatch)
    results: list[dict] = []
    thread = threading.Thread(target=lambda: results.append(launcher.execute(RunRequest("demo", "slow", run_id="r-w"))))
    thread.start()
    _wait(lambda: "sleep 60" in (get_run_log("r-w", "demo") or ""))
    assert post("/api/run/missing/cancel")[0] == 404
    assert post("/api/run/r-w/cancel?project=demo") == (202, {"ok": True, "run_id": "r-w", "project": "demo"})
    thread.join(30)
    assert post("/api/run/r-w/cancel")[0] == 409

    monkeypatch.setattr("sys.argv", ["fabrikant", "runs", "cancel", "r-w"])
    with pytest.raises(SystemExit):
        cli.main()
    assert "r-w" in capsys.readouterr().out

    from helpers import put_run

    # Approvals resume on the k8s runner now (ADR 0073 §6): the approve dispatch goes
    # through the substrate as a resume job request.
    waiting = {"id": "r-n", "project": "demo", "loop": "gated", "status": "needs_approval", "started": "1", "steps": []}
    put_run("demo", {**waiting, "approval_queued": "1"})
    dispatched = threading.Event()
    requests: list = []
    monkeypatch.setattr(chat, "execute_run", lambda request: (requests.append(request), dispatched.set()))
    reply, resumed = chat._chat_resume("demo", "r-n", True)
    assert resumed and dispatched.wait(5)
    assert requests[0].resume_id == "r-n" and requests[0].resume_bundle is True
    # The approval is audited; a restart re-queues it (it is still needs_approval).
    assert chat.requeue_approved_runs() == ["r-n"]


def test_cli_cancel_requests_the_launcher(project, cluster, monkeypatch, capsys):
    from helpers import put_run

    from fabrikant import cli

    launcher = _launcher(cluster, monkeypatch=monkeypatch)
    monkeypatch.setattr(launcher, "cancel", lambda run_id, actor: True)
    put_run("demo", {"id": "r-q", "project": "demo", "loop": "slow", "status": "running", "started": "1", "steps": []})
    monkeypatch.setattr("sys.argv", ["fabrikant", "runs", "cancel", "r-q"])
    cli.main()
    assert "r-q" in capsys.readouterr().out
