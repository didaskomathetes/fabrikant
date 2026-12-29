"""CPU/memory usage of step pods: samples, engine, labels, storage and Prometheus export (issue #681)."""

from __future__ import annotations

import subprocess
import threading

import pytest
from helpers import approve_gate

from fabrikant import cancellation, engine, kpis, step_resources
from fabrikant.engine import run_loop
from fabrikant.execution import exchange
from fabrikant.execution.port import ExecutionRequest
from fabrikant.k8s import manifests, runtime
from fabrikant.k8s.request import PodRequest, step_label
from fabrikant.k8s.settings import K8sSettings
from fabrikant.runmodel import Run, RunStatus, Step, StepResources, StepStatus
from fabrikant.step_resources import ResourceSample, ResourceSampler, collect_usage, current_usage


class FakeSource:
    """Answers with the given samples in turn; the last one repeats."""

    def __init__(self, *samples: ResourceSample | None) -> None:
        self.samples = list(samples)

    def sample(self, pod_name: str) -> ResourceSample | None:
        return self.samples.pop(0) if len(self.samples) > 1 else self.samples[0]


class BrokenSource:
    def sample(self, pod_name: str) -> ResourceSample | None:
        raise RuntimeError("no metrics")


# ---------------------------------------------------------------- sampler
def test_sampler_aggregates_peak_and_average():
    now = [100.0]
    source = FakeSource(ResourceSample(0.5, 100), ResourceSample(1.5, 300))
    sampler = ResourceSampler(source, "pod", interval=10.0, clock=lambda: now[0])
    sampler.sample()
    now[0] += 2.0
    sampler.sample()
    assert sampler.stop() == StepResources(
        cpu_seconds=0.5 * 10 + 1.5 * 2,
        cpu_peak_cores=1.5,
        memory_avg_bytes=200.0,
        memory_peak_bytes=300,
        memory_samples=2,
    )


def test_sampler_uses_cumulative_cpu_and_peak_memory():
    now = [0.0]
    source = FakeSource(
        ResourceSample(cpu_seconds=1.0, memory_peak_bytes=100),
        ResourceSample(cpu_seconds=3.0, memory_peak_bytes=300),
    )
    sampler = ResourceSampler(source, "pod", interval=10.0, clock=lambda: now[0])
    sampler.sample()
    now[0] = 2.0
    sampler.sample()
    assert sampler.result() == StepResources(cpu_seconds=3.0, cpu_peak_cores=1.0, memory_peak_bytes=300)


def test_startup_and_outages_are_not_counted_as_cpu_time():
    now = [0.0]
    sampler = ResourceSampler(
        FakeSource(None, ResourceSample(1.0), ResourceSample(1.0)), "pod", interval=15.0, clock=lambda: now[0]
    )
    sampler.sample()
    now[0] = 900.0  # the pod waited for its image
    sampler.sample()
    assert sampler.result().cpu_seconds == 15.0
    now[0] = 1900.0  # no metrics for a while
    sampler.sample()
    assert sampler.result().cpu_seconds == 15.0 + step_resources.MAX_SAMPLE_GAP_S


@pytest.mark.parametrize(
    "source",
    [FakeSource(None), BrokenSource(), FakeSource(ResourceSample(-1.0, -5)), FakeSource(ResourceSample(float("nan")))],
)
def test_unknown_is_never_zero(source):
    sampler = ResourceSampler(source, "pod")
    sampler.sample()
    assert sampler.result() == StepResources() and sampler.result().to_dict() == {}


def test_background_sampling_runs_until_stop():
    seen = threading.Event()

    class Source:
        def sample(self, pod_name: str) -> ResourceSample | None:
            seen.set()
            return ResourceSample(memory_bytes=7)

    sampler = ResourceSampler(Source(), "pod", interval=0.01)
    sampler.start()
    assert seen.wait(5)
    sampler.stop()
    assert sampler._thread is not None and not sampler._thread.is_alive()


# ---------------------------------------------------------------- metrics API
class Reader:
    def __init__(self, payload):
        self.payload = payload

    def pod_metrics(self, name):
        return self.payload


def _source(payload):
    return step_resources.KubernetesPodMetricsSource(Reader(payload), "sandbox")


