"""Tests for shell-step progress sampling (#673): output activity, CPU rate, live series."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from typing import Any, cast

import pytest

from fabrikant import config, metrics, procs, step_progress
from fabrikant import observability_live as live
from fabrikant.execution.port import SandboxRuntime
from fabrikant.observability import Correlation, Event, EventPipeline, Level


class _Clock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Cpu:
    def __init__(self, value: float | None = 10.0) -> None:
        self.value = value

    def cpu_seconds(self) -> float | None:
        return self.value


def test_sampler_emits_output_age_and_cpu_rate_without_text():
    clock, cpu, events = _Clock(), _Cpu(10.0), []
    sampler = step_progress.StepProgressSampler(events.append, interval=1.0, clock=clock, cpu_source=cpu)
    first = sampler.sample()
    assert first == {
        "output_bytes": 0,
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "last_output_age_s": None,
        "cpu_seconds": 10.0,
        "cpu_rate": None,
        "cpu_known": True,
    }
    clock.now = 101.0
    sampler.record_output("stdout", 5)
    sampler.record_output("stderr", 3)
    sampler.record_output("stdout", 0)  # ignored
    clock.now = 103.0
    cpu.value = 14.0
    second = sampler.sample()
    assert sampler.output_bytes == 8
    assert second["output_bytes"] == 8 and second["stdout_bytes"] == 5 and second["stderr_bytes"] == 3
    assert second["last_output_age_s"] == 2.0
    assert second["cpu_seconds"] == 14.0
    assert second["cpu_rate"] == pytest.approx(4.0 / 3.0)
    assert events == [first, second]
    text = repr(events)
    assert "hello" not in text and "output_text" not in text


def test_sampler_unknown_cpu_is_none_never_zero():
    clock = _Clock()
    for source in (None, _Cpu(None), _Cpu(float("nan")), _Cpu(-1.0)):
        sampler = step_progress.StepProgressSampler([].append, interval=1.0, clock=clock, cpu_source=source)
        attrs = sampler.sample()
        assert attrs["cpu_seconds"] is None and attrs["cpu_rate"] is None and attrs["cpu_known"] is False

    class Broken:
        def cpu_seconds(self):
            raise RuntimeError("no /proc")

    attrs = step_progress.StepProgressSampler([].append, interval=1.0, clock=clock, cpu_source=Broken()).sample()
    assert attrs["cpu_seconds"] is None and attrs["cpu_known"] is False


def test_sampler_cpu_rate_handles_first_sample_clock_exception_and_negative_delta():
    clock, cpu = _Clock(), _Cpu(1.0)
    sampler = step_progress.StepProgressSampler([].append, interval=1.0, clock=clock, cpu_source=cpu)
    sampler.sample()
    clock.now = 100.0  # same time: no rate
    assert sampler.sample()["cpu_rate"] is None
    clock.now = 102.0
    cpu.value = 0.5  # non-monotonic CPU reading: no rate
    assert sampler.sample()["cpu_rate"] is None
    clock.now = 104.0
    cpu.value = 2.5
    assert sampler.sample()["cpu_rate"] == pytest.approx(1.0)


def test_sampler_invalid_interval_rejected():
    for bad in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            step_progress.StepProgressSampler([].append, interval=bad)


def test_sampler_emit_error_is_swallowed(caplog):
    def broken(_attrs):
        raise RuntimeError("sink down")

    with caplog.at_level(logging.WARNING):
        attrs = step_progress.StepProgressSampler(broken, interval=1.0, clock=_Clock()).sample()
    assert attrs["output_bytes"] == 0
    assert "step progress emit failed" in caplog.text


def test_sampler_starts_and_stops_with_context_and_never_emits_after_stop():
    events = []
    sampler = step_progress.StepProgressSampler(events.append, interval=0.01, clock=time.monotonic)
    sampler.start()
    sampler.start()  # idempotent
    deadline = time.monotonic() + 2
    while not events and time.monotonic() < deadline:
        time.sleep(0.01)
    assert events
    sampler.stop()
    count = len(events)
    time.sleep(0.05)
    assert len(events) == count
    with step_progress.StepProgressSampler(events.append, interval=0.01, clock=time.monotonic) as ctx:
        assert ctx is not None


def test_sampler_stop_discards_in_flight_sample_after_slow_cpu_read():
    started, release = threading.Event(), threading.Event()
    events = []

    class BlockingCpu:
        def cpu_seconds(self):
            started.set()
            release.wait(5)
            return 1.0

    sampler = step_progress.StepProgressSampler(
        events.append, interval=0.01, clock=time.monotonic, cpu_source=BlockingCpu()
    )
    sampler.start()
    try:
        assert started.wait(2)
        sampler.stop()
        assert events == []
        count = len(events)
    finally:
        release.set()
    time.sleep(0.05)
    assert len(events) == count
    assert events == []


def test_parse_cpu_stat():
    assert step_progress.parse_cpu_stat("usage_usec 2500000\nuser_usec 1\n") == 2.5
    assert step_progress.parse_cpu_stat("usage_usec 0\n") == 0.0
    assert step_progress.parse_cpu_stat("") is None
    assert step_progress.parse_cpu_stat(None) is None
    assert step_progress.parse_cpu_stat("usage_usec nope\n") is None
    assert step_progress.parse_cpu_stat("usage_usec -5\n") is None
    assert step_progress.parse_cpu_stat("other 1\n") is None


def test_cgroup_cpu_source_reads_or_reports_unknown():
    assert step_progress.CgroupCpuSource(lambda: "usage_usec 1000000\n").cpu_seconds() == 1.0

    def broken():
        raise OSError("gone")

    assert step_progress.CgroupCpuSource(broken).cpu_seconds() is None


def test_command_cgroup_cpu_source():
    ok = step_progress.CommandCgroupCpuSource(["sh", "-c", "printf 'usage_usec 3000000\\n'"])
    assert ok.cpu_seconds() == 3.0
    bad = step_progress.CommandCgroupCpuSource(["sh", "-c", "exit 3"])
    assert bad.cpu_seconds() is None
    missing = step_progress.CommandCgroupCpuSource(["definitely-not-a-command-xyz"])
    assert missing.cpu_seconds() is None


def _stat_line(
    pid: int,
    comm: str,
    pgrp: int,
    utime: int,
    stime: int,
    cutime: int = 0,
    cstime: int = 0,
    *,
    session: int | None = None,
) -> str:
    # state ppid pgrp session tty tpgid flags minflt cminflt majflt cmajflt utime stime cutime cstime
    fields = [
        "S",
        "1",
        str(pgrp),
        str(pgrp if session is None else session),
        "0",
        "0",
        "0",
        "0",
        "0",
        "0",
        "0",
        str(utime),
        str(stime),
        str(cutime),
        str(cstime),
    ]
    return f"{pid} ({comm}) " + " ".join(fields) + "\n"


def test_process_tree_cpu_source_sums_process_group(tmp_path):
    proc = tmp_path / "proc"
    for pid, comm, pgrp, u, s in [
        (100, "sh (child)", 100, 10, 5),
        (101, "worker", 100, 20, 5),
        (102, "other", 999, 100, 100),
    ]:
        d = proc / str(pid)
        d.mkdir(parents=True)
        (d / "stat").write_text(_stat_line(pid, comm, pgrp, u, s))
    (proc / "self").mkdir()
    (proc / "200").mkdir()
    (proc / "200" / "stat").write_text("200 (broken no paren\n")
    (proc / "300").mkdir()
    (proc / "300" / "stat").write_text(_stat_line(300, "bad", 100, 1, 1)[:-1].replace(" 1 1", " x x"))
    source = step_progress.ProcessTreeCpuSource(proc_root=str(proc), ticks=10)
    assert source.cpu_seconds() is None  # pid not bound yet
    source.set_pid(100)
    assert source.cpu_seconds() == pytest.approx((15 + 25) / 10)
    source.set_pid(9999)
    assert source.cpu_seconds() is None


def test_process_tree_cpu_source_counts_child_in_own_process_group_of_the_session(tmp_path):
    proc = tmp_path / "proc"
    for pid, comm, pgrp, session, u, s in [
        (100, "sh", 100, 100, 10, 5),
        (101, "pytest", 101, 100, 20, 5),  # GNU timeout / job control: own pgrp, same session
        (102, "other", 102, 102, 100, 100),  # different session: not counted
    ]:
        d = proc / str(pid)
        d.mkdir(parents=True)
        (d / "stat").write_text(_stat_line(pid, comm, pgrp, u, s, session=session))
    source = step_progress.ProcessTreeCpuSource(100, proc_root=str(proc), ticks=10)
    assert source.cpu_seconds() == pytest.approx((15 + 25) / 10)


def test_process_tree_cpu_source_keeps_reaped_child_cpu_time(tmp_path):
    proc = tmp_path / "proc"
    parent = proc / "100"
    child = proc / "101"
    for directory in (parent, child):
        directory.mkdir(parents=True)
    (parent / "stat").write_text(_stat_line(100, "sh", 100, 10, 5))
    (child / "stat").write_text(_stat_line(101, "worker", 100, 20, 5))
    source = step_progress.ProcessTreeCpuSource(100, proc_root=str(proc), ticks=10)
    before = source.cpu_seconds()
    assert before == pytest.approx((15 + 25) / 10)
    # The worker exited; its time moved to the parent's cutime/cstime.
    (child / "stat").unlink()
    child.rmdir()
    (parent / "stat").write_text(_stat_line(100, "sh", 100, 10, 5, cutime=20, cstime=5))
    after = source.cpu_seconds()
    assert before is not None and after is not None
    assert after == pytest.approx(before)
    assert after >= before


def test_process_tree_cpu_source_rejects_short_stat_lines(tmp_path):
    proc = tmp_path / "proc"
    (proc / "5").mkdir(parents=True)
    # Fewer than 15 fields (no cutime/cstime): ignored as unreadable/incomplete.
    (proc / "5" / "stat").write_text("5 (x) S 1 5 5 0 0 0 0 0 0 0 1 1\n")
    assert step_progress.ProcessTreeCpuSource(5, proc_root=str(proc), ticks=10).cpu_seconds() is None


def test_process_tree_cpu_source_edge_cases(tmp_path):
    assert step_progress.ProcessTreeCpuSource(123, proc_root=str(tmp_path / "missing")).cpu_seconds() is None
    proc = tmp_path / "proc"
    (proc / "5").mkdir(parents=True)
    (proc / "5" / "stat").write_text(_stat_line(5, "x", 5, 1, 1))
    assert step_progress.ProcessTreeCpuSource(5, proc_root=str(proc), ticks=0).cpu_seconds() is None


def test_configured_step_progress_interval_default_and_parsing(caplog):
    assert config.configured_step_progress_interval({}) == 0.0
    assert config.configured_step_progress_interval({config.STEP_PROGRESS_INTERVAL_ENV: "0"}) == 0.0
    assert config.configured_step_progress_interval({config.STEP_PROGRESS_INTERVAL_ENV: " 2.5 "}) == 2.5
    with caplog.at_level(logging.WARNING):
        assert config.configured_step_progress_interval({config.STEP_PROGRESS_INTERVAL_ENV: "-1"}) == 0.0
        assert config.configured_step_progress_interval({config.STEP_PROGRESS_INTERVAL_ENV: "abc"}) == 0.0
    assert config.STEP_PROGRESS_INTERVAL_ENV in caplog.text


def test_gauge_and_step_progress_live_series():
    age = metrics.Gauge("t_age", "test", ["project", "run_id", "step"])
    rate = metrics.Gauge("t_rate", "test", ["project", "run_id", "step"])
    sink = live.StepProgressSink(output_age=age, cpu_rate=rate)
    event = Event(
        kind=step_progress.STEP_PROGRESS_KIND,
        correlation=Correlation(project="p", run_id="r", step="s"),
        attributes={"last_output_age_s": 2.0, "cpu_rate": 0.5},
    )
    sink.handle(event)
    assert age.value(project="p", run_id="r", step="s") == 2.0
    assert rate.value(project="p", run_id="r", step="s") == 0.5
    assert age.value(project="p", run_id="r", step="other") is None
    sink.handle(
        Event(
            kind=step_progress.STEP_PROGRESS_KIND,
            correlation=Correlation(project="p", run_id="r", step="unknown"),
            attributes={"last_output_age_s": None, "cpu_rate": None},
        )
    )
    assert age.value(project="p", run_id="r", step="unknown") is None
    assert rate.value(project="p", run_id="r", step="unknown") is None
    sink.handle(Event(kind="log"))
    assert 't_age{project="p",run_id="r",step="s"} 2.0' in age.render()
    assert "TYPE t_rate gauge" in rate.render()


def test_step_progress_sink_removes_unknown_cpu_and_finished_series():
    age = metrics.Gauge("t_clear_age", "test", ["project", "run_id", "step"])
    rate = metrics.Gauge("t_clear_rate", "test", ["project", "run_id", "step"])
    sink = live.StepProgressSink(output_age=age, cpu_rate=rate)
    labels = {"project": "p", "run_id": "r", "step": "s"}

    def emit(**attributes):
        sink.handle(
            Event(
                kind=step_progress.STEP_PROGRESS_KIND,
                correlation=Correlation(project="p", run_id="r", step="s"),
                attributes=attributes,
            )
        )

    emit(last_output_age_s=2.0, cpu_rate=0.5)
    assert age.value(**labels) == 2.0 and rate.value(**labels) == 0.5
    emit(last_output_age_s=3.0, cpu_rate=None)
    assert age.value(**labels) == 3.0 and rate.value(**labels) is None
    emit(last_output_age_s=4.0, cpu_rate=1.0)
    assert rate.value(**labels) == 1.0
    emit(finished=True)
    assert age.value(**labels) is None and rate.value(**labels) is None
    assert "t_clear_age{" not in age.render() and "t_clear_rate{" not in rate.render()

    gauge = metrics.Gauge("t_remove", "test", ["x"])
    gauge.set(1.0, x="a")
    gauge.remove(x="a")
    assert gauge.value(x="a") is None
    gauge.remove(x="missing")  # idempotent


def test_gauge_rejects_non_finite_and_live_sinks_include_series():
    gauge = metrics.Gauge("t_gauge_invalid", "test", ["x"])
    with pytest.raises(ValueError):
        gauge.set(float("nan"))
    assert live.STEP_PROGRESS_SERIES in live.live_sinks()


def test_live_pipeline_exposes_step_progress_series():
    age = metrics.Gauge("t_pipeline_age", "test", ["project", "run_id", "step"])
    rate = metrics.Gauge("t_pipeline_rate", "test", ["project", "run_id", "step"])
    EventPipeline([live.StepProgressSink(age, rate)]).emit(
        Event(
            kind=step_progress.STEP_PROGRESS_KIND,
            correlation=Correlation(project="p", run_id="r", step="s"),
            attributes={"last_output_age_s": 4.0, "cpu_rate": 1.0},
        )
    )
    assert age.value(project="p", run_id="r", step="s") == 4.0
    assert rate.value(project="p", run_id="r", step="s") == 1.0


class _Activity:
    def __init__(self) -> None:
        self.pid = None
        self.outputs: list[tuple[str, int]] = []

    def started(self, pid: int) -> None:
        self.pid = pid

    def record_output(self, stream: str, nbytes: int) -> None:
        self.outputs.append((stream, nbytes))


def test_run_group_with_activity_streams_output_and_records_bytes():
    activity = _Activity()
    p = procs.run_group(["sh", "-c", "printf out; printf err >&2; exit 4"], timeout=10, activity=activity)
    assert (p.returncode, p.stdout, p.stderr) == (4, "out", "err")
    assert activity.pid is not None
    assert "".join(s for s, _ in activity.outputs).count("stdout") == 1
    assert sum(n for s, n in activity.outputs if s == "stdout") == 3
    assert sum(n for s, n in activity.outputs if s == "stderr") == 3


def test_run_group_with_activity_preserves_utf8_and_universal_newlines():
    activity = _Activity()
    p = procs.run_group(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write('ü✔\\r\\n'.encode() * 3000)"],
        timeout=10,
        activity=activity,
    )
    assert p.returncode == 0
    assert p.stdout == "ü✔\n" * 3000
    assert "\ufffd" not in p.stdout
    assert sum(n for stream, n in activity.outputs if stream == "stdout") == len("ü✔\r\n".encode()) * 3000


def test_run_group_with_activity_waits_for_background_pipe_until_deadline():
    activity = _Activity()
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        procs.run_group(["sh", "-c", "sleep 0.6 & printf out"], timeout=0.2, activity=activity)
    assert time.monotonic() - started >= 0.15
    assert exc.value.output == "out"


def test_run_group_with_activity_timeout_kills_background_child(tmp_path):
    activity = _Activity()
    marker = tmp_path / "late"
    with pytest.raises(subprocess.TimeoutExpired):
        procs.run_group(
            ["sh", "-c", 'printf out; (sleep 0.4; : > "$1") &', "sh", str(marker)],
            timeout=0.2,
            activity=activity,
        )
    time.sleep(0.5)
    assert not marker.exists()


def test_run_group_with_activity_cancel_kills_background_child(tmp_path):
    from fabrikant.cancellation import RunCanceled

    activity = _Activity()
    marker = tmp_path / "late"
    started = time.monotonic()
    with pytest.raises(RunCanceled):
        procs.run_group(
            ["sh", "-c", 'printf out; (sleep 0.4; : > "$1") &', "sh", str(marker)],
            timeout=10,
            cancel=lambda: time.monotonic() - started > 0.1,
            activity=activity,
        )
    time.sleep(0.5)
    assert not marker.exists()


def test_run_group_with_activity_bytes_mode_and_timeout_and_cancel():
    activity = _Activity()
    p = procs.run_group(["sh", "-c", "printf ok"], timeout=10, text=False, activity=activity)
    assert p.stdout == b"ok" and p.stderr == b""
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        procs.run_group(["sh", "-c", "printf part; sleep 5"], timeout=0.15, activity=_Activity())
    assert exc.value.output == "part"
    from fabrikant.cancellation import RunCanceled

    cancel_activity = _Activity()
    with pytest.raises(RunCanceled) as canceled:
        procs.run_group(
            ["sh", "-c", "printf part; sleep 5"],
            timeout=10,
            cancel=lambda: bool(cancel_activity.outputs),
            activity=cancel_activity,
        )
    assert canceled.value.output == "part"


def test_shell_step_emits_step_progress_events_and_stops_sampling(monkeypatch, tmp_path):
    from fabrikant.steps import shell as shell_step

    monkeypatch.setenv(config.STEP_PROGRESS_INTERVAL_ENV, "60")
    instances = []

    class RecordingSampler(step_progress.StepProgressSampler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            instances.append(self)

    monkeypatch.setattr(shell_step, "StepProgressSampler", RecordingSampler)
    events: list[tuple] = []

    class Emitter:
        def __call__(self, msg, level=None):
            return None

        def event(self, kind, attributes=None, step="", level=Level.INFO):
            events.append((kind, dict(attributes or {}), step))

    def fake_execute(cmd, workdir, env, timeout, sandboxed, helpers, cancel=None, progress=None, output=None):
        assert progress is not None
        progress.record_output("stdout", 5)
        progress.sample()
        return subprocess.CompletedProcess(["sh"], 0, "ok\n", "")

    monkeypatch.setattr(shell_step, "_execute", fake_execute)
    res = shell_step._step_shell(
        {"workdir": str(tmp_path), step_progress.CURRENT_STEP_CTX: "lint"},
        {"type": "shell", "cmd": "true"},
        Emitter(),
    )
    assert res["ok"] is True
    assert events and events[0][0] == step_progress.STEP_PROGRESS_KIND
    assert events[0][1]["output_bytes"] == 5 and events[0][1]["stdout_bytes"] == 5
    assert events[0][2] == "lint"
    assert events[0][1]["cpu_seconds"] is None and events[0][1]["cpu_known"] is False
    assert events[-1][1]["finished"] is True
    assert instances and instances[0]._thread is None


def test_shell_step_progress_disabled_without_emitter_or_interval(monkeypatch, tmp_path):
    from fabrikant.steps import shell as shell_step

    def fake_execute(cmd, workdir, env, timeout, sandboxed, helpers, cancel=None, progress=None, output=None):
        assert progress is None
        return subprocess.CompletedProcess(["sh"], 0, "ok\n", "")

    monkeypatch.setattr(shell_step, "_execute", fake_execute)
    assert shell_step._progress_sampler({}, {"type": "shell"}, lambda m: None) is None
    monkeypatch.setenv(config.STEP_PROGRESS_INTERVAL_ENV, "0")

    class Emitter:
        def __call__(self, msg):
            return None

        def event(self, *args, **kwargs):
            return None

    assert shell_step._progress_sampler({}, {"type": "shell"}, Emitter()) is None
    res = shell_step._step_shell({"workdir": str(tmp_path)}, {"type": "shell", "cmd": "true"}, Emitter())
    assert res["ok"] is True


def test_runner_binds_cpu_source(monkeypatch):
    from fabrikant.execution import runner
    from fabrikant.execution.port import ExecutionRequest

    class Execution:
        argv = ["sh", "-c", "true"]
        env = {}
        cwd = "/tmp"

        def finish(self):
            return True

        def discard(self):
            return None

    class HostRuntime:
        name = "host"
        isolated = False

        def start(self, request):
            return Execution()

    class Progress:
        def __init__(self):
            self.source = None
            self.attrs = None

        def set_cpu_source(self, source):
            self.source = source

        def started(self, pid):
            if callable(getattr(self.source, "set_pid", None)):
                self.source.set_pid(pid)

        def record_output(self, stream, nbytes):
            return None

    seen = {}

    def fake_run_group(argv, **kwargs):
        seen.update(kwargs)
        kwargs["activity"].started(123)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(procs, "run_group", fake_run_group)
    progress = Progress()
    out = runner.run(
        cast(SandboxRuntime, HostRuntime()), ExecutionRequest("s", ("sh", "-c", "true"), "/tmp"), 5, progress=progress
    )
    assert out.returncode == 0
    assert isinstance(progress.source, step_progress.ProcessTreeCpuSource)
    assert progress.source.pid == 123

    class CpuRuntime(HostRuntime):
        isolated = True

        def cpu_source(self, session_id):
            return _Cpu(1.0)

    progress2 = Progress()
    runner.run(
        cast(SandboxRuntime, CpuRuntime()), ExecutionRequest("s", ("sh", "-c", "true"), "/tmp"), 5, progress=progress2
    )
    assert isinstance(progress2.source, _Cpu)


def test_engine_emit_event_carries_step_correlation(monkeypatch):
    from fabrikant import engine, observability_live

    class FakeLog:
        def __init__(self, *args, pipeline=None):
            self.pipeline = pipeline

        def start(self):
            return None

    class Sink:
        def __init__(self):
            self.events = []

        def handle(self, event):
            self.events.append(event)

    sink = Sink()
    monkeypatch.setattr(engine, "SessionLog", FakeLog)
    monkeypatch.setattr(observability_live, "live_sinks", lambda extra=(): [sink])
    _log, emit = engine._run_log("p", "loop", "manual", "r", {})
    emit.event(step_progress.STEP_PROGRESS_KIND, {"output_bytes": 1}, step="lint")
    assert sink.events[0].kind == step_progress.STEP_PROGRESS_KIND
    assert sink.events[0].correlation.project == "p"
    assert sink.events[0].correlation.run_id == "r"
    assert sink.events[0].correlation.step == "lint"
    assert sink.events[0].attributes == {"output_bytes": 1}


def test_runner_cpu_source_failure_is_unknown_and_runtime_sources(monkeypatch):
    from fabrikant.execution import runner
    from fabrikant.execution.docker import DockerRuntime
    from fabrikant.execution.port import ExecutionRequest
    from fabrikant.k8s import runtime as k8s_runtime

    class Execution:
        argv = ["sh", "-c", "true"]
        env = {}
        cwd = "/tmp"

        def finish(self):
            return True

        def discard(self):
            return None

    class FailingRuntime:
        name = "docker"
        isolated = True

        def start(self, request):
            return Execution()

        def cpu_source(self, session_id):
            raise RuntimeError("no exec")

    class Progress:
        def __init__(self):
            self.source = "unset"

        def set_cpu_source(self, source):
            self.source = source

        def started(self, pid):
            return None

        def record_output(self, stream, nbytes):
            return None

    monkeypatch.setattr(procs, "run_group", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    progress = Progress()
    runner.run(cast(SandboxRuntime, FailingRuntime()), ExecutionRequest("s", ("sh",), "/tmp"), 5, progress=progress)
    assert progress.source is None

    docker_source = DockerRuntime().cpu_source("sid")
    assert isinstance(docker_source, step_progress.CommandCgroupCpuSource)

    fake_runtime = cast(Any, object.__new__(k8s_runtime.KubernetesRuntime))
    fake_runtime.settings = object()

    class FakePod:
        def __init__(self, code, text):
            self.code = code
            self.text = text

        def run(self, command, sinks, limit, *, timeout=None):
            sinks[1].write(self.text.encode())
            return self.code

    class FakeKube:
        def __init__(self, pod):
            self._pod = pod

        def pod(self, name, container):
            return self._pod

    monkeypatch.setattr(k8s_runtime, "runtime_api", lambda settings: FakeKube(FakePod(0, "usage_usec 2000000\n")))
    assert fake_runtime.cpu_source("sid").cpu_seconds() == 2.0
    monkeypatch.setattr(k8s_runtime, "runtime_api", lambda settings: FakeKube(FakePod(1, "")))
    assert fake_runtime.cpu_source("sid").cpu_seconds() is None
