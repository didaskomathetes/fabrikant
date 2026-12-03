"""Kubernetes runner pieces: settings, manifests, network check, proxy config, client adapter, wiring (ADR 0073)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from k8s_fake import FakeCluster

from fabrikant import egress, engine
from fabrikant.k8s import broker, manifests, netcheck, proxyconfig, transfer
from fabrikant.k8s.cluster import AlreadyExists, ClusterError, ExecResult, JobState, KubernetesCluster
from fabrikant.k8s.launcher import KubernetesLauncher
from fabrikant.k8s.settings import RunnerSettings
from fabrikant.launcher import RunRequest, create_launcher, known_launchers
from fabrikant.remote.delivery import DeliveryError
from fabrikant.remote.relay import PendingSandbox, SandboxRequest

MINIMAL = {"namespace": "runs", "workerImage": "w@sha256:1", "sandboxImage": "s@sha256:2"}


def test_settings_from_file(tmp_path):
    path = tmp_path / "runner.json"
    path.write_text(json.dumps({**MINIMAL, "imagePullSecrets": ["reg"], "runTimeoutSeconds": 5}))
    settings = RunnerSettings.load(path)
    assert settings.image_pull_secrets == ("reg",) and settings.run_timeout_seconds == 5
    assert settings.require_isolation and settings.installation == "fabrikant"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ({**MINIMAL, "typo": 1}, "unknown"),
        ({"namespace": "x"}, "missing"),
        ({**MINIMAL, "pollIntervalSeconds": 0}, "positive"),
        ([1], "mapping"),
    ],
)
def test_invalid_settings(tmp_path, content, message):
    path = tmp_path / "runner.json"
    path.write_text(json.dumps(content))
    with pytest.raises(ValueError, match=message):
        RunnerSettings.load(path)
    with pytest.raises(ValueError, match="cannot read"):
        RunnerSettings.load(tmp_path / "missing")


def _assert_restricted(pod: dict) -> None:
    assert pod["automountServiceAccountToken"] is False and pod["enableServiceLinks"] is False
    assert pod["restartPolicy"] == "Never"
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    for container in [*pod.get("initContainers", []), *pod["containers"]]:
        assert container["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        }
        assert container["resources"]


def test_job_manifest():
    settings = RunnerSettings.from_mapping(
        {
            **MINIMAL,
            "existingSecret": "env",
            "runtimeClassName": "gvisor",
            "serviceAccount": "run",
            "nodeSelector": {"a": "b"},
            "tolerations": [{"key": "k"}],
            "imagePullSecrets": ["reg"],
            "env": {"FABRIKANT_HOME": "/evil", "MY": "1"},
        }
    )
    request = RunRequest(
        "p", "l", run_id="r-1", note="private note", initial_vars={"issue_body": "x", "pr_number": "4"}
    )
    job = manifests.worker_job(settings, request, "http://10.1.2.3:8888")

    assert job["spec"]["backoffLimit"] == 0
    assert job["spec"]["activeDeadlineSeconds"] == 300 + 3600 + 3600
    pod = job["spec"]["template"]["spec"]
    _assert_restricted(pod)
    assert pod["runtimeClassName"] == "gvisor" and pod["serviceAccountName"] == "run"
    assert pod["nodeSelector"] == {"a": "b"} and pod["imagePullSecrets"] == [{"name": "reg"}]
    assert pod["dnsPolicy"] == "None", "a proxy addressed by IP needs no DNS"
    container = pod["containers"][0]
    env = {e["name"]: e["value"] for e in container["env"]}
    assert env["FABRIKANT_HOME"] == "/data" and env["MY"] == "1", "the runner's variables win"
    assert env["https_proxy"] == "http://10.1.2.3:8888"
    assert container["envFrom"] == [{"secretRef": {"name": "env"}}]
    gate = pod["initContainers"][0]
    assert gate["command"][-1] == "--gate" and "envFrom" not in gate
    assert gate["env"] == [{"name": "FABRIKANT_NETCHECK_PROXY", "value": "10.1.2.3:8888"}]
    annotation = job["metadata"]["annotations"][manifests.ANNOTATION_REQUEST]
    assert "private note" not in annotation and "issue_body" not in annotation
    assert RunRequest.from_dict(json.loads(annotation)).initial_vars == {"pr_number": "4"}
    assert job["metadata"]["name"] == manifests.job_name(settings, "r-1")
    assert job["spec"]["template"]["metadata"]["labels"][manifests.LABEL_COMPONENT] == "run-worker"


def test_sandbox_manifest_has_no_credentials():
    settings = RunnerSettings.from_mapping({**MINIMAL, "existingSecret": "env", "requireIsolation": False})
    pod = manifests.sandbox_pod(
        settings, "n", "r", ("job", "uid"), "http://proxy.svc:8888", "/io", "/work", {"io": "/io"}
    )
    _assert_restricted(pod["spec"])
    assert "initContainers" not in pod["spec"]
    assert "dnsPolicy" not in pod["spec"], "a proxy addressed by name needs DNS"
    assert "envFrom" not in pod["spec"]["containers"][0] and "env" not in pod["spec"]["containers"][0]
    assert pod["metadata"]["ownerReferences"][0]["uid"] == "uid"
    assert pod["metadata"]["labels"][manifests.LABEL_COMPONENT] == "sandbox"


def test_netcheck_passes_only_when_everything_blocked_is_blocked():
    def connects(host, port, timeout=0.0):
        return "" if host == "proxy" else "refused"

    checks = netcheck.run_checks(
        ("proxy", 1), ("api", 443), connects, lambda _: False, lambda *_: "HTTP/1.0 403 Filtered"
    )
    assert all(c.ok for c in checks) and len(checks) == 7
    open_net = netcheck.run_checks(
        ("proxy", 1), ("api", 443), lambda *_: "", lambda _: True, lambda *_: "HTTP/1.0 200 OK"
    )
    assert [c.ok for c in open_net] == [True] + [False] * 6


def test_gate_waits_for_the_policies_and_fails_closed():
    answers = iter(["", "refused"])  # API reachable at first, then blocked

    def connects(host, port, timeout):
        return next(answers) if host == "api" else ""

    assert netcheck.wait_until_isolated(("proxy", 1), ("api", 2), 10, connects, sleep=lambda _: None) == ""
    ticks = iter([0.0, 1.0, 100.0])
    problem = netcheck.wait_until_isolated(
        ("proxy", 1), ("api", 2), 10, lambda h, p, t: "" if h == "api" else "down", lambda: next(ticks), lambda _: None
    )
    assert "not enforced" in problem and "proxy" in problem


def test_netcheck_main(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("FABRIKANT_NETCHECK_PROXY", raising=False)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setattr(netcheck, "TERMINATION_LOG", str(tmp_path / "term"))
    assert netcheck.main([]) == 2
    assert netcheck.main(["--gate"]) == 1, "without a Kubernetes environment the gate fails closed"
    assert "KUBERNETES_SERVICE_HOST" in (tmp_path / "term").read_text()

    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setenv("FABRIKANT_NETCHECK_PROXY", "10.0.0.2:8888")
    monkeypatch.setattr(netcheck, "wait_until_isolated", lambda *a, **k: "")
    assert netcheck.main(["--gate"]) == 0
    monkeypatch.setattr(netcheck, "run_checks", lambda *a: [netcheck.Check("x", True), netcheck.Check("y", False, "d")])
    assert netcheck.main([]) == 1
    assert "FAIL y (d)" in capsys.readouterr().out


def test_netcheck_probes_report_failures():
    assert netcheck._connects("127.0.0.1", 1, 1.0)
    assert netcheck._proxy_status(("127.0.0.1", 1), "x:443") == ""
    assert netcheck._resolves("localhost") and not netcheck._resolves("nothing.invalid")


def test_proxy_config_uses_the_sandbox_rendering(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_EGRESS_ALLOWLIST", "example.org")
    monkeypatch.delenv("FABRIKANT_EGRESS_ALLOWLIST_FILE", raising=False)
    assert proxyconfig.main([str(tmp_path)]) == 0
    conf = (tmp_path / "tinyproxy.conf").read_text()
    assert "FilterDefaultDeny Yes" in conf and "FilterExtended Yes" in conf
    assert "LogFile" not in conf and "Allow " not in conf
    cfg = egress.EgressConfig(allowlist=(*egress.BUILTIN_ALLOWLIST, "example.org"))
    assert (tmp_path / "filter.txt").read_text() == egress.render_filter_file(cfg)
    assert "LogFile" in egress.render_proxy_config(cfg) and "Allow " in egress.render_proxy_config(cfg)
    assert proxyconfig.main([]) == 2
    monkeypatch.setenv("FABRIKANT_EGRESS_ALLOWLIST", "*")
    with pytest.raises(RuntimeError):
        proxyconfig.write(tmp_path)


def test_k8s_launcher_is_registered_and_needs_settings(monkeypatch, tmp_path):
    assert "k8s" in known_launchers()
    monkeypatch.delenv("FABRIKANT_K8S_CONFIG", raising=False)
    with pytest.raises(ValueError, match="FABRIKANT_K8S_CONFIG"):
        create_launcher("k8s", pool_factory=lambda: None, pool_or_none=lambda: None)
    path = tmp_path / "runner.json"
    path.write_text(json.dumps(MINIMAL))
    monkeypatch.setenv("FABRIKANT_K8S_CONFIG", str(path))
    monkeypatch.setattr("fabrikant.k8s.launcher.KubernetesCluster", lambda *a: object())
    launcher = create_launcher("k8s", pool_factory=lambda: None, pool_or_none=lambda: None, run_local=None)
    assert isinstance(launcher, KubernetesLauncher) and launcher.supports_resume, "ADR 0073 §6: gate-resume"

    def no_credentials(*_):
        raise ClusterError("no cluster credentials")

    monkeypatch.setattr("fabrikant.k8s.launcher.KubernetesCluster", no_credentials)
    monkeypatch.setattr(engine, "_launcher", None)
    monkeypatch.setenv("FABRIKANT_LAUNCHER", "k8s")
    with pytest.raises(ValueError, match="credentials"):
        engine.check_launcher()


def test_inprocess_launcher_runs_locally_and_cannot_cancel():
    launcher = create_launcher(
        "inprocess", pool_factory=lambda: None, pool_or_none=lambda: None, run_local=lambda r: {"id": r.run_id}
    )
    assert launcher.execute(RunRequest("p", "l", run_id="x")) == {"id": "x"}
    assert launcher.cancel("x") is False and launcher.recover() == []
    with pytest.raises(RuntimeError):
        create_launcher("inprocess", pool_factory=lambda: None, pool_or_none=lambda: None).execute(RunRequest("p", "l"))


class _Cluster(FakeCluster):
    """Records exec calls and answers from a table."""

    def __init__(self, root, answers=None):
        super().__init__(root)
        self.answers = answers or {}
        self.calls: list[tuple] = []

    def exec(self, pod, container, argv, stdin=b""):
        self.calls.append((pod, argv, len(stdin)))
        return ExecResult(*self.answers.get(argv[-2] if len(argv) > 1 else "", (0, b"")))


def test_transfers_are_chunked_and_failures_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(transfer, "CHUNK_BYTES", 3)
    cluster = _Cluster(tmp_path)
    channel = transfer.AgentChannel(cluster, "pod", "worker")
    channel.put("f", b"1234567")
    assert [c[1][-3:-1] for c in cluster.calls] == [["put", "f"]] * 3
    cluster.calls.clear()
    channel.put("empty", b"")
    assert cluster.calls[0][1][-2] == "touch"
    cluster.answers = {"poll": (0, b"garbage")}
    with pytest.raises(DeliveryError):
        channel.fetch(0)
    cluster.answers = {"touch": (1, b"")}
    with pytest.raises(ClusterError, match="exit 1"):
        channel.touch("x")


def test_broker_limits_the_number_of_sandbox_pods(tmp_path):
    request = SandboxRequest("s", "ref", ("true",)).to_json().encode()
    reported: list[tuple[str, bytes]] = []

    class Worker:
        def has(self, relpath):
            return False

        def get(self, relpath):
            return request if relpath.endswith("request.json") else b""

        def write(self, relpath, offset, data):
            reported.append((relpath, data))

    cluster = FakeCluster(tmp_path)
    cluster.create_pod = lambda manifest: None  # type: ignore[method-assign]
    made = broker.SandboxBroker(
        cluster,
        RunnerSettings.from_mapping(MINIMAL),
        "r",
        JobState("j", "u"),
        Worker(),  # type: ignore[arg-type]
        "",
    )
    made.tick(tuple(PendingSandbox(f"s{i}", True, False) for i in range(broker.MAX_ACTIVE_SANDBOXES + 1)))
    assert [(p, d) for p, d in reported if p.endswith("exit")] == [("sandbox/s4/response/exit", b"70\n")]
    with pytest.raises(ValueError, match="invalid"):
        made.tick((PendingSandbox("../x", True, False),))
    made.close()


def test_broker_reports_a_pod_that_never_starts(tmp_path):
    request = SandboxRequest("s", "ref", ("true",)).to_json().encode()
    reported: dict[str, bytes] = {}

    class Worker:
        def has(self, relpath):
            return False

        def get(self, relpath):
            return request if relpath.endswith("request.json") else b""

        def write(self, relpath, offset, data):
            reported[relpath] = data

    class Pending(FakeCluster):
        def create_pod(self, manifest):
            pass

        def get_pod(self, name):
            from fabrikant.k8s.cluster import PodState

            return PodState(name, "Pending", "ImagePullBackOff")

        def delete_pod(self, name):
            raise ClusterError("cannot delete")

    now = [0.0]
    made = broker.SandboxBroker(
        Pending(tmp_path),
        RunnerSettings.from_mapping(MINIMAL),
        "r",
        JobState("j", "u"),
        Worker(),  # type: ignore[arg-type]
        "",
        clock=lambda: now[0],
    )
    pending = (PendingSandbox("s", True, False),)
    made.tick((PendingSandbox("s", False, False),))  # stdin not complete yet
    made.tick(pending)
    made.tick(pending)
    assert not reported
    now[0] = 10_000
    for _ in range(broker.MAX_CONSECUTIVE_ERRORS):
        made.tick(pending)
    assert b"ImagePullBackOff" in reported["sandbox/s/response/stderr"]
    assert reported["sandbox/s/response/exit"] == b"70\n"


def test_broker_rides_out_short_api_failures(tmp_path):
    request = SandboxRequest("s", "ref", ("true",)).to_json().encode()
    reported: dict[str, bytes] = {}

    class Worker:
        def has(self, relpath):
            return False

        def get(self, relpath):
            return request if relpath.endswith("request.json") else b""

        def write(self, relpath, offset, data):
            reported[relpath] = data

    class Flaky(FakeCluster):
        failures = broker.MAX_CONSECUTIVE_ERRORS - 1

        def create_pod(self, manifest):
            if self.failures:
                self.failures -= 1
                raise ClusterError("unavailable")
            raise AlreadyExists("made by an earlier attempt")

        def get_pod(self, name):
            from fabrikant.k8s.cluster import PodState

            return PodState(name, "Pending")

        def delete_pod(self, name):
            pass

    made = broker.SandboxBroker(
        Flaky(tmp_path),
        RunnerSettings.from_mapping(MINIMAL),
        "r",
        JobState("j", "u"),
        Worker(),  # type: ignore[arg-type]
        "",
    )
    pending = (PendingSandbox("s", True, False),)
    for _ in range(broker.MAX_CONSECUTIVE_ERRORS + 2):
        made.tick(pending)
    assert not reported, "no failure is reported for errors that pass"


class _RunPod:
    """Run pod of one sandbox request, with switchable exec failures."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.down = False
        self.request = SandboxRequest("s", "ref", ("true",)).to_json().encode()

    def has(self, relpath):
        return relpath in self.files

    def get(self, relpath):
        return self.request if relpath.endswith("request.json") else b""

    def write(self, relpath, offset, data):
        if self.down:
            raise ClusterError("exec unavailable")
        self.files[relpath] = self.files.get(relpath, b"")[:offset] + data


