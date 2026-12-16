"""Execution credentials on Kubernetes stay off disks and out of the pod object (#138, ADR 0075 decision 4).

Against a real cluster (marker ``k8s``, see ``conftest.use_kubernetes_runtime``). While the command runs it
searches every disk-backed volume of its pod for the credential value and checks that the memory-backed
environment file is already gone; meanwhile the test reads the pod object through the API.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
from pathlib import Path

import pytest
from conftest import use_kubernetes_runtime

from fabrikant import procs
from fabrikant.execution import ExecutionRequest, runtime_for
from fabrikant.execution.exchange import ExchangeExecution

pytestmark = pytest.mark.k8s

SECRET = "k8s-credential-value-7f3a"
READY = b"checked\n"
STARTUP_S = 120
# Disk-backed volumes of the pod (fabrikant.k8s.manifests); the memory-backed one is checked separately.
_DISK_DIRS = "/in /out /work /home/agent /tmp"
_CHECK = (
    f'if grep -rqsF -- "$CONTRACT_TOKEN" {_DISK_DIRS}; then echo FOUND-ON-DISK; fi; '
    'test -e /secrets/env && echo ENV-FILE-LEFT; test -n "$CONTRACT_TOKEN" || echo NO-TOKEN; '
    "echo checked; sleep 30"
)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"],
        cwd=tmp_path,
        check=True,
    )
    return tmp_path


def test_credential_is_neither_on_disk_nor_in_the_pod_object(monkeypatch, repo):
    use_kubernetes_runtime(monkeypatch)
    from fabrikant.k8s import manifests
    from fabrikant.k8s.runtime import KubernetesRuntime, runtime_api

    runtime = runtime_for(True)
    request = ExecutionRequest(
        session_id="k8s-credentials",
        cmd=("sh", "-c", _CHECK),
        workdir=str(repo),
        env={"PATH": os.environ["PATH"], "CONTRACT_TOKEN": SECRET},
        shell_step=True,
    )
    execution = runtime.start(request)
    assert isinstance(execution, ExchangeExecution)
    assert not any(SECRET in arg for arg in execution.argv)
    proc = subprocess.Popen(
        execution.argv,
        cwd=execution.cwd,
        env=execution.env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert proc.stdout is not None
        lines = []
        while READY not in lines:
            ready, _, _ = select.select([proc.stdout], [], [], STARTUP_S)
            assert ready, "the command did not report"
            line = proc.stdout.readline()
            assert line, (proc.stderr.read() if proc.stderr else b"").decode(errors="replace")
            lines.append(line)
        assert lines == [READY]  # nothing found on disk, env file gone, token reached the command
        settings = KubernetesRuntime().settings
        pods = runtime_api(settings).api.list_namespaced_pod(
            settings.namespace, label_selector=manifests.selector(settings, request.session_id)
        )
        assert len(pods.items) == 1
        pod_json = json.dumps(runtime_api(settings).api.api_client.sanitize_for_serialization(pods.items[0]))
        assert SECRET not in pod_json and "CONTRACT_TOKEN" not in pod_json
    finally:
        procs.kill_group(proc)
        proc.wait()
        execution.discard()
    assert not execution.exchange.tmpdir.exists()  # the client's scratch files lived in the exchange directory