def test_metrics_source_reads_the_sandbox_container_only():
    sidecar = {"name": "mesh", "usage": {"cpu": "9", "memory": "9Gi"}}
    sandbox = {"name": "sandbox", "usage": {"cpu": "250000000n", "memory": "128Mi"}}
    assert _source({"containers": [sidecar, sandbox]}).sample("pod") == ResourceSample(0.25, 128 * 1024**2)
    for payload in (None, {}, {"containers": []}, {"containers": [sidecar]}):
        assert _source(payload).sample("pod") is None


def test_quantities():
    assert step_resources.parse_cpu_cores("1") == 1.0 and step_resources.parse_cpu_cores("bad") is None
    assert step_resources.parse_memory_bytes("2Gi") == 2 * 1024**3
    assert step_resources.parse_memory_bytes("bad") is None


def test_memory_peak_parsing():
    assert step_resources.parse_memory_peak("1048576\n") == 1048576
    for text in (None, "", "  ", "-1", "1.5", "100\n200", "x"):
        assert step_resources.parse_memory_peak(text) is None


class CgroupReader:
    def __init__(self, payload):
        self.payload = payload

    def pod_cgroup(self, name):
        return self.payload


def test_cgroup_source_reads_cpu_and_memory_peak():
    reader = CgroupReader({"cpu.stat": "usage_usec 2500000\n", "memory.peak": "1048576\n"})
    assert step_resources.CgroupMetricsSource(reader).sample("pod") == ResourceSample(
        cpu_seconds=2.5, memory_peak_bytes=1048576
    )
    for payload in ({}, {"cpu.stat": "bad"}, {"memory.peak": "bad"}, None):
        assert step_resources.CgroupMetricsSource(CgroupReader(payload)).sample("pod") is None


def test_composite_source_merges_and_ignores_broken_sources():
    class CgroupReaderOnly:
        def pod_cgroup(self, name):
            return {"cpu.stat": "usage_usec 2000000\n", "memory.peak": "4096\n"}

    metrics = _source({"containers": [{"name": "sandbox", "usage": {"cpu": "250m", "memory": "1Mi"}}]})
    source = step_resources.CompositeMetricsSource(
        BrokenSource(), step_resources.CgroupMetricsSource(CgroupReaderOnly()), metrics
    )
    assert source.sample("pod") == ResourceSample(
        cpu_cores=0.25, memory_bytes=1024**2, cpu_seconds=2.0, memory_peak_bytes=4096
    )
    assert step_resources.CompositeMetricsSource(BrokenSource()).sample("pod") is None


# ---------------------------------------------------------------- merge and stored form
def test_merge_adds_cpu_keeps_peaks_and_weights_the_average():
    left = StepResources(1.0, 2.0, 100.0, 10, 1)
    assert left.merge(StepResources(2.0, 1.0, 200.0, 30, 3)) == StepResources(3.0, 2.0, 175.0, 30, 4)
    assert left.merge(StepResources()) == left and StepResources().merge(StepResources()) == StepResources()


def test_stored_form_treats_invalid_values_as_unknown():
    data = {"cpu_seconds": float("inf"), "cpu_peak_cores": -1, "memory_avg_bytes": True, "memory_peak_bytes": 5}
    assert StepResources.from_dict(data) == StepResources(memory_peak_bytes=5)
    assert StepResources.from_dict({"cpu_seconds": "x"}) is None and StepResources.from_dict(None) is None


# ---------------------------------------------------------------- runtime
def _runtime(monkeypatch, source=None, **settings):
    """A runtime whose exchange and pod deletion are faked; the order of the calls is recorded."""
    rt = runtime.KubernetesRuntime(K8sSettings(namespace="steps", installation="inst", **settings), source)
    calls: list[str] = []
    monkeypatch.setattr(exchange, "start", lambda transport, request: "execution")
    monkeypatch.setattr(rt, "_delete", lambda selector: calls.append("delete") or 1)
    monkeypatch.setattr(runtime, "STOP_RETRY_S", 0)
    return rt, calls


def _request():
    return ExecutionRequest(session_id="sess", cmd=("true",), workdir="/w")


