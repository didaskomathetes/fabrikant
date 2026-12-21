"""End-to-end develop run as a run Job on a real cluster (ADR 0075 stage 3, #647).

The fabrikant chart installed by the CI ``kubernetes`` job (``scripts/kind-cluster.sh app``) runs the server
and dispatcher in the release namespace with the Kubernetes sandbox runtime on; the dispatcher starts the run
as a run Job in that namespace and its execution pods in the step namespace. The stand-ins are the stub
sandbox image (agent CLIs) and a gate-free develop loop (no GitHub calls). The run is started through the
server's HTTP API: a normal run must end as a terminal ``pass`` run record while its run Job exists in the
cluster, deleting the server Pod mid-run must leave the run Job executing and the run still ends ``pass``
(#858), deleting a running run's Job must book its run record as ``interrupted``, and canceling a running run
must book it ``canceled`` while removing its run Job and pods from the cluster.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from conftest import K8S_CONTEXT_ENV, K8S_IMAGE_ENV, K8S_NAMESPACE_ENV, K8S_REQUIRED_ENV

from fabrikant.k8s import manifests
from fabrikant.k8s.request import run_label
from fabrikant.runmodel import TERMINAL_RUN_STATUSES, FailureKind

APP_NAMESPACE_ENV = "FABRIKANT_TEST_K8S_APP_NAMESPACE"
APP_RELEASE_ENV = "FABRIKANT_TEST_K8S_APP_RELEASE"
APP_TOKEN_ENV = "FABRIKANT_TEST_K8S_APP_TOKEN"
PROJECT = "develop-job"
SERVER_KILL_PROJECT = "develop-server-kill"
KILL_PROJECT = "develop-kill"
CANCEL_PROJECT = "develop-cancel"
ANSWER = "answer = 42"
# Keeps the killed/canceled run in its last step long enough to observe and act while the run record is running.
KILL_SLEEP_SECONDS = 120
TERMINAL = {status.value for status in TERMINAL_RUN_STATUSES}
SERVER_PORT = 8321
DATA_MOUNT_PATH = "/data"
HEALTH_DEADLINE_SECONDS = 30
HEALTH_POLL_INTERVAL_SECONDS = 0.25
RUN_DEADLINE_SECONDS = 180
RUN_POLL_INTERVAL_SECONDS = 0.2


def _kubectl(
    *args: str, namespace: str = "", input_text: str | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    cmd = ["kubectl"]
    context = os.environ.get(K8S_CONTEXT_ENV, "").strip()
    if context:
        cmd += ["--context", context]
    if namespace:
        cmd += ["-n", namespace]
    cmd += list(args)
    return subprocess.run(
        cmd,
        input=input_text,
        text=True,
        capture_output=True,
        check=check,
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http(url: str, method: str = "GET", body: dict | None = None, token: str = "") -> tuple[int, dict]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {token}"} if token else {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        return e.code, json.loads(raw) if raw else {}


def _project_script(name: str = PROJECT, *, hold_seconds: int = 0) -> str:
    sleep = hold_seconds or 2
    test_cmd = f'test "$(cat app.py)" = "{ANSWER}" && sleep {sleep} && echo test-ok'
    spec = {
        "name": name,
        "root": f"{DATA_MOUNT_PATH}/repos/{name}",
        "repo": {"branch": "main"},
        "loops": {
            "develop": {
                "steps": [
                    {"name": "prepare", "type": "git", "branch": "fabrikant/auto/42", "base": "main"},
                    {
                        "name": "changes",
                        "type": "agent",
                        "backend": "claude_code",
                        "model": "builder-model",
                        "prompt_file": "builder.md",
                    },
                    {
                        "name": "lint",
                        "type": "shell",
                        "cmd": f"grep -q '{ANSWER}' app.py && echo lint-ok",
                        "sandboxed": True,
                        "timeout": 300,
                    },
                    {
                        "name": "test",
                        "type": "shell",
                        "cmd": test_cmd,
                        "sandboxed": True,
                        "timeout": 300,
                    },
                ]
            }
        },
    }
    return f"""set -eu