def _broker(cluster, worker, clock=lambda: 0.0):
    settings = RunnerSettings.from_mapping(MINIMAL)
    return broker.SandboxBroker(cluster, settings, "r", JobState("j", "u"), worker, "", clock=clock)


def test_broker_does_not_run_an_answered_request_again(tmp_path):
    worker = _RunPod()
    worker.files["sandbox/s/response/exit"] = b"0\n"
    cluster = FakeCluster(tmp_path)
    _broker(cluster, worker).tick((PendingSandbox("s", True, False),))  # a restarted server
    assert not cluster.created_pods


def test_broker_keeps_trying_to_report_a_failure(tmp_path):
    class Gone(FakeCluster):
        def create_pod(self, manifest):
            pass

        def get_pod(self, name):
            return None

        def delete_pod(self, name):
            pass

    worker = _RunPod()
    made = _broker(Gone(tmp_path), worker)
    pending = (PendingSandbox("s", True, False),)
    made.tick(pending)  # created
    worker.down = True
    made.tick(pending)  # the pod is gone and the run pod cannot be told
    made.tick(pending)
    assert not worker.files
    worker.down = False
    made.tick(pending)
    assert worker.files["sandbox/s/response/exit"] == b"70\n"


def test_broker_gives_up_only_after_errors_have_lasted(tmp_path):
    class Down(FakeCluster):
        def create_pod(self, manifest):
            raise ClusterError("unavailable")

    worker, now = _RunPod(), [0.0]
    made = _broker(Down(tmp_path), worker, clock=lambda: now[0])
    pending = (PendingSandbox("s", True, False),)
    for _ in range(broker.MAX_CONSECUTIVE_ERRORS + 3):
        made.tick(pending)
    assert not worker.files, "many errors in a short time are not enough"
    now[0] = broker.ERROR_WINDOW_S
    made.tick(pending)
    assert "sandbox/s/response/exit" in worker.files


