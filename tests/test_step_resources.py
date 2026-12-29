"""Step pod usage samples, labels, storage and Prometheus export (issue #681)."""

from __future__ import annotations

from typing import Any, cast

import pytest

from fabrikant import kpis, step_resources
from fabrikant.k8s import manifests
from fabrikant.k8s.request import PodRequest, step_label
from fabrikant.k8s.settings import K8sSettings
from fabrikant.runmodel import Run, RunStatus, Step, StepResources, StepStatus


@pytest.fixture(autouse=True)
def _clean_pending():
    step_resources.reset_pending_resources()
    yield
    step_resources.reset_pending_resources()


def test_sampler_aggregates_peak_and_average_with_injected_clock():
    now = [0.0]

    def clock():
        return now[0]

    values = iter(
        [
            step_resources.ResourceSample(cpu_cores=0.5, memory_bytes=100),
            step_resources.ResourceSample(cpu_cores=1.5, memory_bytes=300),
        ]
    )
    sampler = step_resources.ResourceSampler(lambda _name: next(values), "pod", clock=clock)
    assert sampler.sample().cpu_cores == 0.5
    now[0] = 2.0
    sampler.sample()
    result = sampler.stop()
    assert result.cpu_seconds == 3.0  # 1.5 cores * 2 s
    assert result.cpu_peak_cores == 1.5
    assert result.memory_avg_bytes == 200.0
    assert result.memory_peak_bytes == 300


def test_sampler_unknown_never_zero():
    sampler = step_resources.ResourceSampler(lambda _name: None, "pod")
    assert sampler.result() == StepResources()
    assert sampler.sample() is None
    assert sampler.result() == StepResources()


def test_sampler_handles_source_errors_and_invalid_values():
    def broken(_name):
        raise RuntimeError("no metrics")

    assert step_resources.ResourceSampler(broken, "pod").sample() is None

    def source(_name):
        return step_resources.ResourceSample(cpu_cores=-1.0, memory_bytes=-5)

    sampler = step_resources.ResourceSampler(source, "pod")
    assert sampler.sample() is not None
    assert sampler.result() == StepResources()


def test_kubernetes_metrics_source_parses_quantities():
    class Cluster:
        def pod_metrics(self, name):
            assert name == "pod"
            return {"containers": [{"usage": {"cpu": "250000000n", "memory": "128Mi"}}]}

    sample = step_resources.KubernetesPodMetricsSource(Cluster()).sample("pod")
    assert sample == step_resources.ResourceSample(cpu_cores=0.25, memory_bytes=128 * 1024**2)
    assert step_resources.parse_cpu_cores("1") == 1.0
    assert step_resources.parse_cpu_cores("bad") is None
    assert step_resources.parse_memory_bytes("2Gi") == 2 * 1024**3
    assert step_resources.parse_memory_bytes("bad") is None


def test_kubernetes_metrics_source_missing_data_is_unknown():
    def cluster(payload):
        return type("C", (), {"pod_metrics": lambda self, name, payload=payload: payload})()

    for payload in (None, {}, {"containers": []}, {"containers": [{}]}):
        assert step_resources.KubernetesPodMetricsSource(cluster(payload)).sample("pod") is None


def test_record_and_take_resources_merges_sessions():
    assert step_resources.take_resources("r", "s") is None
    step_resources.record_resources("r", "s", StepResources(cpu_seconds=1.0, memory_peak_bytes=10))
    step_resources.record_resources(
        "r", "s", StepResources(cpu_seconds=2.0, cpu_peak_cores=1.0, memory_avg_bytes=20.0, memory_peak_bytes=30)
    )
    step_resources.record_resources("", "s", StepResources(cpu_seconds=9.0))
    merged = step_resources.take_resources("r", "s")
    assert merged.cpu_seconds == 3.0 and merged.cpu_peak_cores == 1.0
    assert merged.memory_avg_bytes == 20.0 and merged.memory_peak_bytes == 30
    assert step_resources.take_resources("r", "s") is None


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


def test_resources_round_trip_through_store(store):
    record = {
        "id": "r1",
        "project": "p",
        "loop": "l",
        "status": "pass",
        "started": "2026-01-01T00:00:00",
        "steps": [
            {
                "name": "test",
                "type": "shell",
                "status": "pass",
                "resources": {"cpu_seconds": 1.5, "memory_peak_bytes": 1024},
            }
        ],
    }
    store.create("p", "r1", record)
    assert store.get_record("r1")["steps"][0]["resources"] == {"cpu_seconds": 1.5, "memory_peak_bytes": 1024}


def test_kpis_and_prometheus_export_step_resources():
    step = Step(
        name="test",
        type="shell",
        status=StepStatus.PASS,
        resources=StepResources(cpu_seconds=2.5, memory_peak_bytes=512, memory_avg_bytes=200.0),
    )
    run = Run(id="r1", project="p", loop="l", status=RunStatus.PASS, steps=(step,))
    assert kpis.loop_kpis([run]).as_dict()["step_cpu_seconds"]["total"] == 2.5
    assert kpis.kpi_report([run])["total"]["step_memory_peak_bytes"]["total"] == 512
    text = kpis.render_prometheus([run])
    assert 'fabrikant_step_cpu_seconds{project="p",loop="l",step="test",step_type="shell"} 2.5' in text
    assert 'fabrikant_step_memory_peak_bytes{project="p",loop="l",step="test",step_type="shell"} 512' in text


