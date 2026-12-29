"""Shell-step idle rule (issue #675): stale_after, timeout_reason, progress and metric."""

from __future__ import annotations

import subprocess

import pytest
from helpers import stored_run

import fabrikant
from fabrikant import config, kpis, step_progress
from fabrikant.procs import IdleTimeoutExpired, run_group
from fabrikant.runstore import parse_run
from fabrikant.specs.validation import _validate_stale_after


class _Clock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Cpu:
    def __init__(self, value: float | None) -> None:
        self.value = value

    def cpu_seconds(self) -> float | None:
        return self.value


def test_sampler_stale_rule_requires_silence_and_idle_cpu():
    clock, cpu = _Clock(), _Cpu(10.0)
    unknown = []
    sampler = step_progress.StepProgressSampler(
        [].append,
        interval=0.1,
        clock=clock,
        cpu_source=cpu,
        stale_after=1.0,
        idle_cpu_threshold=0.05,
        on_cpu_unknown=lambda: unknown.append(1),
    )
    sampler.sample()  # first CPU sample has no rate yet
    clock.now = 0.5
    sampler.sample()  # rate 0: idle, but the window is not over yet
    assert not sampler.stale_due()
    clock.now = 1.0
    cpu.value = 10.0
    sampler.sample()
    assert sampler.stale_due()
    # Output resumes: the window starts again.
    clock.now = 1.1
    sampler.record_output("stdout", 3)
    clock.now = 1.2
    cpu.value = 10.0
    sampler.sample()
    assert not sampler.stale_due()
    # A busy CPU sample resets the idle window too (silent but busy).
    clock.now = 2.0
    cpu.value = 12.0
    sampler.sample()
    clock.now = 2.5
    cpu.value = 12.2
    sampler.sample()
    clock.now = 3.0
    assert not sampler.stale_due()
    assert unknown == []
    assert sampler.last_sample() is not None and sampler.last_sample()["cpu_known"] is True


def test_sampler_unknown_cpu_reports_once_and_never_fires():
    clock, calls = _Clock(), []
    sampler = step_progress.StepProgressSampler(
        [].append,
        interval=0.1,
        clock=clock,
        cpu_source=_Cpu(None),
        stale_after=0.5,
        idle_cpu_threshold=0.05,
        on_cpu_unknown=lambda: calls.append(1),
    )
    sampler.sample()
    clock.now = 10.0
    sampler.sample()
    assert calls == [1]
    assert sampler.stale_due() is False


def test_sampler_unknown_then_known_cpu_only_counts_measured_idle_time():
    clock, cpu, calls = _Clock(), _Cpu(None), []
    sampler = step_progress.StepProgressSampler(
        [].append,
        interval=0.1,
        clock=clock,
        cpu_source=cpu,
        stale_after=1.0,
        idle_cpu_threshold=0.05,
        on_cpu_unknown=lambda: calls.append(1),
    )
    sampler.sample()  # CPU unknown: the unmeasured window does not run
    clock.now = 5.0
    cpu.value = 10.0
    sampler.sample()  # first known reading has no rate yet: the idle window starts here
    assert sampler.stale_due() is False
    assert calls == [1]
    clock.now = 5.5
    sampler.sample()  # measured idle for 0.5 s
    assert sampler.stale_due() is False
    clock.now = 6.0
    sampler.sample()  # measured idle for 1.0 s
    assert sampler.stale_due() is True


def test_run_group_idle_timeout_terminates_group_and_carries_sample(tmp_path):
    sampler = step_progress.StepProgressSampler(
        [].append,
        interval=0.05,
        cpu_source=step_progress.ProcessTreeCpuSource(),
        stale_after=0.2,
        idle_cpu_threshold=0.05,
    )
    sampler.start()
    try:
        with pytest.raises(IdleTimeoutExpired) as exc:
            run_group(["sh", "-c", "sleep 30"], timeout=10, activity=sampler, stale_grace=0.1)
    finally:
        sampler.stop()
    assert exc.value.timeout_reason == "idle"
    assert exc.value.progress_sample is not None


def test_run_group_normal_deadline_has_deadline_reason():
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        run_group(["sh", "-c", "sleep 30"], timeout=0.1)
    assert exc.value.timeout_reason == "deadline"  # type: ignore[attr-defined]


def test_config_idle_threshold_and_grace(monkeypatch, caplog):
    monkeypatch.delenv(config.STEP_IDLE_CPU_THRESHOLD_ENV, raising=False)
    monkeypatch.delenv(config.STEP_IDLE_GRACE_ENV, raising=False)
    assert config.configured_step_idle_cpu_threshold() == pytest.approx(0.05)
    assert config.configured_step_idle_grace() == pytest.approx(5.0)
    monkeypatch.setenv(config.STEP_IDLE_CPU_THRESHOLD_ENV, "0.2")
    monkeypatch.setenv(config.STEP_IDLE_GRACE_ENV, "1.5")
    assert config.configured_step_idle_cpu_threshold() == pytest.approx(0.2)
    assert config.configured_step_idle_grace() == pytest.approx(1.5)
    monkeypatch.setenv(config.STEP_IDLE_CPU_THRESHOLD_ENV, "-1")
    assert config.configured_step_idle_cpu_threshold() == pytest.approx(0.05)
    assert config.STEP_IDLE_CPU_THRESHOLD_ENV in caplog.text