rm -rf {DATA_MOUNT_PATH}/repos/{name} {DATA_MOUNT_PATH}/repos/{name}-origin.git {DATA_MOUNT_PATH}/projects/{name}.fabrikant.yaml
mkdir -p {DATA_MOUNT_PATH}/projects {DATA_MOUNT_PATH}/repos
git init -q --bare -b main {DATA_MOUNT_PATH}/repos/{name}-origin.git
mkdir -p {DATA_MOUNT_PATH}/repos/{name}
cd {DATA_MOUNT_PATH}/repos/{name}
git init -q -b main
git config user.name t
git config user.email t@t
git config commit.gpgsign false
git remote add origin {DATA_MOUNT_PATH}/repos/{name}-origin.git
cat > README.md <<'EOF'
readme
EOF
cat > app.py <<'EOF'
answer = 0
EOF
cat > {DATA_MOUNT_PATH}/projects/builder.md <<'EOF'
You are the developer. Make the answer right.
EOF
cat > {DATA_MOUNT_PATH}/projects/{name}.fabrikant.yaml <<'EOF'
{json.dumps(spec)}
EOF
git add -A
git commit -q -m init
git push -q origin HEAD:main
"""


def _fullname(release: str) -> str:
    # Mirrors the default nameOverride/fullnameOverride case of `fabrikant.fullname`
    # (deploy/helm/fabrikant/templates/_helpers.tpl); keep the two in sync.
    return release if "fabrikant" in release else f"{release}-fabrikant"


@pytest.mark.parametrize(
    ("release", "expected"),
    [("fabrikant", "fabrikant"), ("ops", "ops-fabrikant"), ("ops-fabrikant", "ops-fabrikant")],
)
def test_fullname_mirrors_the_chart_release_naming(release: str, expected: str):
    assert _fullname(release) == expected


def _clear_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (APP_NAMESPACE_ENV, APP_RELEASE_ENV, APP_TOKEN_ENV, K8S_REQUIRED_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(K8S_NAMESPACE_ENV, "fabrikant-test")
    monkeypatch.setenv(K8S_IMAGE_ENV, "fabrikant-sandbox-stub:ci")


def _app_target() -> tuple[str, str, str, str]:
    """The configured server target (namespace, release, token, fullname), or skip/fail when unconfigured."""
    namespace = os.environ.get(APP_NAMESPACE_ENV, "").strip()
    release = os.environ.get(APP_RELEASE_ENV, "").strip()
    token = os.environ.get(APP_TOKEN_ENV, "").strip()
    required = os.environ.get(K8S_REQUIRED_ENV)
    missing = [
        name
        for name, value in ((APP_NAMESPACE_ENV, namespace), (APP_RELEASE_ENV, release), (APP_TOKEN_ENV, token))
        if not value
    ]
    if missing or not os.environ.get(K8S_NAMESPACE_ENV) or not os.environ.get(K8S_IMAGE_ENV):
        message = f"Kubernetes run Job scenario is not configured: {', '.join(missing) or 'FABRIKANT_TEST_K8S_*'}"
        if required:
            pytest.fail(message)
        pytest.skip(message)
    assert namespace and release and token  # narrowed above
    step_namespace = os.environ.get(K8S_NAMESPACE_ENV, "").strip()
    assert step_namespace and step_namespace != namespace, (
        f"the server and run Jobs ({namespace}) must sit outside the step namespace ({step_namespace})"
    )
    fullname = _fullname(release)
    deployments = _kubectl("get", "deployments", "-o", "name", namespace=namespace).stdout.split()
    assert f"deployment.apps/{fullname}" in deployments, f"server Deployment missing: {deployments}"
    assert f"deployment.apps/{fullname}-dispatcher" in deployments, f"dispatcher Deployment missing: {deployments}"
    return namespace, release, token, fullname


def _start_project(namespace: str, fullname: str, script: str) -> None:
    setup = _kubectl(
        "exec", "-i", f"deploy/{fullname}", "--", "sh", "-eu", "-s", namespace=namespace, input_text=script
    )
    assert setup.returncode == 0, setup.stderr


@contextmanager
def _server_forward(namespace: str, fullname: str) -> Iterator[str]:
    """Port-forward the server Service and yield its base URL once /api/health answers."""
    port = _free_port()
    cmd = ["kubectl"]
    context = os.environ.get(K8S_CONTEXT_ENV, "").strip()
    if context:
        cmd += ["--context", context]
    cmd += ["-n", namespace, "port-forward", f"svc/{fullname}", f"{port}:{SERVER_PORT}"]
    forward = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + HEALTH_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            if forward.poll() is not None:
                pytest.fail("kubectl port-forward to the fabrikant server exited")
            try:
                status, _ = _http(f"{base}/api/health")
                if status == 200:
                    break
            except OSError:
                pass
            time.sleep(HEALTH_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail("manager API did not become reachable through port-forward")
        yield base
    finally:
        forward.terminate()
        try:
            forward.wait(timeout=5)
        except subprocess.TimeoutExpired:
            forward.kill()
            forward.wait(timeout=5)


def _start_run(base: str, token: str, project: str) -> str:
    status, started = _http(f"{base}/api/runs", "POST", {"project": project, "loop": "develop"}, token=token)
    assert status in (200, 202), started
    return str(started["run_id"])


def _read_record(base: str, token: str, project: str, run_id: str) -> dict:
    status, record = _http(f"{base}/api/run/{run_id}?project={project}", token=token)
    assert status == 200, record
    return record


def test_run_job_scenario_skips_when_not_configured(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    with pytest.raises(pytest.skip.Exception):
        test_develop_run_passes_as_a_run_job()


def test_run_job_scenario_fails_when_required_but_not_configured(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    monkeypatch.setenv(K8S_REQUIRED_ENV, "1")
    with pytest.raises(pytest.fail.Exception, match="not configured"):
        test_develop_run_passes_as_a_run_job()


def test_run_job_scenario_refuses_the_step_namespace_as_run_namespace(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    monkeypatch.setenv(APP_NAMESPACE_ENV, "fabrikant-test")
    monkeypatch.setenv(APP_RELEASE_ENV, "fabrikant")
    monkeypatch.setenv(APP_TOKEN_ENV, "e2e-token")
    with pytest.raises(AssertionError, match="must sit outside the step namespace"):
        test_develop_run_passes_as_a_run_job()


def _cancel_run(base: str, token: str, project: str, run_id: str) -> dict:
    status, body = _http(
        f"{base}/api/run/{run_id}/cancel",
        "POST",
        {"project": project, "note": "e2e cancel"},
        token=token,
    )
    assert status == 200, body
    assert body.get("cancel_requested") is True, body
    return body


def test_server_pod_scenario_skips_when_not_configured(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    with pytest.raises(pytest.skip.Exception):
        test_deleting_the_server_pod_does_not_stop_the_run()


def test_kill_run_job_scenario_skips_when_not_configured(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    with pytest.raises(pytest.skip.Exception):
        test_deleting_the_run_job_books_the_run_interrupted()


def test_cancel_run_job_scenario_skips_when_not_configured(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    with pytest.raises(pytest.skip.Exception):
        test_cancel_books_canceled_and_removes_the_run_job_and_its_pods()


def _run_object_names(namespace: str, run_id: str, kind: str) -> list[str] | None:
    """Names of the run's Job or Job pods; ``None`` when kubectl failed (not confirmed empty)."""
    result = _kubectl("get", kind, "-o", "json", namespace=namespace, check=False)
    if result.returncode != 0:
        return None
    objects = json.loads(result.stdout or "{}").get("items", [])
    wanted = run_label(run_id)
    return [
        str(obj["metadata"]["name"])
        for obj in objects
        if (obj.get("metadata", {}).get("labels") or {}).get(manifests.LABEL_RUN_ID) == wanted
        and (obj.get("metadata", {}).get("labels") or {}).get(manifests.LABEL_COMPONENT) == manifests.RUN_JOB_COMPONENT
    ]


