"""procs: process groups — timeout/shutdown terminate the whole tree (no orphans)."""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import subprocess
import sys
import time

import pytest
from helpers import ProcessTreeProbe

from fabrikant import procs

DEATH_WAIT_S = 3.0


def test_run_group_returns_output_and_code():
    p = procs.run_group(["sh", "-c", "echo out; echo err >&2; exit 3"], timeout=10)
    assert (p.returncode, p.stdout, p.stderr) == (3, "out\n", "err\n")
    assert not procs._live  # no longer registered after exit


def test_run_group_bytes_mode():
    p = procs.run_group(["sh", "-c", "printf out; printf err >&2; exit 3"], timeout=10, text=False)
    assert (p.returncode, p.stdout, p.stderr) == (3, b"out", b"err")
    assert not procs._live


def test_run_group_bytes_mode_cancel_decodes_partial_output():
    from fabrikant.cancellation import RunCanceled

    with pytest.raises(RunCanceled) as ei:
        procs.run_group(["sh", "-c", "printf out; sleep 30"], timeout=10, text=False, cancel=lambda: True)
    assert ei.value.output == "out" and ei.value.stderr == ""
    assert not procs._live


def test_run_group_timeout_kills_grandchildren(tmp_path):
    """Regression: subprocess.run killed only `sh`; the actual command kept running."""
    with ProcessTreeProbe(tmp_path) as probe:
        with pytest.raises(subprocess.TimeoutExpired):
            procs.run_group(probe.command, timeout=3)
        probe.assert_killed("the timeout")
    assert not procs._live


def test_process_tree_probe_reports_surviving_background_child(tmp_path):
    """Only the direct child dies: the background child keeps the FIFO open, so the probe fails."""
    with ProcessTreeProbe(tmp_path) as probe:
        proc = subprocess.Popen(
            probe.command,
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5
            while not probe.started:
                assert time.monotonic() < deadline, "background child did not start"
                time.sleep(0.02)
            proc.kill()
            proc.communicate(timeout=5)
            with pytest.raises(AssertionError, match="background child survived the timeout"):
                probe.assert_killed("the timeout", timeout=0.5)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def test_process_tree_probe_reports_child_not_running(tmp_path):
    with ProcessTreeProbe(tmp_path) as probe, pytest.raises(AssertionError, match="not running before the timeout"):
        probe.assert_killed("the timeout")


def test_kill_all_kills_tracked_groups():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    procs.track(proc)
    try:
        assert procs.kill_all() == 1
        assert proc.wait(timeout=DEATH_WAIT_S) != 0
        assert procs.kill_all() == 0  # registry is empty afterwards
    finally:
        procs.untrack(proc)
        if proc.poll() is None:
            proc.kill()


def test_kill_all_skips_finished():
    proc = subprocess.Popen(["true"], start_new_session=True)
    proc.wait()
    procs.track(proc)
    assert procs.kill_all() == 0


def test_kill_group_tolerates_gone_process():
    proc = subprocess.Popen(["true"], start_new_session=True)
    proc.wait()
    procs.kill_group(proc)  # no error, although the group is gone


def test_terminate_group_kills_sigterm_ignoring_child_after_leader_exits(tmp_path):
    """The group leader exits on SIGTERM while its child ignores it: wait the grace period, then SIGKILL."""
    beat = tmp_path / "beat"
    child = f"trap '' TERM; while :; do echo x >> {shlex.quote(str(beat))}; sleep 0.05; done"
    proc = subprocess.Popen(
        ["sh", "-c", f"sh -c {shlex.quote(child)} & wait"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5
        while not beat.exists():
            assert time.monotonic() < deadline, "child did not start"
            time.sleep(0.01)
        started = time.monotonic()
        procs.terminate_group(proc, grace=0.3)
        elapsed = time.monotonic() - started
        assert elapsed >= 0.2  # the grace period was not cut short when the leader exited
        size = beat.stat().st_size
        time.sleep(0.2)
        assert beat.stat().st_size == size  # the SIGTERM-ignoring child did not survive
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2)