def test_validate_stale_after():
    assert _validate_stale_after({"type": "shell", "stale_after": 5}, "w") == []
    assert _validate_stale_after({"type": "shell", "stale_after": 0.5}, "w") == []
    assert _validate_stale_after({"type": "shell"}, "w") == []
    for step_type in ("agent", "review", "pr_review"):
        assert _validate_stale_after({"type": step_type, "stale_after": 5}, "w") == []
        assert _validate_stale_after({"type": step_type, "stale_after": 0}, "w") == []
    for bad in (0, -1, True, "4", float("inf")):
        assert _validate_stale_after({"type": "shell", "stale_after": bad}, "w")


def _spec(projects_dir, name: str, step: str) -> str:
    (projects_dir / f"{name}.fabrikant.yaml").write_text(f"name: {name}\nroot: /tmp\nloops:\n  t:\n    steps:\n{step}")
    return name


def test_idle_timeout_run_record_with_hanging_test_and_metric(runs_dir, projects_dir):
    cmd = (
        "mkdir -p .fabrikant-session && "
        'printf \'%s\\n\' \'{"type":"test_start","nodeid":"tests/test_hang.py::test_slow"}\' '
        "> .fabrikant-session/progress.jsonl && sleep 30"
    )
    step = (
        "      - type: shell\n        name: tests\n        cmd: |\n"
        f"          {cmd}\n"
        "        failure_kind: outcome\n"
        "        timeout: 20\n"
        "        stale_after: 0.4\n"
        "        report_log: .fabrikant-session/progress.jsonl\n"
    )
    rec = fabrikant.run_loop(_spec(projects_dir, "stale_idle", step), "t")
    s = rec["steps"][0]
    assert s["status"] == "timeout"
    assert s["timeout_reason"] == "idle"
    assert s["failure_kind"] == "outcome"
    assert s["progress"]["running_nodeids"] == ["tests/test_hang.py::test_slow"]
    stored = stored_run(rec["id"], "stale_idle")
    assert stored["steps"][0]["timeout_reason"] == "idle"
    assert stored["steps"][0]["progress"]["running_nodeids"] == ["tests/test_hang.py::test_slow"]
    typed = parse_run(stored)
    assert typed.steps[0].timeout_reason is not None
    assert typed.steps[0].progress["running_nodeids"] == ["tests/test_hang.py::test_slow"]
    text = kpis.render_prometheus([parse_run(stored)])
    assert "fabrikant_shell_step_timeouts_total" in text
    assert 'reason="idle"' in text and 'step="tests"' in text


def test_deadline_timeout_records_deadline_and_metric(runs_dir, projects_dir):
    step = (
        "      - type: shell\n        name: s\n        cmd: sleep 10\n"
        "        timeout: 1\n"
        "        failure_kind: outcome\n"
    )
    rec = fabrikant.run_loop(_spec(projects_dir, "stale_deadline", step), "t")
    s = rec["steps"][0]
    assert s["status"] == "timeout" and s["failure_kind"] == "outcome"
    assert s["timeout_reason"] == "deadline"
    text = kpis.render_prometheus([parse_run(stored_run(rec["id"], "stale_deadline"))])
    assert 'reason="deadline"' in text


def test_idle_timeout_without_progress_names_no_tests(runs_dir, projects_dir):
    step = (
        "      - type: shell\n        name: quiet\n        cmd: sleep 10\n"
        "        timeout: 10\n        stale_after: 0.3\n"
    )
    rec = fabrikant.run_loop(_spec(projects_dir, "stale_quiet", step), "t")
    s = rec["steps"][0]
    assert s["status"] == "timeout" and s["timeout_reason"] == "idle"
    assert "hanging tests" not in s["summary"] and "progress" in s


def test_idle_timeout_note_invalid_reason_and_progress_fallbacks():
    from fabrikant.engine_step import timeout_reason_of
    from fabrikant.runs.model import TimeoutReason
    from fabrikant.runs.store import _timeout_reason

    exc = subprocess.TimeoutExpired("sh", 1)
    exc.timeout_reason = "weird"  # type: ignore[attr-defined]
    assert timeout_reason_of(exc) == "deadline"
    assert _timeout_reason({"timeout_reason": "idle"}) is TimeoutReason.IDLE
    assert _timeout_reason({"timeout_reason": "bogus"}) is None
    assert _timeout_reason({}) is None


def test_silent_but_busy_step_is_not_ended_by_idle_rule(runs_dir, projects_dir):
    step = (
        "      - type: shell\n        name: busy\n        cmd: 'while :; do :; done'\n"
        "        timeout: 2\n"
        "        stale_after: 0.4\n"
    )
    rec = fabrikant.run_loop(_spec(projects_dir, "stale_busy", step), "t")
    s = rec["steps"][0]
    assert s["status"] == "timeout" and s["timeout_reason"] == "deadline"
    assert s["duration_s"] > 1.0 > 0.4


def test_resumed_output_restarts_the_idle_window(runs_dir, projects_dir):
    step = (
        "      - type: shell\n        name: chatty\n"
        "        cmd: 'i=0; while [ $i -lt 15 ]; do sleep 0.05; echo tick; i=$((i+1)); done'\n"
        "        timeout: 5\n"
        "        stale_after: 0.6\n"
    )
    rec = fabrikant.run_loop(_spec(projects_dir, "stale_chatty", step), "t")
    s = rec["steps"][0]
    assert s["status"] == "pass"
    assert s["duration_s"] > 0.6