def _job_names(namespace: str, run_id: str) -> list[str] | None:
    return _run_object_names(namespace, run_id, "jobs")


def _pod_names(namespace: str, run_id: str) -> list[str] | None:
    return _run_object_names(namespace, run_id, "pods")


def _server_pod_names(namespace: str, release: str, *, ready_only: bool = False) -> list[str] | None:
    """Names of the chart's server Pods (never the dispatcher's); ``None`` when kubectl failed."""
    selector = f"app.kubernetes.io/instance={release},app.kubernetes.io/component=server"
    result = _kubectl("get", "pods", "-l", selector, "-o", "json", namespace=namespace, check=False)
    if result.returncode != 0:
        return None
    names = []
    for obj in json.loads(result.stdout or "{}").get("items", []):
        status = obj.get("status") or {}
        if ready_only:
            conditions = status.get("conditions") or []
            ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
            if status.get("phase") != "Running" or not ready:
                continue
        names.append(str(obj["metadata"]["name"]))
    return names


def _execution_pod_names(namespace: str, run_id: str) -> list[str] | None:
    """Names of the run's execution pods; ``None`` when kubectl failed (not confirmed empty)."""
    result = _kubectl("get", "pods", "-o", "json", namespace=namespace, check=False)
    if result.returncode != 0:
        return None
    objects = json.loads(result.stdout or "{}").get("items", [])
    wanted = run_label(run_id)
    names = []
    for obj in objects:
        labels = obj.get("metadata", {}).get("labels") or {}
        if (
            labels.get(manifests.LABEL_RUN_ID) == wanted
            and labels.get(manifests.LABEL_COMPONENT) in manifests.COMPONENTS
        ):
            names.append(str(obj["metadata"]["name"]))
    return names


