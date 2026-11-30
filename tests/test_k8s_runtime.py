"""Kubernetes sandbox runtime without a cluster: settings, manifests, env handover, client flow, bounded reads.

The behaviour against a real cluster is covered by the runtime contract suite and the ``develop`` end to end
test (marker ``k8s``).
"""

from __future__ import annotations

import base64
import io
import json
import shlex
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("kubernetes")

from kubernetes.client.exceptions import ApiException  # noqa: E402
from kubernetes.stream.ws_client import ERROR_CHANNEL, STDERR_CHANNEL, STDOUT_CHANNEL  # noqa: E402

from fabrikant import sandbox  # noqa: E402
from fabrikant.k8s import client, cluster, manifests, runtime  # noqa: E402
from fabrikant.k8s.request import PodRequest, pod_name, session_label  # noqa: E402
from fabrikant.k8s.settings import K8sSettings, SettingsError, client_env  # noqa: E402

SETTINGS = K8sSettings(namespace="ns", proxy_url="http://10.0.0.5:8888")
_OK_STATUS = b"status: Success\n"


def _exit_status(code: int) -> bytes:
    return json.dumps(
        {
            "status": "Failure",
            "reason": "NonZeroExitCode",
            "details": {"causes": [{"reason": "ExitCode", "message": str(code)}]},
        }
    ).encode()


def _req(**kw) -> PodRequest:
    base = dict(
        session_id="claude_code-ABC123",
        image="img@sha256:1",
        ref="refs/x",
        cmd=("sh", "-c", "true"),
        env_keys=("TOKEN",),
        in_bundle="/x/base.bundle",
        out_dir="/x/out",
    )
    return PodRequest(**{**base, **kw})


# ── settings ──
def test_settings_require_a_namespace_and_validate_values():
    with pytest.raises(SettingsError, match="FABRIKANT_K8S_NAMESPACE"):
        K8sSettings.from_env({})
    s = K8sSettings.from_env({"FABRIKANT_K8S_NAMESPACE": " ns ", "FABRIKANT_K8S_STARTUP_TIMEOUT": "60"})
    assert (s.namespace, s.startup_timeout, s.pull_policy) == ("ns", 60, "IfNotPresent")
    for var, value in (
        ("FABRIKANT_K8S_STARTUP_TIMEOUT", "0"),
        ("FABRIKANT_K8S_MAX_SECONDS", "x"),
        ("FABRIKANT_K8S_PULL_POLICY", "Sometimes"),
        ("FABRIKANT_K8S_INSTALLATION", "a b"),
    ):
        with pytest.raises(SettingsError, match=var):
            K8sSettings.from_env({"FABRIKANT_K8S_NAMESPACE": "ns", var: value})


def test_client_env_carries_cluster_access_and_settings_only():
    host = {"HOME": "/h", "KUBECONFIG": "/k", "FABRIKANT_K8S_NAMESPACE": "ns", "GITHUB_TOKEN": "t", "PATH": "/p"}
    assert client_env(host) == {"HOME": "/h", "KUBECONFIG": "/k", "FABRIKANT_K8S_NAMESPACE": "ns"}


# ── request, names ──
def test_request_round_trips_and_names_are_dns_safe():
    req = _req(helper_paths=("/a",))
    assert PodRequest.from_json(req.to_json()) == req
    name = pod_name("Claude_Code-ABC123" * 5)
    assert len(name) <= 63 and name == name.lower() and set(name) <= set("abcdefghijklmnopqrstuvwxyz0123456789-")
    assert pod_name("a") != pod_name("b") and len(session_label("x")) == 32
    assert pod_name("___").startswith("fab-exec-") and "--" not in pod_name("___")


def test_quantity_and_ids():
    assert [manifests.quantity(v) for v in ("4g", "512m", "2048k", "4Gi", "100")] == [
        "4Gi",
        "512Mi",
        "2048Ki",
        "4Gi",
        "100",
    ]
    assert manifests._ids("") == (10001, 10001)
    assert manifests._ids("1000:2000") == (1000, 2000)
    assert manifests._ids("0:0") == (10001, 10001)  # never root
    assert manifests._ids("user") == (10001, 10001)