def test_runtime_samples_and_records_usage(monkeypatch):
    from fabrikant.k8s import runtime
    from fabrikant.k8s.request import pod_name

    source = step_resources.KubernetesPodMetricsSource(
        type("C", (), {"pod_metrics": lambda self, n: {"containers": [{"usage": {"cpu": "500m", "memory": "1Ki"}}]}})()
    )
    settings = K8sSettings(namespace="steps", installation="inst")
    rt = runtime.KubernetesRuntime(settings, metrics_source=source)
    monkeypatch.setattr(runtime, "runtime_api", lambda s: s)
    monkeypatch.setattr(step_resources.ResourceSampler, "start", lambda self: None)
    rt._start_sampler("sess", {"FABRIKANT_RUN_ID": "r1", "FABRIKANT_STEP_NAME": "build"})
    rt._samplers["sess"][0].sample()
    rt._stop_sampler("sess")
    assert step_resources.take_resources("r1", "build") is not None
    assert pod_name("sess").startswith("fab-exec-")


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


def test_runtime_without_metrics_does_not_sample():
    from fabrikant.k8s import runtime

    settings = K8sSettings(namespace="steps", installation="inst")
    rt = runtime.KubernetesRuntime(settings)
    assert rt._resource_source() is None
    rt._start_sampler("s", {"FABRIKANT_RUN_ID": "r1", "FABRIKANT_STEP_NAME": "build"})
    rt._stop_sampler("s")


def test_runtime_command_labels_step_and_starts_sampler(monkeypatch):
    from fabrikant.k8s import runtime

    settings = K8sSettings(namespace="steps", installation="inst")
    source = type("S", (), {"sample": staticmethod(lambda name: step_resources.ResourceSample(cpu_cores=1.0))})()
    rt = runtime.KubernetesRuntime(settings, metrics_source=source)
    started = []
    monkeypatch.setattr(step_resources.ResourceSampler, "start", lambda self: started.append(self))
    cfg = type(
        "C",
        (),
        {
            "image": "img",
            "memory": "",
            "cpus": "",
            "cpu_request": "",
            "memory_request": "",
            "work_size": "",
            "tmp_size": "",
            "user": "",
            "egress": "agent",
            "helper_scripts": (),
        },
    )()
    exchange = type("E", (), {"ref": "r", "in_bundle": "/in", "out_dir": "/out"})()
    argv = rt.command(
        cast(Any, cfg),
        "sess",
        ["true"],
        cast(Any, exchange),
        {"FABRIKANT_RUN_ID": "r1", "FABRIKANT_STEP_NAME": "build"},
    )
    assert started and argv[-4:-1] == ["-I", "-m", "fabrikant.k8s.client"]
    assert '"step_name":"build"' in argv[-1]
    sampler = rt._samplers["sess"][0]
    sampler.sample()
    rt._stop_sampler("sess")
    assert step_resources.take_resources("r1", "build") is not None


def test_engine_attaches_pending_resources():
    from fabrikant import engine_step

    step_resources.record_resources("r1", "build", StepResources(cpu_seconds=1.0, memory_peak_bytes=42))
    record = {}
    rn = type("R", (), {"run_id": "r1"})()
    engine_step._attach_step_resources(rn, "build", record)
    assert record == {"resources": {"cpu_seconds": 1.0, "memory_peak_bytes": 42}}
    engine_step._attach_step_resources(rn, "build", {})
    assert record == {"resources": {"cpu_seconds": 1.0, "memory_peak_bytes": 42}}


def test_a_long_gap_before_a_sample_is_not_counted_as_cpu_time():
    now = [0.0]
    source = lambda _name: step_resources.ResourceSample(cpu_cores=1.0)  # noqa: E731
    sampler = step_resources.ResourceSampler(source, "pod", clock=lambda: now[0], interval=3600)
    sampler.start()
    now[0] = 900.0  # the pod waited for its image
    sampler.sample()
    assert sampler.stop().cpu_seconds == step_resources.MAX_SAMPLE_GAP_S


def test_merged_average_is_weighted_by_samples():
    step_resources.record_resources("r", "s", StepResources(memory_avg_bytes=100.0), 1)
    step_resources.record_resources("r", "s", StepResources(memory_avg_bytes=200.0), 3)
    step_resources.record_resources("r", "s", StepResources(cpu_seconds=1.0), 0)
    assert step_resources.take_resources("r", "s") == StepResources(cpu_seconds=1.0, memory_avg_bytes=175.0)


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


def test_no_cluster_client_means_no_samples_and_no_failure(monkeypatch):
    from fabrikant.k8s import runtime

    def broken(_settings):
        raise RuntimeError("no kubeconfig")

    monkeypatch.setattr(runtime, "runtime_api", broken)
    rt = runtime.KubernetesRuntime(K8sSettings(namespace="steps", installation="inst", pod_metrics=True))
    rt._start_sampler("s", {"FABRIKANT_RUN_ID": "r1", "FABRIKANT_STEP_NAME": "build"})
    assert not rt._samplers


def test_background_sampling_runs_until_stop():
    import threading

    seen = threading.Event()

    def source(_name):
        seen.set()
        return step_resources.ResourceSample(memory_bytes=7)

    sampler = step_resources.ResourceSampler(source, "pod", interval=0.01)
    sampler.start()
    assert seen.wait(5)
    sampler.stop()
    assert sampler.sample() is not None and sampler.result().memory_peak_bytes == 7


def test_peek_keeps_the_pending_usage():
    step_resources.record_resources("r", "s", StepResources(cpu_seconds=1.0))
    assert step_resources.peek_resources("r", "s") == step_resources.take_resources("r", "s")
    assert step_resources.peek_resources("r", "s") is None