def test_broker_does_not_restart_a_running_command(tmp_path):
    class Started(FakeCluster):
        def __init__(self, root):
            super().__init__(root)
            self.scripts: list[str] = []

        def create_pod(self, manifest):
            raise AlreadyExists("from before the restart")

        def get_pod(self, name):
            from fabrikant.k8s.cluster import PodState

            return PodState(name, "Running")

        def exec(self, pod, container, argv, stdin=b""):
            self.scripts.append(argv[2])
            return ExecResult(0, b"7")  # the size of the start marker

    cluster = Started(tmp_path)
    made = _broker(cluster, _RunPod())
    pending = (PendingSandbox("s", True, False),)
    made.tick(pending)
    made.tick(pending)
    assert len(cluster.scripts) == 1, "only the check for the start marker, nothing is uploaded again"


def test_large_files_are_fetched_in_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(transfer, "CHUNK_BYTES", 4)
    (tmp_path / "io").mkdir()
    (tmp_path / "io" / "big").write_bytes(b"0123456789")
    (tmp_path / "io" / "exact").write_bytes(b"01234567")
    cluster = FakeCluster(tmp_path)
    cluster.jobs["j"] = {"io": tmp_path / "io"}
    calls: list = []
    original = cluster.exec
    cluster.exec = lambda *a, **k: calls.append(a[2][-3]) or original(*a, **k)  # type: ignore[method-assign]
    channel = transfer.AgentChannel(cluster, "j-pod", "worker")
    assert channel.get("big") == b"0123456789" and len(calls) == 3
    assert channel.get("exact") == b"01234567"
    cluster.jobs.clear()