def test_helper_mounts_mount_parents_of_files_and_nested_paths_once(tmp_path):
    (tmp_path / "scripts" / "sub").mkdir(parents=True)
    f = tmp_path / "spec" / "check.sh"
    f.parent.mkdir()
    f.write_text("x")
    paths = (str(tmp_path / "scripts"), str(tmp_path / "scripts" / "sub"), str(f))
    assert manifests.helper_mounts(paths) == [str(tmp_path / "scripts"), str(tmp_path / "spec")]


# ── manifest ──
def test_pod_meets_restricted_pss_and_holds_no_secret(tmp_path):
    req = _req(memory="4g", cpus="2", helper_paths=(str(tmp_path),))
    pod = manifests.execution_pod(
        K8sSettings(namespace="ns", proxy_url=SETTINGS.proxy_url, runtime_class="gvisor"), req
    )
    spec = pod["spec"]
    assert spec["automountServiceAccountToken"] is False and spec["enableServiceLinks"] is False
    assert spec["securityContext"]["runAsNonRoot"] is True and spec["runtimeClassName"] == "gvisor"
    assert spec["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    [container] = spec["containers"]
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    secrets = next(v for v in spec["volumes"] if v["name"] == "secrets")
    assert secrets["emptyDir"]["medium"] == "Memory"
    assert container["resources"]["limits"] == {"memory": "4Gi", "cpu": "2"}
    assert {"name": "helper-0", "mountPath": str(tmp_path)} in container["volumeMounts"]
    env = {e["name"]: e["value"] for e in container["env"]}
    assert env["HTTPS_PROXY"] == env["https_proxy"] == SETTINGS.proxy_url and env["HOME"] == "/home/agent"
    assert "TOKEN" not in json.dumps(pod)  # only keys travel in the request, and not even those in the pod
    assert pod["metadata"]["labels"] == manifests.labels(SETTINGS, req.session_id)


def test_without_proxy_the_pod_has_no_proxy_variables():
    env = manifests.container_env(K8sSettings(namespace="ns"))
    assert not {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"} & set(env)


def test_run_script_deletes_the_env_file_before_the_command(tmp_path):
    """The run script sources the env file and removes it, then runs the entrypoint with stdin from the file."""
    script = manifests.RUN_SCRIPT.replace(manifests.ENV_FILE, str(tmp_path / "env"))
    script = script.replace(manifests.STDIN_FILE, str(tmp_path / "stdin"))
    (tmp_path / "env").write_bytes(client.env_file(("TOKEN",), {"TOKEN": "a 'b' $(c)"}, {}))
    (tmp_path / "stdin").write_text("from-stdin")
    env_path = shlex.quote(str(tmp_path / "env"))
    entry = f'printf %s "$TOKEN"; cat; if test -e {env_path}; then echo LEFT; fi'
    out = subprocess.run(["sh", "-c", script, "x", entry], check=True, capture_output=True, text=True).stdout
    assert out == "a 'b' $(c)from-stdin"  # quoted, not executed; the file was gone before the command ran


def test_run_command_carries_the_entrypoint_and_the_command():
    argv = manifests.run_command(_req(cmd=("agent", "--flag")))
    assert argv[:3] == ["sh", "-c", manifests.RUN_SCRIPT] and argv[-3:] == ["refs/x", "agent", "--flag"]
    assert argv[4] == sandbox.entrypoint_script()


# ── env handover ──
def test_env_file_keeps_listed_keys_and_lets_fixed_names_win():
    source = {"TOKEN": "v", "HOME": "/host", "HTTPS_PROXY": "evil", "OTHER": "x", "BAD-NAME": "y", "1X": "z"}
    out = client.env_file(("TOKEN", "HOME", "HTTPS_PROXY", "BAD-NAME", "1X", "MISSING"), source, {"HTTPS_PROXY": "p"})
    assert out == b"TOKEN=v\n"


# ── runtime ──
def test_runtime_command_names_keys_but_never_values(monkeypatch):
    monkeypatch.setenv("FABRIKANT_K8S_NAMESPACE", "ns")
    rt = runtime.KubernetesRuntime()
    ex = sandbox.Exchange(tmpdir=Path("/x/ex"), base="b", ref="refs/fabrikant/sandbox/s", session_id="s")
    cfg = sandbox.SandboxConfig(image="img")
    argv = rt.command(cfg, "s", ["agent"], ex, {"TOKEN": "secret-value"}, sandbox.ShellOptions(helper_files=("/h",)))
    assert argv[1:4] == ["-I", "-m", runtime.CLIENT_MODULE]  # -I: the worktree cwd cannot shadow a module
    assert "secret-value" not in " ".join(argv)
    req = PodRequest.from_json(argv[-1])
    assert req.env_keys == ("TOKEN",) and req.out_dir == "/x/ex/out" and req.helper_paths[-1] == "/h"
    assert rt.process_env({"TOKEN": "secret-value"})["TOKEN"] == "secret-value"
    assert rt.isolated is True and rt.name == "kubernetes"


def test_runtime_without_namespace_is_a_sandbox_error(monkeypatch):
    monkeypatch.delenv("FABRIKANT_K8S_NAMESPACE", raising=False)
    with pytest.raises(sandbox.SandboxError, match="FABRIKANT_K8S_NAMESPACE"):
        runtime.KubernetesRuntime()


def test_stop_sweep_and_diagnose_never_raise(monkeypatch):
    def boom(settings):
        raise RuntimeError("cluster down")

    monkeypatch.setattr(runtime, "runtime_api", boom)
    rt = runtime.KubernetesRuntime(SETTINGS)
    rt.stop("s")
    assert rt.sweep() == 0
    assert "cluster down" in (rt.diagnose() or "")


def test_diagnose_lists_pods_in_the_namespace(monkeypatch):
    seen = []
    api = NS(list_namespaced_pod=lambda ns, **kw: seen.append((ns, kw.get("limit"))))
    monkeypatch.setattr(runtime, "runtime_api", lambda s: api)
    assert runtime.KubernetesRuntime(SETTINGS).diagnose() is None and seen == [("ns", 1)]

    def forbidden(ns, **kw):
        raise ApiException(status=403, reason="Forbidden")

    monkeypatch.setattr(runtime, "runtime_api", lambda s: NS(list_namespaced_pod=forbidden))
    assert "403" in (runtime.KubernetesRuntime(SETTINGS).diagnose() or "")


def test_stop_deletes_only_the_session_pods(monkeypatch):
    calls = []
    monkeypatch.setattr(runtime, "runtime_api", lambda s: "api")
    monkeypatch.setattr(cluster, "delete_pods", lambda api, ns, sel: calls.append((ns, sel)) or 1)
    rt = runtime.KubernetesRuntime(SETTINGS)
    rt.stop("s1")
    assert rt.sweep() == 1
    assert calls[0] == ("ns", manifests.selector(SETTINGS, "s1")) and calls[1] == ("ns", manifests.selector(SETTINGS))
    assert manifests.LABEL_SESSION not in calls[1][1]


# ── client decisions ──
def _pod(phase="Pending", init=(), containers=(), reason=None):
    return NS(
        status=NS(phase=phase, reason=reason, init_container_statuses=list(init), container_statuses=list(containers))
    )


def _st(name, running=False, terminated=None, waiting=None):
    return NS(
        name=name,
        state=NS(
            running=NS() if running else None,
            terminated=NS(exit_code=terminated, reason="Error", message="gate: egress open")
            if terminated is not None
            else None,
            waiting=NS(reason=waiting, message="m") if waiting else None,
        ),
    )


def test_started_decision():
    assert client._started(_pod()) is None
    assert client._started(_pod("Running", containers=[_st(manifests.CONTAINER, running=True)])) is True
    with pytest.raises(cluster.ClusterError, match="ImagePullBackOff"):
        client._started(_pod(containers=[_st(manifests.CONTAINER, waiting="ImagePullBackOff")]))
    with pytest.raises(cluster.ClusterError, match="gate: egress open"):
        client._started(_pod("Failed", init=[_st("init", terminated=1)]))
    with pytest.raises(cluster.ClusterError, match="DeadlineExceeded"):
        client._started(_pod("Failed", reason="DeadlineExceeded"))


def test_client_runtime_failure_exits_125_without_result(monkeypatch, capsys):
    monkeypatch.delenv("FABRIKANT_K8S_NAMESPACE", raising=False)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    assert client.main([_req().to_json()]) == client.EX_RUNTIME
    assert "FABRIKANT_K8S_NAMESPACE" in capsys.readouterr().err


def test_main_reports_unexpected_client_errors_as_runtime_failure(monkeypatch, capsys):
    monkeypatch.setenv("FABRIKANT_K8S_NAMESPACE", "ns")

    def boom(*a):
        raise ConnectionResetError("websocket closed")

    monkeypatch.setattr(client, "execute", boom)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    assert client.main([_req().to_json()]) == client.EX_RUNTIME
    assert "websocket closed" in capsys.readouterr().err

    def api_boom(*a):
        raise ApiException(status=500, reason="boom")

    monkeypatch.setattr(client, "execute", api_boom)
    assert client.main([_req().to_json()]) == client.EX_RUNTIME
    assert "ApiException" in capsys.readouterr().err


def test_main_passes_stdin_and_returns_the_command_code(monkeypatch):
    monkeypatch.setenv("FABRIKANT_K8S_NAMESPACE", "ns")
    seen = {}

    def execute(req, settings, stdin, environ, sinks):
        seen.update(stdin=stdin, channels=set(sinks))
        return 7

    monkeypatch.setattr(client, "execute", execute)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: False, buffer=io.BytesIO(b"prompt")))
    assert client.main([_req().to_json()]) == 7
    assert seen == {"stdin": b"prompt", "channels": {STDOUT_CHANNEL, STDERR_CHANNEL}}