def test_runtime_adds_the_session_to_the_step_after_deleting_the_pod(monkeypatch):
    rt, calls = _runtime(monkeypatch, FakeSource(ResourceSample(1.0, 5)))
    with collect_usage("build") as usage:
        assert rt.start(_request()) == "execution"
    sampler = rt._samplers["sess"].sampler
    sampler.sample()
    stop = sampler.stop
    monkeypatch.setattr(ResourceSampler, "stop", lambda self: calls.append("collect") or stop())
    rt.stop("sess")
    rt.stop("sess")
    assert calls == ["delete", "collect", "delete"] and not rt._samplers
    assert usage.total().memory_peak_bytes == 5


def test_sampler_starts_without_pod_metrics_setting_and_not_outside_a_step(monkeypatch):
    class _CgroupCluster:
        def pod_cgroup(self, name):
            return {}

    monkeypatch.setattr(runtime, "runtime_api", lambda s: _CgroupCluster())
    rt, _ = _runtime(monkeypatch)
    with collect_usage("build"):
        rt.start(_request())
    assert rt._samplers["sess"].sampler is not None
    rt._samplers["sess"].sampler.signal_stop()
    rt, _ = _runtime(monkeypatch, FakeSource(None))
    rt.start(_request())
    assert not rt._samplers


def test_runtime_samples_cgroup_usage_for_an_agent_session_by_default(monkeypatch):
    class _CgroupCluster:
        def pod_cgroup(self, name):
            assert name == runtime.pod_name("sess")
            return {"cpu.stat": "usage_usec 2500000\n", "memory.peak": "1048576\n"}

    monkeypatch.setattr(runtime, "runtime_api", lambda s: _CgroupCluster())
    rt, calls = _runtime(monkeypatch)
    with collect_usage("build") as usage:
        rt.start(_request())
    sampler = rt._samplers["sess"].sampler
    sampler.sample()
    stop = sampler.stop
    monkeypatch.setattr(ResourceSampler, "stop", lambda self: calls.append("collect") or stop())
    rt.stop("sess")
    assert calls == ["delete", "collect"]
    assert usage.total().cpu_seconds == 2.5
    assert usage.total().memory_peak_bytes == 1048576


def test_sampling_problems_never_fail_an_execution(monkeypatch, caplog):
    def broken(*_args):
        raise RuntimeError("no kubeconfig")

    rt, _ = _runtime(monkeypatch, pod_metrics=True)
    monkeypatch.setattr(runtime, "runtime_api", broken)
    with collect_usage("build"):
        assert rt.start(_request()) == "execution"
    rt, _ = _runtime(monkeypatch, FakeSource(None))
    monkeypatch.setattr(ResourceSampler, "start", broken)
    with collect_usage("build"):
        assert rt.start(_request()) == "execution"
    assert not rt._samplers and len(caplog.records) == 2


# ---------------------------------------------------------------- engine
_GATE = """\
- name: changes
  type: agent
  backend: opencode
  model: m
  prompt: build it
- name: test
  type: shell
  cmd: pytest
  failure_kind: outcome
  fix_round: {max: 1, agent: changes}
"""
_WAIT = "- name: gate\n  type: human_gate\n  repo: o/r\n"


def _spec(projects_dir, tmp_path, name, steps):
    root = tmp_path / f"root-{name}"
    root.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@e"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    body = "\n".join("    " + line for line in steps.splitlines())
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {root}\nloops:\n  s:\n    steps:\n{body}\n"
    )


def _session(cpu, memory):
    """What a runtime does at the end of a sandbox session of the running step."""
    usage = current_usage()
    assert usage is not None
    usage.add(StepResources(cpu, cpu, float(memory), memory, 1))
    return usage.step_name


def _resources(rec, name):
    stored = engine.get_run(rec["id"], rec["project"])
    return next(s for s in stored["steps"] if s["name"] == name).get("resources")


def test_fix_rounds_count_towards_the_gate(runs_dir, projects_dir, tmp_path, monkeypatch):
    names = []
    results = [{"ok": False, "failure_kind": "outcome", "summary": "red", "output": "x"}, {"ok": True, "summary": "ok"}]

    def shell(ctx, step, emit):
        names.append(_session(1.0, 100))
        return results.pop(0)

    def agent(ctx, step, emit, backend, prompt):
        names.append(_session(5.0, 400))
        return {"ok": True, "summary": "done"}

    monkeypatch.setattr(engine, "_step_shell", shell)
    monkeypatch.setattr(engine, "_step_agent", lambda ctx, step, emit: agent(ctx, step, emit, "", ""))
    monkeypatch.setattr(engine, "_step_agent_backend", agent)
    _spec(projects_dir, tmp_path, "res_fix", _GATE)
    rec = run_loop("res_fix", "s")
    assert rec["status"] == "pass"
    assert names == ["changes", "test", "test", "test"]
    assert _resources(rec, "changes")["cpu_seconds"] == 5.0
    assert _resources(rec, "test") == StepResources(7.0, 5.0, 200.0, 400, 3).to_dict()
    assert current_usage() is None