def test_positional_writes_can_be_repeated(tmp_path):
    cluster = FakeCluster(tmp_path)
    (tmp_path / "io").mkdir()
    cluster.jobs["j"] = {"io": tmp_path / "io"}
    channel = transfer.AgentChannel(cluster, "j-pod", "worker")
    for _ in range(2):
        channel.write("out", 0, b"abc")
        channel.write("out", 3, b"def")
    assert channel.get("out") == b"abcdef"
    with pytest.raises(ClusterError, match="exit 2"):  # the gap
        channel.write("out", 10, b"x")
    cluster.jobs.clear()


def test_cancel_with_an_unreachable_cluster(runs_dir, monkeypatch, tmp_path):
    from helpers import put_run

    put_run("demo", {"id": "r-z", "project": "demo", "status": "running", "started": "1", "steps": []})
    cluster = FakeCluster(tmp_path)
    cluster.fail_next["list_jobs"] = 1
    launcher = KubernetesLauncher(lambda: None, lambda: None, RunnerSettings.from_mapping(MINIMAL), cluster)
    monkeypatch.setattr(engine, "_launcher", launcher)
    with pytest.raises(engine.CancelError, match="unavailable"):
        engine.cancel_run("r-z")


def test_env_file_quotes_values_and_drops_odd_names():
    text = broker.env_file({"A": "x'; rm -rf /", "BAD NAME": "1", "B;": "2"})
    assert text == "export A='x'\"'\"'; rm -rf /'\n"