def test_build_input_places_files_at_their_pod_paths_and_holds_no_env(tmp_path):
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    helpers = tmp_path / "scripts"
    helpers.mkdir()
    (helpers / "h.sh").write_text("h")
    (helpers / "link").symlink_to("/etc/passwd")
    single = tmp_path / "one.sh"
    single.write_text("1")
    dest = tmp_path / "in.tar"
    client.build_input(_req(in_bundle=str(bundle), helper_paths=(str(helpers), str(single))), b"prompt", dest)
    with tarfile.open(dest) as tar:
        names = sorted(tar.getnames())
    expected = ["in/base.bundle", "in/stdin", f"{str(helpers).lstrip('/')}/h.sh", str(single).lstrip("/")]
    assert names == sorted(expected)


# ── exec streams with a fake websocket ──
class _FakeResp:
    """A finished exec: frames per channel, served one per ``update``; then the status channel."""

    def __init__(self, frames=(), status=_OK_STATUS):
        self.frames = list(frames)  # (channel, bytes)
        self.status, self.closed, self.sent = status, False, b""
        self._ready: dict[int, bytes] = {}

    def is_open(self):
        return bool(self.frames) or bool(self._ready)

    def update(self, timeout=0):
        if self.frames:
            ch, data = self.frames.pop(0)
            self._ready[ch] = self._ready.get(ch, b"") + data

    def peek_channel(self, ch, timeout=0):
        return bool(self._ready.get(ch))

    def read_channel(self, ch, timeout=0):
        if ch == ERROR_CHANNEL:
            return self.status
        return self._ready.pop(ch, b"")

    def write_stdin(self, data):
        self.sent += data

    def close(self):
        self.closed = True