@pytest.mark.k8s
def test_develop_run_passes_as_a_run_job():
    namespace, _, token, fullname = _app_target()
    _start_project(namespace, fullname, _project_script())
    with _server_forward(namespace, fullname) as base:
        run_id = _start_run(base, token, PROJECT)

        seen_jobs: set[str] = set()
        seen_while_running: set[str] = set()
        last_jobs: set[str] = set()
        record: dict = {}
        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, PROJECT, run_id)
            run_status = str(record.get("status") or "")
            jobs = set(_job_names(namespace, run_id) or [])
            if jobs:
                last_jobs = jobs
                seen_jobs.update(jobs)
            if run_status not in TERMINAL and last_jobs:
                seen_while_running.update(last_jobs)
            if run_status in TERMINAL:
                break
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(f"run {run_id} did not reach a terminal status: {record}")

        assert record.get("status") == "pass", record
        assert seen_jobs, f"the run Job of {run_id} was never seen in namespace {namespace}"
        assert seen_while_running, f"the run Job of {run_id} was not observed while the run was running"
        assert {s["name"] for s in record.get("steps", [])} >= {"prepare", "changes", "lint", "test"}
        assert all(s.get("status") in {"pass", "skipped"} for s in record.get("steps", [])), record


@pytest.mark.k8s
def test_deleting_the_server_pod_does_not_stop_the_run():
    """Deleting the server Pod mid-run leaves the run Job executing; the run still ends ``pass`` (#858).

    Prints the full run record (status, failure_kind, error and steps) so CI logs capture the
    discriminator the issue asks for if the scenario fails."""
    namespace, release, token, fullname = _app_target()
    _start_project(namespace, fullname, _project_script(SERVER_KILL_PROJECT, hold_seconds=KILL_SLEEP_SECONDS))
    with _server_forward(namespace, fullname) as base:
        run_id = _start_run(base, token, SERVER_KILL_PROJECT)

        record: dict = {}
        observed_job = ""
        deleted_pod = ""
        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, SERVER_KILL_PROJECT, run_id)
            run_status = str(record.get("status") or "")
            jobs = _job_names(namespace, run_id)
            pods = _server_pod_names(namespace, release)
            if run_status == "running" and jobs and pods:
                observed_job = jobs[0]
                deleted_pod = pods[0]
                _kubectl("delete", "pod", deleted_pod, namespace=namespace)
                break
            if run_status in TERMINAL:
                pytest.fail(f"run {run_id} ended before its server Pod could be deleted: {record}")
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(f"run {run_id} was not observed running with a run Job and server Pod: {record}")
        assert observed_job and deleted_pod

    # Wait for the Deployment to replace the deleted server Pod (Recreate strategy).
    replacement = ""
    deadline = time.monotonic() + RUN_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        ready = _server_pod_names(namespace, release, ready_only=True) or []
        replacement = next((name for name in ready if name != deleted_pod), "")
        if replacement:
            break
        time.sleep(RUN_POLL_INTERVAL_SECONDS)
    else:
        pytest.fail(f"server Pod {deleted_pod} was not replaced after deletion")

    surviving_jobs = _job_names(namespace, run_id)
    assert surviving_jobs and observed_job in surviving_jobs, (
        f"run Job {observed_job} of {run_id} did not survive deleting server Pod {deleted_pod}: {surviving_jobs}"
    )

    with _server_forward(namespace, fullname) as base:
        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, SERVER_KILL_PROJECT, run_id)
            if str(record.get("status") or "") in TERMINAL:
                break
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(
                f"run {run_id} did not reach a terminal status after replacing server Pod {deleted_pod}: "
                f"{json.dumps(record, indent=2, sort_keys=True, default=str)}"
            )

    full_record = json.dumps(record, indent=2, sort_keys=True, default=str)
    print(f"full run record after deleting server Pod {deleted_pod}:\n{full_record}")
    assert record.get("status") == "pass", full_record
    assert {s["name"] for s in record.get("steps", [])} >= {"prepare", "changes", "lint", "test"}, full_record