# ------------------------------------------------------------ the adapter on the official client
kubernetes = pytest.importorskip("kubernetes")


class _Api:
    def __init__(self, **handlers):
        self.handlers = handlers

    def __getattr__(self, name):
        return self.handlers[name]


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr("kubernetes.config.load_kube_config", lambda **k: None)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    return KubernetesCluster("runs")


def _raise(status, body=None):
    def call(*a, **k):
        error = kubernetes.client.ApiException(status=status, reason="nope")
        error.body = body
        raise error

    return call


def _job(condition=None):
    c = kubernetes.client
    conditions = [c.V1JobCondition(type=condition, status="True", reason="DeadlineExceeded")] if condition else None
    return c.V1Job(
        metadata=c.V1ObjectMeta(name="j", uid="u", annotations={"a": "b"}, creation_timestamp=datetime.now(UTC)),
        status=c.V1JobStatus(conditions=conditions),
    )


def test_adapter_jobs(adapter):
    adapter._batch = _Api(
        create_namespaced_job=lambda *a, **k: _job(),
        read_namespaced_job=lambda *a, **k: _job("Failed"),
        list_namespaced_job=lambda *a, **k: kubernetes.client.V1JobList(items=[_job()]),
        patch_namespaced_job=lambda *a, **k: None,
        delete_namespaced_job=_raise(404),
    )
    assert adapter.create_job({}).uid == "u"
    assert adapter.get_job("j").failed == "DeadlineExceeded"
    assert [j.annotations for j in adapter.list_jobs("x=y")] == [{"a": "b"}]
    adapter.annotate_job("j", {})
    adapter.delete_job("j")  # already gone
    adapter._batch = _Api(
        read_namespaced_job=_raise(404),
        create_namespaced_job=_raise(409, '{"message": "exists"}'),
        list_namespaced_job=_raise(403, "not json"),
    )
    assert adapter.get_job("j") is None
    with pytest.raises(AlreadyExists, match="exists"):
        adapter.create_job({})
    with pytest.raises(ClusterError, match="403"):
        adapter.list_jobs("")