def test_exit_code_from_the_status_channel():
    assert cluster.exit_code(_FakeResp()) == 0
    assert cluster.exit_code(_FakeResp(status=_exit_status(42))) == 42
    with pytest.raises(cluster.ClusterError):
        cluster.exit_code(_FakeResp(status=b""))
    with pytest.raises(cluster.ClusterError, match="no such container"):
        cluster.exit_code(_FakeResp(status=json.dumps({"status": "Failure", "message": "no such container"}).encode()))


def test_run_forwards_output_as_it_arrives_and_returns_the_code(monkeypatch):
    frames = [(STDOUT_CHANNEL, b"one\n"), (STDERR_CHANNEL, b"err\n"), (STDOUT_CHANNEL, b"two\n")]
    resp = _FakeResp(frames, status=_exit_status(3))
    monkeypatch.setattr(cluster, "_exec", lambda *a, **k: resp)
    seen: list[tuple[str, bytes]] = []

    class _Sink(io.BytesIO):
        def __init__(self, label):
            super().__init__()
            self.label = label

        def write(self, data):
            seen.append((self.label, bytes(data)))
            return super().write(data)

    out, err = _Sink("out"), _Sink("err")
    code = cluster.run("api", "ns", "p", "c", ["x"], {STDOUT_CHANNEL: out, STDERR_CHANNEL: err}, limit=100)
    assert code == 3 and resp.closed
    assert seen == [("out", b"one\n"), ("err", b"err\n"), ("out", b"two\n")]  # in arrival order, one by one


