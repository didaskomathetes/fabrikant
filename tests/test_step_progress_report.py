"""Tests for structured shell-step progress reports (#674): JSON-lines test_start/test_end."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from typing import Any, cast

import pytest

from fabrikant import config, specs, step_progress
from fabrikant.observability import Level
from fabrikant.specschema import unknown_keys


def _write_lines(path, *entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        for entry in entries:
            f.write((entry if isinstance(entry, str) else json.dumps(entry)) + "\n")


def test_report_log_started_test_is_running_then_ends(tmp_path):
    report = tmp_path / "report.jsonl"
    source = step_progress.ReportLogSource(report)
    # Missing file: no progress yet, not an error.
    assert source.snapshot()["running_tests"] == []
    _write_lines(report, {"event": "test_start", "nodeid": "tests/test_a.py::test_slow"})
    attrs = source.snapshot()
    assert attrs["tests_started"] == 1 and attrs["tests_finished"] == 0
    assert attrs["running_tests"] == ["tests/test_a.py::test_slow"]
    assert attrs["running_nodeids"] == ["tests/test_a.py::test_slow"]
    assert attrs["tests_running"] == 1
    _write_lines(report, {"event": "test_end", "nodeid": "tests/test_a.py::test_slow", "duration": 1.5})
    attrs = source.snapshot()
    assert attrs["tests_started"] == 1 and attrs["tests_finished"] == 1
    assert attrs["running_tests"] == [] and attrs["tests_running"] == 0
    assert attrs["last_test_duration_s"] == 1.5 and attrs["tests_duration_s"] == 1.5


def test_report_log_supports_xdist_several_running_tests(tmp_path):
    report = tmp_path / "report.jsonl"
    source = step_progress.ReportLogSource(report)
    _write_lines(
        report,
        {"type": "test_start", "nodeid": "tests/test_b.py::test_2"},
        {"event": "test_start", "nodeid": "tests/test_a.py::test_1"},
        {"event": "test_start", "nodeid": "tests/test_c.py::test_3"},
        {"event": "test_end", "nodeid": "tests/test_b.py::test_2", "duration": 2},
    )
    attrs = source.snapshot()
    assert attrs["tests_started"] == 3 and attrs["tests_finished"] == 1
    assert attrs["running_tests"] == ["tests/test_a.py::test_1", "tests/test_c.py::test_3"]
    # A second end for the same worker nodeid does not remove another worker's test.
    _write_lines(report, {"event": "test_end", "nodeid": "tests/test_a.py::test_1", "duration": 0.5})
    attrs = source.snapshot()
    assert attrs["running_tests"] == ["tests/test_c.py::test_3"]
    assert attrs["tests_duration_s"] == 2.5


def test_report_log_supports_pytest_reportlog_format(tmp_path):
    report = tmp_path / "report.jsonl"
    source = step_progress.ReportLogSource(report)
    _write_lines(
        report,
        {"$report_type": "TestStart", "nodeid": "tests/test_x.py::test_y"},
        {"$report_type": "TestReport", "nodeid": "tests/test_x.py::test_y", "when": "setup", "outcome": "passed"},
        {
            "$report_type": "TestReport",
            "nodeid": "tests/test_x.py::test_y",
            "when": "call",
            "outcome": "passed",
            "duration": 0.25,
        },
        {"$report_type": "TestReport", "nodeid": "tests/test_x.py::test_y", "when": "teardown", "outcome": "passed"},
        {"$report_type": "Log", "message": "ignored"},
    )
    attrs = source.snapshot()
    assert attrs["tests_started"] == 1 and attrs["tests_finished"] == 1
    assert attrs["last_test_duration_s"] == 0.25


def test_report_log_malformed_lines_are_ignored_with_warning(tmp_path, caplog):
    report = tmp_path / "report.jsonl"
    source = step_progress.ReportLogSource(report)
    _write_lines(
        report,
        "not json",
        "[]",
        "{}",
        {"event": "test_start"},
        {"event": "test_end", "nodeid": "x", "duration": -1},
        {"event": "other", "nodeid": "x"},
        {"event": "test_start", "nodeid": "tests/test_ok.py::test_ok"},
    )
    with caplog.at_level(logging.WARNING):
        attrs = source.snapshot()
    assert attrs["tests_started"] == 1
    assert attrs["running_tests"] == ["tests/test_ok.py::test_ok"]
    assert attrs["tests_finished"] == 0
    assert caplog.text
    assert source._state.malformed == 6


def test_report_log_malformed_warning_is_bounded_and_long_lines_and_utf8(tmp_path, caplog):
    report = tmp_path / "report.jsonl"
    source = step_progress.ReportLogSource(report, max_line_bytes=20)
    with caplog.at_level(logging.WARNING):
        with report.open("wb") as f:
            f.write(b"\xff\xfe\n")
            f.write(b"x" * 30 + b"\n")
            for _ in range(8):
                f.write(b"{bad\n")
        source.snapshot()
    assert source._state.malformed >= 10
    assert "suppressed" in caplog.text.lower() or "ohne Warnung" in caplog.text
    # Exactly one suppression warning was logged at most.
    assert caplog.text.count("suppressed") + caplog.text.count("ohne Warnung") <= 1


def test_report_log_incremental_partial_line_and_truncation(tmp_path):
    report = tmp_path / "report.jsonl"
    source = step_progress.ReportLogSource(report)
    report.write_text('{"event":"test_start","nodeid":"a-very-long-nodeid-name"', encoding="utf-8")
    assert source.snapshot()["tests_started"] == 0
    with report.open("a", encoding="utf-8") as f:
        f.write("}\n")
    assert source.snapshot()["running_tests"] == ["a-very-long-nodeid-name"]
    # Truncated/replaced file: counts restart from the new content.
    report.write_text('{"event":"test_start","nodeid":"b"}\n', encoding="utf-8")
    attrs = source.snapshot()
    assert attrs["tests_started"] == 1 and attrs["running_tests"] == ["b"]


def test_report_log_size_cap_and_discard_until_newline(tmp_path, caplog):
    report = tmp_path / "report.jsonl"
    line = json.dumps({"event": "test_start", "nodeid": "tests/test_a.py::test_a"}) + "\n"
    source = step_progress.ReportLogSource(report, max_bytes=len(line) * 2, max_line_bytes=1000)
    report.write_text(line * 10, encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        first = source.snapshot()
        second = source.snapshot()
    assert first["tests_started"] == 2
    assert second == first
    assert source._cap_warned
    assert caplog.text

    # A long partial line is dropped up to its newline, then parsing resumes.
    report2 = tmp_path / "report2.jsonl"
    s2 = step_progress.ReportLogSource(report2, max_line_bytes=10)
    report2.write_text("x" * 20, encoding="utf-8")
    s2.snapshot()
    with report2.open("a", encoding="utf-8") as f:
        f.write('tail\n{"event":"test_start","nodeid":"ok"}\n')
    assert s2.snapshot()["running_tests"] == ["ok"]


def test_report_log_unknown_nodeid_keys_are_trimmed(tmp_path):
    report = tmp_path / "report.jsonl"
    source = step_progress.ReportLogSource(report)
    long_id = "n" * (step_progress.REPORT_MAX_NODEID_CHARS + 10)
    _write_lines(report, {"event": "test_start", "test_nodeid": long_id}, {"event": "test_start", "test": " t "})
    running = source.snapshot()["running_tests"]
    assert len(running) == 2
    assert all(len(item) <= step_progress.REPORT_MAX_NODEID_CHARS for item in running)
    assert "t" in running


def test_sampler_merges_report_attributes_and_finish(tmp_path):
    report = tmp_path / "report.jsonl"
    _write_lines(report, {"event": "test_start", "nodeid": "tests/test_a.py::test_slow"})
    events = []
    source = step_progress.ReportLogSource(report)
    sampler = step_progress.StepProgressSampler(events.append, interval=1.0, report_source=source)
    attrs = sampler.sample()
    assert attrs["running_tests"] == ["tests/test_a.py::test_slow"]
    assert events[0]["running_tests"] == ["tests/test_a.py::test_slow"]
    _write_lines(report, {"event": "test_end", "nodeid": "tests/test_a.py::test_slow", "duration": 0.1})
    sampler.finish()
    assert events[-1]["finished"] is True and events[-1]["tests_finished"] == 1
    assert events[-1]["running_tests"] == []


def test_sampler_report_source_error_is_swallowed_and_alias_param(tmp_path, caplog):
    class Broken:
        def snapshot(self):
            raise RuntimeError("report gone")

    events = []
    sampler = step_progress.StepProgressSampler(
        events.append, interval=1.0, report_log=cast(step_progress.ReportLogSource, cast(Any, Broken()))
    )
    with caplog.at_level(logging.WARNING):
        attrs = sampler.sample()
    assert attrs["output_bytes"] == 0
    assert "report read failed" in caplog.text
    assert events


def test_shell_report_log_source_paths_and_warnings(tmp_path, tmp_path_factory, monkeypatch, caplog):
    from fabrikant.steps import shell as shell_step

    outside = tmp_path_factory.mktemp("outside")
    os.symlink(outside, tmp_path / "link-out")
    # No key / disabled.
    assert shell_step._report_log_source({"type": "shell"}, str(tmp_path)) is None
    assert shell_step._report_log_source({"type": "shell", "report_log": False}, str(tmp_path)) is None
    # true selects the default in .fabrikant-session; aliases and absolute paths inside the workdir work.
    default_src = shell_step._report_log_source({"type": "shell", "report_log": True}, str(tmp_path))
    assert default_src is not None and default_src.path == tmp_path / step_progress.DEFAULT_REPORT_LOG_PATH
    rel_src = shell_step._report_log_source(
        {"type": "shell", "progress_report": ".fabrikant-session/r.jsonl"}, str(tmp_path)
    )
    assert rel_src is not None and rel_src.path == tmp_path / ".fabrikant-session/r.jsonl"
    bare_src = shell_step._report_log_source({"type": "shell", "report_log": "r.jsonl"}, str(tmp_path))
    assert bare_src is not None and bare_src.path == tmp_path / config.HARNESS_DIR / "r.jsonl"
    abs_src = shell_step._report_log_source({"type": "shell", "report_log": str(tmp_path / "r.jsonl")}, str(tmp_path))
    assert abs_src is not None and abs_src.path == tmp_path / "r.jsonl"
    # Invalid values and escapes are refused with a warning, never a crash.
    with caplog.at_level(logging.WARNING):
        for step in (
            {"type": "shell", "report_log": ""},
            {"type": "shell", "report_log": 3},
            {"type": "shell", "report_log": "../outside.jsonl"},
            {"type": "shell", "report_log": "sub\\file"},
            {"type": "shell", "report_log": ".fabrikant-session/bad\x00"},
            {"type": "shell", "report_log": "link-out/report.jsonl"},
            {"type": "shell", "report_log": str(outside / "outside.jsonl")},
        ):
            assert shell_step._report_log_source(step, str(tmp_path)) is None
    assert caplog.text


def test_shell_step_emits_structured_report_progress(monkeypatch, tmp_path):
    from fabrikant.steps import shell as shell_step

    monkeypatch.setenv(config.STEP_PROGRESS_INTERVAL_ENV, "60")
    events: list[tuple] = []

    class Emitter:
        def __call__(self, msg, level=None):
            return None

        def event(self, kind, attributes=None, step="", level=Level.INFO):
            events.append((kind, dict(attributes or {}), step))

    report = tmp_path / ".fabrikant-session" / "report.jsonl"
    report.parent.mkdir()

    def fake_execute(cmd, workdir, env, timeout, sandboxed, helpers, cancel=None, progress=None):
        assert progress is not None
        _write_lines(report, {"event": "test_start", "nodeid": "tests/test_a.py::test_x"})
        progress.sample()
        _write_lines(report, {"event": "test_end", "nodeid": "tests/test_a.py::test_x", "duration": 0.2})
        return subprocess.CompletedProcess(["sh"], 0, "ok\n", "")

    monkeypatch.setattr(shell_step, "_execute", fake_execute)
    res = shell_step._step_shell(
        {"workdir": str(tmp_path), step_progress.CURRENT_STEP_CTX: "tests"},
        {"type": "shell", "cmd": "pytest", "report_log": ".fabrikant-session/report.jsonl"},
        Emitter(),
    )
    assert res["ok"] is True
    assert events[0][0] == step_progress.STEP_PROGRESS_KIND
    assert events[0][1]["running_tests"] == ["tests/test_a.py::test_x"]
    assert events[0][1]["tests_started"] == 1
    assert events[-1][1]["finished"] is True and events[-1][1]["tests_finished"] == 1


def test_validation_and_schema_know_report_log_keys(tmp_path):
    step = {"type": "shell", "cmd": "x", "report_log": ".fabrikant-session/r.jsonl"}
    spec = {
        "name": "p",
        "root": str(tmp_path),
        "loops": {"l": {"steps": [step]}},
    }
    assert unknown_keys(spec) == []
    specs._validate_spec(spec)
    specs._validate_spec(
        {
            "name": "p",
            "root": str(tmp_path),
            "loops": {"l": {"steps": [{"type": "shell", "cmd": "x", "report_log": True}]}},
        }
    )
    with pytest.raises(ValueError):
        specs._validate_spec(
            {
                "name": "p",
                "root": str(tmp_path),
                "loops": {"l": {"steps": [{"type": "shell", "cmd": "x", "report_log": 3}]}},
            }
        )
    with pytest.raises(ValueError):
        specs._validate_spec(
            {
                "name": "p",
                "root": str(tmp_path),
                "loops": {"l": {"steps": [{"type": "http", "url": "http://x", "report_log": "r"}]}},
            }
        )