def test_adapter_pods_and_services(adapter):
    c = kubernetes.client

    def pod(phase, state=None, init=None):
        def status(s):
            return [c.V1ContainerStatus(name="n", image="i", image_id="", ready=False, restart_count=0, state=s)]

        return c.V1Pod(
            metadata=c.V1ObjectMeta(name="p"),
            status=c.V1PodStatus(
                phase=phase,
                container_statuses=status(state) if state else None,
                init_container_statuses=status(init) if init else None,
                conditions=[c.V1PodCondition(type="x", status="False", message="unschedulable")],
            ),
        )

    waiting = c.V1ContainerState(waiting=c.V1ContainerStateWaiting(reason="ImagePullBackOff", message="no image"))
    ok = c.V1ContainerState(terminated=c.V1ContainerStateTerminated(exit_code=0, reason="Completed"))
    adapter._core = _Api(
        list_namespaced_pod=lambda *a, **k: c.V1PodList(items=[pod("Pending", waiting, ok)]),
        read_namespaced_pod=lambda *a, **k: pod("Failed"),
        create_namespaced_pod=lambda *a, **k: None,
        delete_namespaced_pod=lambda *a, **k: None,
        read_namespaced_pod_log=lambda *a, **k: "tail",
        read_namespaced_service=lambda *a, **k: c.V1Service(spec=c.V1ServiceSpec(cluster_ip="10.1.1.1")),
    )
    state = adapter.job_pod("j")
    assert state.reason == "ImagePullBackOff: no image: unschedulable" and not state.ended
    assert adapter.get_pod("p").ended
    adapter.create_pod({})
    adapter.delete_pod("p")
    assert adapter.pod_log("p", 3) == "tail" and adapter.service_ip("s") == "10.1.1.1"
    adapter._core = _Api(
        list_namespaced_pod=lambda *a, **k: c.V1PodList(items=[]),
        read_namespaced_service=_raise(404),
    )
    assert adapter.job_pod("j") is None
    with pytest.raises(ClusterError, match="cluster IP"):
        adapter.service_ip("s")