def test_run_stops_at_the_output_limit_and_keeps_what_was_forwarded(monkeypatch):
    resp = _FakeResp([(STDOUT_CHANNEL, b"x" * 60), (STDOUT_CHANNEL, b"y" * 60), (STDOUT_CHANNEL, b"z")])
    monkeypatch.setattr(cluster, "_exec", lambda *a, **k: resp)
    out = io.BytesIO()
    with pytest.raises(cluster.ClusterError, match="output"):
        cluster.run("api", "ns", "p", "c", ["x"], {STDOUT_CHANNEL: out}, limit=100)
    assert out.getvalue() == b"x" * 60 and resp.closed and resp.frames  # stopped before reading everything


def test_read_file_stops_at_the_limit(monkeypatch):
    big = base64.b64encode(b"x" * 3000)
    resp = _FakeResp([(STDOUT_CHANNEL, big[i : i + 100]) for i in range(0, len(big), 100)])
    monkeypatch.setattr(cluster, "_exec", lambda *a, **k: resp)
    with pytest.raises(cluster.ClusterError):
        cluster.read_file("api", "ns", "pod", "c", "/out/x", limit=300)
    assert resp.closed and resp.frames  # aborted before everything was read


def test_read_file_missing_and_ok(monkeypatch):
    monkeypatch.setattr(cluster, "_exec", lambda *a, **k: _FakeResp(status=_exit_status(3)))
    assert cluster.read_file("api", "ns", "pod", "c", "/x", limit=10) is None
    ok = _FakeResp([(STDERR_CHANNEL, b"noise"), (STDOUT_CHANNEL, base64.b64encode(b"ok") + b"\n")])
    monkeypatch.setattr(cluster, "_exec", lambda *a, **k: ok)
    assert cluster.read_file("api", "ns", "pod", "c", "/x", limit=10) == b"ok"
    monkeypatch.setattr(cluster, "_exec", lambda *a, **k: _FakeResp(status=_exit_status(1)))
    with pytest.raises(cluster.ClusterError, match="/x"):
        cluster.read_file("api", "ns", "pod", "c", "/x", limit=10)


def test_upload_sends_base64_and_reports_failure(monkeypatch):
    ok = _FakeResp()
    monkeypatch.setattr(cluster, "_exec", lambda *a, **k: ok)
    cluster.upload("api", "ns", "p", "c", io.BytesIO(b"x" * 1000), 1000, "cat >/dev/null")
    assert base64.b64decode(ok.sent) == b"x" * 1000 and ok.closed
    failed = _FakeResp([(STDERR_CHANNEL, b"tar: broken")], status=_exit_status(2))
    monkeypatch.setattr(cluster, "_exec", lambda *a, **k: failed)
    with pytest.raises(cluster.ClusterError, match="tar: broken"):
        cluster.upload("api", "ns", "p", "c", io.BytesIO(b"x"), 1, "false")


