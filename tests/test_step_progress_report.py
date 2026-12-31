"""Tests for structured shell-step progress reports (#674): JSON-lines test_start/test_end."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

import pytest

from fabrikant import config, specs, step_progress
from fabrikant.observability import Level
from fabrikant.specschema import unknown_keys


@pytest.fixture(autouse=True)
def _egress_proxy_running(monkeypatch):
    """Step tests mock the sandbox runtime; the egress preflight is covered in test_egress_ensure.py."""
    monkeypatch.setattr("fabrikant.egress.ensure_running", lambda *a, **k: "running")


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


def test_report_log_supports_real_pytest_reportlog_format(tmp_path):
    """Real pytest --report-log records: setup passed starts the test, call ends it."""
    report = tmp_path / "report.jsonl"
    source = step_progress.ReportLogSource(report)
    _write_lines(
        report,
        {
            "$report_type": "TestReport",
            "nodeid": "tests/test_x.py::test_y",
            "when": "setup",
            "outcome": "passed",
            "duration": 0.01,
        },
    )
    attrs = source.snapshot()
    assert attrs["tests_started"] == 1 and attrs["tests_finished"] == 0
    assert attrs["running_tests"] == ["tests/test_x.py::test_y"]
    _write_lines(
        report,
        {
            "$report_type": "TestReport",
            "nodeid": "tests/test_x.py::test_y",
            "when": "call",
            "outcome": "passed",
            "duration": 0.25,
        },
        {
            "$report_type": "TestReport",
            "nodeid": "tests/test_x.py::test_y",
            "when": "teardown",
            "outcome": "passed",
            "duration": 0.02,
        },
        {"$report_type": "Log", "message": "ignored"},
    )
    attrs = source.snapshot()
    assert attrs["tests_started"] == 1 and attrs["tests_finished"] == 1
    assert attrs["running_tests"] == []
    assert attrs["last_test_duration_s"] == 0.25


def test_report_log_pytest_reportlog_setup_failures_are_finished_immediately(tmp_path):
    report = tmp_path / "report.jsonl"
    source = step_progress.ReportLogSource(report)
    _write_lines(
        report,
        {
            "$report_type": "TestReport",
            "nodeid": "tests/test_x.py::test_failed_setup",
            "when": "setup",
            "outcome": "failed",
            "duration": 0.1,
        },
        {
            "$report_type": "TestReport",
            "nodeid": "tests/test_x.py::test_skipped",
            "when": "setup",
            "outcome": "skipped",
            "duration": 0.2,
        },
        {"$report_type": "TestStart", "nodeid": "tests/test_x.py::test_old_invented"},
    )
    attrs = source.snapshot()
    assert attrs["tests_started"] == 2 and attrs["tests_finished"] == 2
    assert attrs["running_tests"] == []
    assert attrs["tests_duration_s"] == pytest.approx(0.3)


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


def test_report_log_ignores_stale_file_and_reads_only_new_append(tmp_path):
    report = tmp_path / "report.jsonl"
    _write_lines(report, {"event": "test_start", "nodeid": "tests/test_old.py::test_old"})
    source = step_progress.ReportLogSource(report)
    assert source.snapshot()["tests_started"] == 0
    assert source.snapshot()["running_tests"] == []
    _write_lines(report, {"event": "test_start", "nodeid": "tests/test_new.py::test_new"})
    attrs = source.snapshot()
    assert attrs["tests_started"] == 1 and attrs["running_tests"] == ["tests/test_new.py::test_new"]

    # A stale partial line without newline is discarded before new lines are parsed.
    report2 = tmp_path / "report2.jsonl"
    report2.write_bytes(b'{"event":"test_start","nodeid":"old-partial"')
    source2 = step_progress.ReportLogSource(report2)
    assert source2.snapshot()["tests_started"] == 0
    with report2.open("ab") as f:
        f.write(b'\n{"event":"test_start","nodeid":"new"}\n')
    attrs2 = source2.snapshot()
    assert attrs2["tests_started"] == 1 and attrs2["running_tests"] == ["new"]


def test_report_log_identical_same_size_rewrite_after_baseline_is_not_an_append(tmp_path):
    """A retried hang rewrites the same test_start line (same inode/size/prefix, new mtime)."""
    report = tmp_path / "report.jsonl"
    line = '{"event":"test_start","nodeid":"A"}\n'
    report.write_text(line, encoding="utf-8")
    source = step_progress.ReportLogSource(report)
    assert source.snapshot()["tests_started"] == 0
    old_ns = report.stat().st_mtime_ns
    report.write_text(line, encoding="utf-8")
    os.utime(report, ns=(old_ns + 1_000_000_000, old_ns + 1_000_000_000))
    attrs = source.snapshot()
    assert attrs["tests_started"] == 1
    assert attrs["running_tests"] == ["A"]


def test_report_log_rewritten_file_grown_past_old_offset_is_not_merged(tmp_path):
    report = tmp_path / "report.jsonl"
    source = step_progress.ReportLogSource(report)
    _write_lines(report, {"event": "test_start", "nodeid": "old"})
    assert source.snapshot()["running_tests"] == ["old"]
    # Same inode, rewritten in place with more bytes than the old read offset: must restart, not merge.
    new_content = (
        json.dumps({"event": "test_start", "nodeid": "new-one"})
        + "\n"
        + json.dumps({"event": "test_start", "nodeid": "new-two"})
        + "\n"
    )
    assert len(new_content.encode()) > len(report.read_bytes())
    report.write_text(new_content, encoding="utf-8")
    attrs = source.snapshot()
    assert attrs["tests_started"] == 2
    assert attrs["running_tests"] == ["new-one", "new-two"]


def test_report_log_replaced_inode_resets_even_when_new_file_is_larger(tmp_path):
    report = tmp_path / "report.jsonl"
    _write_lines(report, {"event": "test_start", "nodeid": "old"})
    source = step_progress.ReportLogSource(report)
    replacement = tmp_path / "replacement.jsonl"
    _write_lines(
        replacement,
        {"event": "test_start", "nodeid": "new-one"},
        {"event": "test_start", "nodeid": "new-two"},
    )
    os.replace(replacement, report)
    attrs = source.snapshot()
    assert attrs["tests_started"] == 2
    assert attrs["running_tests"] == ["new-one", "new-two"]


def test_report_log_size_cap_marks_running_unknown_and_discard_until_newline(tmp_path, caplog):
    report = tmp_path / "report.jsonl"
    line = json.dumps({"event": "test_start", "nodeid": "tests/test_a.py::test_a"}) + "\n"
    source = step_progress.ReportLogSource(report, max_bytes=len(line) * 2, max_line_bytes=1000)
    report.write_text(line * 10, encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        first = source.snapshot()
        second = source.snapshot()
    assert first["tests_started"] == 2
    assert first["tests_running"] == 0 and first["running_tests"] == []
    assert first["report_truncated"] is True
    assert second == first
    assert source._cap_warned
    assert caplog.text

    # Further appends keep the truncated/unknown state.
    _write_lines(report, {"event": "test_start", "nodeid": "later"})
    assert source.snapshot() == first
    # A rewritten report resets the cap and parses fresh.
    report.write_text(json.dumps({"event": "test_start", "nodeid": "fresh"}) + "\n", encoding="utf-8")
    fresh = source.snapshot()
    assert fresh["tests_started"] == 1 and fresh["running_tests"] == ["fresh"]
    assert "report_truncated" not in fresh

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
    events = []
    source = step_progress.ReportLogSource(report)
    _write_lines(report, {"event": "test_start", "nodeid": "tests/test_a.py::test_slow"})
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
    # true selects the default in .fabrikant-session; relative and absolute paths inside the workdir work.
    default_src = shell_step._report_log_source({"type": "shell", "report_log": True}, str(tmp_path))
    assert default_src is not None and default_src.path == tmp_path / step_progress.DEFAULT_REPORT_LOG_PATH
    rel_src = shell_step._report_log_source(
        {"type": "shell", "report_log": ".fabrikant-session/r.jsonl"}, str(tmp_path)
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

    def fake_execute(cmd, workdir, env, timeout, sandboxed, helpers, cancel=None, progress=None, output=None):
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


def test_shell_step_sandboxed_ignores_report_log_and_warns(monkeypatch, tmp_path):
    from fabrikant.i18n import t
    from fabrikant.steps import shell as shell_step

    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv(config.STEP_PROGRESS_INTERVAL_ENV, "60")
    messages: list[str] = []
    events: list[tuple] = []

    class Emitter:
        def __call__(self, msg, level=None):
            messages.append(msg)

        def event(self, kind, attributes=None, step="", level=Level.INFO):
            events.append((kind, dict(attributes or {}), step))

    report = tmp_path / ".fabrikant-session" / "report.jsonl"
    report.parent.mkdir()
    _write_lines(report, {"event": "test_start", "nodeid": "stale-host"})

    def fake_execute(cmd, workdir, env, timeout, sandboxed, helpers, cancel=None, progress=None, output=None):
        assert sandboxed is True and progress is not None
        _write_lines(report, {"event": "test_start", "nodeid": "tests/test_a.py::test_x"})
        progress.sample()
        return subprocess.CompletedProcess(["sh"], 0, "ok\n", "")

    monkeypatch.setattr(shell_step, "_execute", fake_execute)
    res = shell_step._step_shell(
        {"workdir": str(tmp_path), step_progress.CURRENT_STEP_CTX: "tests"},
        {
            "type": "shell",
            "cmd": "pytest",
            "sandboxed": True,
            "report_log": ".fabrikant-session/report.jsonl",
        },
        Emitter(),
    )
    assert res["ok"] is True
    assert any(t("steps.shell.report_log_sandbox_unsupported", key="report_log") in message for message in messages)
    assert events
    for _kind, attributes, _step in events:
        assert "tests_started" not in attributes
        assert "running_tests" not in attributes
        assert "report_truncated" not in attributes


def test_pytest_plugin_report_writer_truncates_and_handles_errors(tmp_path):
    from fabrikant import pytest_plugin

    report = tmp_path / "report.jsonl"
    report.write_text("stale\n", encoding="utf-8")
    now = [10.0]
    writer = pytest_plugin.ReportLogWriter(report, clock=lambda: now[0])
    writer.start()
    assert report.read_text(encoding="utf-8") == ""
    writer.test_started("a")
    now[0] = 12.5
    writer.test_finished("a")
    writer.test_finished("unknown")
    writer.close()
    entries = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
    assert entries[0] == {"event": "test_start", "nodeid": "a"}
    assert entries[1] == {"event": "test_end", "nodeid": "a", "duration": 2.5}
    assert entries[2] == {"event": "test_end", "nodeid": "unknown"}

    # Unwritable path (a directory) warns once and never raises.
    with pytest.warns(RuntimeWarning):
        bad = pytest_plugin.ReportLogWriter(tmp_path)
        bad.start()
        bad.test_started("x")
        bad.test_finished("x")
        bad.close()

    class BrokenStream:
        def write(self, _text: str) -> int:
            raise OSError("disk full")

        def flush(self) -> None:
            return None

        def close(self) -> None:
            return None

    with pytest.warns(RuntimeWarning):
        broken = pytest_plugin.ReportLogWriter(report)
        broken._stream = BrokenStream()
        broken.test_started("x")
    assert broken._stream is None


def test_pytest_plugin_xdist_reports_several_running_nodeids(tmp_path):
    """A real pytest -n 2 run with the plugin exposes two running tests at once (acceptance #674)."""
    report = tmp_path / "progress.jsonl"
    _write_lines(report, {"event": "test_start", "nodeid": "stale"})
    source = step_progress.ReportLogSource(report)
    test_file = tmp_path / "test_progress.py"
    test_file.write_text(
        "import time\n"
        "from pathlib import Path\n"
        "\n"
        "def _wait(name):\n"
        "    Path(f'{name}.started').write_text('1')\n"
        "    deadline = time.monotonic() + 20\n"
        "    while not Path('release').exists():\n"
        "        if time.monotonic() > deadline:\n"
        "            raise AssertionError('release file never appeared')\n"
        "        time.sleep(0.02)\n"
        "\n"
        "def test_one():\n"
        "    _wait('one')\n"
        "\n"
        "def test_two():\n"
        "    _wait('two')\n",
        encoding="utf-8",
    )
    env = {**os.environ, "PYTHONPATH": str(Path(step_progress.__file__).resolve().parents[1])}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-n",
            "2",
            "-p",
            "fabrikant.pytest_plugin",
            f"--fabrikant-report-log={report}",
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    release = tmp_path / "release"
    try:
        deadline = time.monotonic() + 30
        seen: dict[str, Any] | None = None
        while time.monotonic() < deadline and proc.poll() is None:
            attrs = source.snapshot()
            if set(attrs["running_tests"]) == {"test_progress.py::test_one", "test_progress.py::test_two"}:
                seen = attrs
                break
            time.sleep(0.02)
        assert seen is not None, f"never saw two running tests; proc={proc.poll()}"
        assert seen["tests_started"] == 2 and seen["tests_running"] == 2
        assert "stale" not in seen["running_tests"]
        release.write_text("go", encoding="utf-8")
        try:
            out, err = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            raise AssertionError(f"pytest process did not finish:\n{out}\n{err}") from None
    finally:
        if proc.poll() is None:
            release.write_text("go", encoding="utf-8")
            proc.kill()
            proc.wait()
    assert proc.returncode == 0, f"{out}\n{err}"
    final = source.snapshot()
    assert final["tests_started"] == 2 and final["tests_finished"] == 2
    assert final["running_tests"] == []
    assert "report_truncated" not in final
    entries = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
    assert sum(entry["event"] == "test_start" for entry in entries) == 2
    assert sum(entry["event"] == "test_end" and "duration" in entry for entry in entries) == 2


@pytest.mark.parametrize("name", ["progress_report", "progress_log", "test_progress"])
def test_report_log_has_no_other_name(tmp_path, name):
    step = {"type": "shell", "cmd": "x", name: ".fabrikant-session/r.jsonl"}
    found = unknown_keys({"name": "p", "root": str(tmp_path), "loops": {"l": {"steps": [step]}}})
    assert len(found) == 1 and name in found[0]


def test_validation_and_schema_know_report_log_key(tmp_path):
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