def test_usage_from_before_a_pause_is_kept(runs_dir, projects_dir, tmp_path, monkeypatch):
    waits = [True, False]

    def gate(ctx, step, emit):
        _session(2.0, 50)
        if waits.pop(0):
            return {
                "ok": True,
                "needs_approval": True,
                "approval": {"reason": "criticality", "what": "w"},
                "summary": "wait",
            }
        return {"ok": True, "summary": "approved"}

    monkeypatch.setattr(engine, "_step_human_gate", gate)
    _spec(projects_dir, tmp_path, "res_pause", _WAIT)
    rec = run_loop("res_pause", "s")
    assert rec["status"] == "needs_approval"
    assert _resources(rec, "gate") == StepResources(2.0, 2.0, 50.0, 50, 1).to_dict()
    approve_gate("res_pause", rec["id"])
    rec = run_loop("res_pause", "s", resume_id=rec["id"])
    assert rec["status"] == "pass"
    assert _resources(rec, "gate") == StepResources(4.0, 2.0, 50.0, 50, 2).to_dict()


@pytest.mark.parametrize(
    "error", [subprocess.TimeoutExpired("pytest", 1), cancellation.RunCanceled(), RuntimeError("broken")]
)
def test_usage_survives_timeout_cancel_and_error(runs_dir, projects_dir, tmp_path, monkeypatch, error):
    def shell(ctx, step, emit):
        _session(1.0, 10)
        raise error

    monkeypatch.setattr(engine, "_step_shell", shell)
    _spec(projects_dir, tmp_path, "res_err", "- name: test\n  type: shell\n  cmd: pytest\n")
    rec = run_loop("res_err", "s")
    assert rec["status"] != "pass" and _resources(rec, "test")["cpu_seconds"] == 1.0


def test_a_step_without_samples_has_no_resources(runs_dir, projects_dir, tmp_path):
    _spec(projects_dir, tmp_path, "res_none", "- name: test\n  type: shell\n  cmd: 'true'\n")
    assert _resources(run_loop("res_none", "s"), "test") is None


# ---------------------------------------------------------------- labels, storage, export
def test_pod_labels_carry_sanitised_step_name():
    settings = K8sSettings(namespace="steps", installation="inst")
    labels = manifests.labels(settings, "sess", run_id="run-1", step_name="my step/name")
    assert labels[manifests.LABEL_RUN_ID] == "run-1"
    assert labels[manifests.LABEL_STEP] == step_label("my step/name")
    assert step_label("safe.step") == "safe.step"
    assert len(step_label("x" * 100)) <= 63
    req = PodRequest(
        session_id="s",
        image="i",
        ref="r",
        cmd=("true",),
        env_keys=(),
        in_bundle="/in",
        out_dir="/out",
        step_name="build",
    )
    assert PodRequest.from_json(req.to_json()).step_name == "build"


def test_the_pod_gets_the_name_of_the_running_step(monkeypatch):
    seen = []
    monkeypatch.setattr(runtime, "PodRequest", lambda **kw: seen.append(kw["step_name"]) or PodRequest(**kw))
    rt = runtime.KubernetesRuntime(K8sSettings(namespace="steps", installation="inst"))
    from fabrikant import sandbox

    cfg = sandbox.SandboxConfig.for_run()
    ex = type("E", (), {"ref": "r", "in_bundle": "/in", "out_dir": "/out"})()
    with collect_usage("build"):
        rt.command(cfg, "s1", ["true"], ex, {})  # pyright: ignore[reportArgumentType]
    rt.command(cfg, "s2", ["true"], ex, {})  # pyright: ignore[reportArgumentType]
    assert seen == ["build", ""]