def test_exec_errors_become_cluster_errors(monkeypatch):
    def refused(*a, **k):
        raise ApiException(status=403, reason="Forbidden")

    monkeypatch.setattr(cluster, "stream", refused)
    with pytest.raises(cluster.ClusterError, match="403"):
        cluster._exec(NS(connect_get_namespaced_pod_exec=None), "ns", "p", "c", ["x"], stdin=False)


def test_wait_pod_times_out(monkeypatch):
    pod = NS(metadata=NS(resource_version="1"))
    api = NS(read_namespaced_pod=lambda name, ns, **kw: pod)
    monkeypatch.setattr(cluster, "_watch", lambda *a: iter(()))
    times = iter([0.0, 0.0, 10.0])
    with pytest.raises(cluster.ClusterError, match="5s"):
        cluster.wait_pod(api, "ns", "p", lambda p: None, timeout=5, clock=lambda: next(times))


def test_wait_pod_returns_on_a_watch_event_and_reports_deletion(monkeypatch):
    real_watch = cluster._watch
    pod = NS(metadata=NS(resource_version="1"))
    api = NS(read_namespaced_pod=lambda name, ns, **kw: pod)
    monkeypatch.setattr(cluster, "_watch", lambda *a: iter(["later"]))
    assert cluster.wait_pod(api, "ns", "p", lambda p: "done" if p == "later" else None, timeout=5) == "done"

    class _W:
        def stream(self, *a, **k):
            yield {"type": "DELETED", "object": pod}

        def stop(self):
            pass

    monkeypatch.setattr(cluster.watch, "Watch", _W)
    with pytest.raises(cluster.ClusterError, match="p"):
        list(real_watch(NS(list_namespaced_pod=None), "ns", "p", "1", 5))

    class _Gone(_W):
        def stream(self, *a, **k):
            raise ApiException(status=410, reason="Gone")
            yield  # pragma: no cover

    monkeypatch.setattr(cluster.watch, "Watch", _Gone)
    assert list(real_watch(NS(list_namespaced_pod=None), "ns", "p", "1", 5)) == []  # re-read by the caller


def test_waiting_failure_names_the_container():
    pod = _pod(init=[_st("init", waiting="ContainerCreating")], containers=[_st("sandbox", waiting="ErrImagePull")])
    assert cluster.waiting_failure(pod).startswith("sandbox: ErrImagePull")  # type: ignore[union-attr]
    assert cluster.waiting_failure(_pod(containers=[_st("sandbox", running=True)])) is None


# ── cluster helpers with a fake API ──
class _Api:
    def __init__(self, pods=(), fail=None):
        self.pods, self.fail, self.deleted = list(pods), fail, []

    def list_namespaced_pod(self, namespace, label_selector="", **kw):
        if self.fail:
            raise self.fail
        return NS(items=[NS(metadata=NS(name=n)) for n in self.pods])

    def delete_namespaced_pod(self, name, namespace, grace_period_seconds=None, **kw):
        if self.fail:
            raise self.fail
        self.deleted.append((name, grace_period_seconds))


def test_delete_pods_and_tolerated_404():
    api = _Api(["a", "b"])
    assert cluster.delete_pods(api, "ns", "x=y") == 2 and api.deleted == [("a", 0), ("b", 0)]
    cluster.delete_pod(_Api(fail=ApiException(status=404)), "ns", "gone")  # already gone: fine
    with pytest.raises(cluster.ClusterError):
        cluster.delete_pod(_Api(fail=ApiException(status=403, reason="Forbidden")), "ns", "p")
    with pytest.raises(cluster.ClusterError, match="403"):
        cluster.delete_pods(_Api(fail=ApiException(status=403, reason="Forbidden")), "ns", "x=y")