@pytest.mark.k8s
def test_deleting_the_run_job_books_the_run_interrupted():
    """Killing a running run's Job makes the launcher book its still-running run record as interrupted."""
    namespace, _, token, fullname = _app_target()
    _start_project(namespace, fullname, _project_script(KILL_PROJECT, hold_seconds=KILL_SLEEP_SECONDS))
    with _server_forward(namespace, fullname) as base:
        run_id = _start_run(base, token, KILL_PROJECT)

        record: dict = {}
        deleted_job = ""
        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, KILL_PROJECT, run_id)
            run_status = str(record.get("status") or "")
            jobs = _job_names(namespace, run_id)
            if run_status == "running" and jobs:
                deleted_job = jobs[0]
                _kubectl("delete", "job", deleted_job, namespace=namespace)
                break
            if run_status in TERMINAL:
                pytest.fail(f"run {run_id} ended before its run Job could be deleted: {record}")
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(f"run {run_id} was not observed running with a run Job: {record}")
        assert deleted_job, f"the run Job of {run_id} was not deleted"

        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, KILL_PROJECT, run_id)
            if str(record.get("status") or "") in TERMINAL:
                break
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(f"run {run_id} did not reach a terminal status after deleting Job {deleted_job}: {record}")

        assert record.get("status") == "error", record
        assert record.get("failure_kind") == FailureKind.INTERRUPTED.value, record


@pytest.mark.k8s
def test_cancel_books_canceled_and_removes_the_run_job_and_its_pods():
    """Canceling a running run books it ``canceled`` and leaves no run Job or pod behind (ADR 0098)."""
    namespace, _, token, fullname = _app_target()
    step_namespace = os.environ.get(K8S_NAMESPACE_ENV, "").strip()
    _start_project(namespace, fullname, _project_script(CANCEL_PROJECT, hold_seconds=KILL_SLEEP_SECONDS))
    with _server_forward(namespace, fullname) as base:
        run_id = _start_run(base, token, CANCEL_PROJECT)

        record: dict = {}
        observed_job = ""
        observed_pods: list[str] = []
        observed_execution_pods: list[str] = []
        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, CANCEL_PROJECT, run_id)
            run_status = str(record.get("status") or "")
            jobs = _job_names(namespace, run_id)
            pods = _pod_names(namespace, run_id)
            run_execution_pods = _execution_pod_names(step_namespace, run_id)
            if run_status == "running" and jobs and pods and run_execution_pods:
                observed_job = jobs[0]
                observed_pods = pods
                observed_execution_pods = run_execution_pods
                break
            if run_status in TERMINAL:
                pytest.fail(f"run {run_id} ended before it could be canceled: {record}")
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(f"run {run_id} was not observed running with a run Job, pod and execution pod: {record}")
        assert observed_job and observed_pods, f"run Job or pod of {run_id} was not observed before cancel"
        assert observed_execution_pods, f"execution pod(s) of {run_id} were not observed before cancel"

        canceled = _cancel_run(base, token, CANCEL_PROJECT, run_id)
        assert canceled.get("run_id") == run_id, canceled

        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, CANCEL_PROJECT, run_id)
            if str(record.get("status") or "") in TERMINAL:
                break
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(f"run {run_id} did not reach a terminal status after cancel: {record}")

        assert record.get("status") == "canceled", record
        assert "failure_kind" not in record, record

        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        jobs: list[str] | None = None
        pods: list[str] | None = None
        execution_pods: list[str] | None = None
        while time.monotonic() < deadline:
            # All three must be confirmed empty: a failed kubectl returns None, never [].
            jobs = _job_names(namespace, run_id)
            pods = _pod_names(namespace, run_id)
            execution_pods = _execution_pod_names(step_namespace, run_id)
            if jobs == [] and pods == [] and execution_pods == []:
                break
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(
                f"run {run_id} objects remained or could not be observed after cancel: "
                f"jobs={jobs}, pods={pods}, execution_pods={execution_pods}"
            )
        assert jobs == [], f"run Job(s) of {run_id} remained after cancel: {jobs}"
        assert pods == [], f"pod(s) of run {run_id} remained after cancel: {pods}"
        assert execution_pods == [], f"execution pod(s) of run {run_id} remained after cancel: {execution_pods}"