class _Socket:
    def __init__(self, code):
        self.written = b""
        self.frames = [(b"out", b"err")]
        self.returncode = code
        self.closed = False

    def write_stdin(self, data):
        self.written += data

    def is_open(self):
        return bool(self.frames)

    def update(self, timeout):
        self.current = self.frames.pop()

    def peek_stdout(self):
        return getattr(self, "current", (b"", b""))[0]

    def peek_stderr(self):
        return getattr(self, "current", (b"", b""))[1]

    def read_stdout(self, timeout):
        out, err = self.current
        self.current = (b"", err)
        return out

    def read_stderr(self, timeout):
        out, err = self.current
        self.current = (out, b"")
        return err

    def close(self):
        self.closed = True


def test_adapter_exec(adapter, monkeypatch):
    socket = _Socket(0)
    monkeypatch.setattr("kubernetes.stream.stream", lambda *a, **k: socket)
    result = adapter.exec("p", "c", ["cat"], b"x" * 100_000)
    assert (result.code, result.stdout, result.stderr) == (0, b"out", "err")
    assert socket.written == b"x" * 100_000 and socket.closed
    monkeypatch.setattr("kubernetes.stream.stream", lambda *a, **k: _Socket(None))
    with pytest.raises(ClusterError, match="exit code"):
        adapter.exec("p", "c", ["true"])
    monkeypatch.setattr("kubernetes.stream.stream", _raise(500))
    with pytest.raises(ClusterError, match="500"):
        adapter.exec("p", "c", ["true"])


def test_adapter_without_credentials(monkeypatch):
    def broken(**_):
        raise OSError("no file")

    monkeypatch.setattr("kubernetes.config.load_kube_config", broken)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    with pytest.raises(ClusterError, match="credentials"):
        KubernetesCluster("runs")
    loaded = []
    monkeypatch.setattr("kubernetes.config.load_incluster_config", lambda **k: loaded.append(1))
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.delenv("KUBECONFIG", raising=False)
    KubernetesCluster("runs")
    assert loaded