# ── client flow against a fake cluster ──
class _FakeCluster:
    """Stands in for the cluster helpers: records calls, serves the result bundle, runs a scripted command."""

    def __init__(self, result: bytes | None, exit_code=0, output=((STDOUT_CHANNEL, b"out"),)):
        self.result, self.exit_code, self.output = result, exit_code, output
        self.calls: list[tuple[str, str]] = []
        self.uploads: list[bytes] = []

    def install(self, monkeypatch):
        monkeypatch.setattr(cluster, "core_api", lambda settings, tmp: self)
        monkeypatch.setattr(cluster, "upload", self.upload)
        monkeypatch.setattr(cluster, "run", self.run)
        monkeypatch.setattr(cluster, "read_file", lambda api, ns, name, c, path, limit: self.result)
        monkeypatch.setattr(cluster, "delete_pod", lambda api, ns, name: self.calls.append(("delete", name)))
        monkeypatch.setattr(cluster, "wait_pod", lambda api, ns, name, decide, timeout: True)

    def create_namespaced_pod(self, namespace, body):
        self.calls.append(("create", body["metadata"]["name"]))

    def upload(self, api, ns, name, container, source, size, then):
        data = source.read()
        assert len(data) == size
        self.uploads.append(data)
        self.calls.append(("upload", then))

    def run(self, api, ns, name, container, command, sinks, limit):
        self.calls.append(("run", command[-1]))
        for ch, data in self.output:
            sinks[ch].write(data)
        return self.exit_code


def _uploaded_files(data: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers()}  # type: ignore[union-attr]


def test_execute_streams_input_runs_and_brings_the_result_back(tmp_path, monkeypatch):
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"BUNDLE")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(b"RESULT", exit_code=4)
    fake.install(monkeypatch)
    out = io.BytesIO()
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    code = client.execute(req, SETTINGS, b"prompt", {"TOKEN": "s3cret"}, {STDOUT_CHANNEL: out})
    assert code == 4 and out.getvalue() == b"out"
    assert (out_dir / sandbox.RESULT_BUNDLE_NAME).read_bytes() == b"RESULT"
    archive, env = fake.uploads
    files = _uploaded_files(archive)
    assert files["in/base.bundle"] == b"BUNDLE" and files["in/stdin"] == b"prompt"
    assert b"s3cret" not in archive  # the archive is written to disk: no credential in it
    assert env == b"TOKEN=s3cret\n"
    assert [c[0] for c in fake.calls] == ["create", "upload", "upload", "run", "delete"]
    assert manifests.ENV_FILE in fake.calls[2][1] and "umask 077" in fake.calls[2][1]


def test_execute_without_result_writes_none_and_deletes_the_pod_on_failure(tmp_path, monkeypatch):
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(None)
    fake.install(monkeypatch)
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    assert client.execute(req, SETTINGS, b"", {}, {STDOUT_CHANNEL: io.BytesIO()}) == 0
    assert not list(out_dir.iterdir())

    def broken_run(*a, **k):
        raise cluster.ClusterError("stream lost")

    monkeypatch.setattr(cluster, "run", broken_run)
    fake.calls.clear()
    with pytest.raises(cluster.ClusterError):
        client.execute(req, SETTINGS, b"", {}, {STDOUT_CHANNEL: io.BytesIO()})
    assert fake.calls[-1][0] == "delete"


def test_execute_refuses_an_environment_larger_than_the_memory_volume(tmp_path, monkeypatch):
    fake = _FakeCluster(None)
    fake.install(monkeypatch)
    big = {"TOKEN": "x" * (manifests.SECRETS_VOLUME_BYTES + 1)}
    with pytest.raises(cluster.ClusterError, match=str(manifests.SECRETS_VOLUME_BYTES)):
        client.execute(_req(), SETTINGS, b"", big, {})
    assert fake.calls == []  # refused before a pod exists