@pytest.mark.parametrize(
    "extra",
    [
        {"resources": {"cpu_seconds": 1.5, "memory_peak_bytes": 3 * 1024**3}},
        {"usage": {"model": "m", "total_tokens": 3}},
        {"usage": {"model": "m"}, "resources": {"memory_avg_bytes": 2.5, "memory_samples": 4}},
        {"usage": {}},
        {},
    ],
)
def test_usage_and_resources_round_trip_through_store(store, extra):
    step = {"name": "test", "type": "shell", "status": "pass", **extra}
    record = {"id": "r1", "project": "p", "loop": "l", "status": "pass", "started": "2026-01-01T00:00:00"}
    store.create("p", "r1", {**record, "steps": [step]})
    assert store.get_record("r1")["steps"][0] == step


def test_kpis_and_prometheus_export_step_resources():
    step = Step(
        name="test",
        type="shell",
        status=StepStatus.PASS,
        resources=StepResources(cpu_seconds=2.5, memory_peak_bytes=512, memory_avg_bytes=200.0),
    )
    run = Run(id="r1", project="p", loop="l", status=RunStatus.PASS, steps=(step,))
    assert kpis.loop_kpis([run]).as_dict()["step_cpu_seconds"]["total"] == 2.5
    assert kpis.kpi_report([run])["total"]["step_memory_peak_bytes"] == {"count": 1, "avg": 512, "max": 512}
    text = kpis.render_prometheus([run])
    assert 'fabrikant_step_cpu_seconds{project="p",loop="l",step="test",step_type="shell"} 2.5' in text
    assert 'fabrikant_step_memory_peak_bytes{project="p",loop="l",step="test",step_type="shell"} 512' in text


def test_settings_pod_metrics_flag_and_validation():
    from fabrikant.k8s import settings as k8s_settings

    base = {
        "FABRIKANT_K8S_NAMESPACE": "steps",
        "FABRIKANT_K8S_INSTALLATION": "inst",
        "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
    }
    assert k8s_settings.K8sSettings.from_env(base).pod_metrics is False
    assert k8s_settings.K8sSettings.from_env({**base, "FABRIKANT_K8S_POD_METRICS": "true"}).pod_metrics is True
    with pytest.raises(k8s_settings.SettingsError):
        k8s_settings.K8sSettings.from_env({**base, "FABRIKANT_K8S_POD_METRICS": "maybe"})


def test_memory_above_two_gib_fits_the_column():
    from sqlalchemy import BigInteger

    from fabrikant.runs.schema import step_usage

    assert isinstance(step_usage.c.memory_peak_bytes.type, BigInteger)


def test_prometheus_memory_peak_is_the_maximum_over_runs():
    def run(run_id, peak):
        step = Step(name="test", type="shell", status=StepStatus.PASS, resources=StepResources(memory_peak_bytes=peak))
        return Run(id=run_id, project="p", loop="l", status=RunStatus.PASS, steps=(step,))

    text = kpis.render_prometheus([run("r1", 512), run("r2", 2048), run("r3", 100)])
    assert 'fabrikant_step_memory_peak_bytes{project="p",loop="l",step="test",step_type="shell"} 2048' in text


def _cluster_with_metrics(monkeypatch, answer):
    from kubernetes import client

    from fabrikant.k8s.cluster import Cluster

    calls = []

    def get(self, *args, **kwargs):
        calls.append(args)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(client.CustomObjectsApi, "get_namespaced_custom_object", get)
    return Cluster(client.CoreV1Api(client.ApiClient(client.Configuration())), "steps"), calls


def test_cluster_reads_pod_metrics_in_its_namespace(monkeypatch):
    kube, calls = _cluster_with_metrics(monkeypatch, {"containers": []})
    assert kube.pod_metrics("pod") == {"containers": []}
    assert calls == [("metrics.k8s.io", "v1beta1", "steps", "pods", "pod")]


def test_a_missing_grant_is_reported_once_and_stays_unknown(monkeypatch, caplog):
    from kubernetes.client.exceptions import ApiException

    kube, _ = _cluster_with_metrics(monkeypatch, ApiException(status=403))
    assert kube.pod_metrics("pod") is None and kube.pod_metrics("pod") is None
    assert len([r for r in caplog.records if "metrics.enabled=true" in r.getMessage()]) == 1
    kube, _ = _cluster_with_metrics(monkeypatch, ApiException(status=404))
    caplog.clear()
    assert kube.pod_metrics("pod") is None and not caplog.records
