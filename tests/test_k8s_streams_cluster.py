"""Output, environment and leftovers of a Kubernetes execution, against a real cluster (marker ``k8s``).

The client process is started as the callers start it (argv and environment of the execution), and its
stdout is read as raw bytes: large and fast output is forwarded whole and in time, output beyond the
bound ends the execution early, binary output arrives unchanged, environment values keep quotes,
newlines and non-ASCII characters, and a background process the command leaves does not hold the
execution open.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import time
from pathlib import Path

import pytest
from conftest import use_kubernetes_runtime

from fabrikant import procs
from fabrikant.execution import ExecutionRequest, runtime_for

pytestmark = pytest.mark.k8s

STARTUP_S = 120
MIB = 1024 * 1024


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"],
        cwd=tmp_path,
        check=True,
    )
    return tmp_path


def _execute(monkeypatch, repo: Path, session_id: str, cmd: str, timeout: float, env=None):
    """Run ``cmd`` through the Kubernetes runtime; returns (exit code, stdout bytes, stderr text, seconds)."""
    use_kubernetes_runtime(monkeypatch)
    request = ExecutionRequest(
        session_id=session_id,
        cmd=("sh", "-c", cmd),
        workdir=str(repo),
        env={"PATH": os.environ["PATH"], **(env or {})},
        shell_step=True,
    )
    execution = runtime_for(True).start(request)
    started = time.monotonic()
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
        out, err = proc.communicate(timeout=STARTUP_S + timeout)
    except subprocess.TimeoutExpired:
        procs.kill_group(proc)
        proc.communicate()
        execution.discard()
        pytest.fail(f"the execution did not end within {STARTUP_S + timeout}s")
    elapsed = time.monotonic() - started
    execution.finish()
    return proc.returncode, out, err.decode(errors="replace"), elapsed


def test_large_fast_output_is_forwarded_whole(monkeypatch, repo):
    """48 MiB at full speed (below the 64 MiB bound) arrive complete, without stalling."""
    size = 48 * MIB
    code, out, err, _ = _execute(monkeypatch, repo, "k8s-large-output", f"head -c {size} /dev/zero", 120)
    assert code == 0, err
    assert len(out) == size and out.count(b"\0") == size


def test_output_beyond_the_bound_ends_the_execution_early(monkeypatch, repo):
    from fabrikant.k8s.client import EX_RUNTIME, MAX_OUTPUT_BYTES

    code, out, err, _ = _execute(
        monkeypatch, repo, "k8s-too-much-output", "head -c 314572800 /dev/zero; sleep 600", 120
    )
    assert code == EX_RUNTIME and str(MAX_OUTPUT_BYTES) in err
    assert len(out) <= MAX_OUTPUT_BYTES


def test_binary_output_arrives_unchanged(monkeypatch, repo):
    """Random bytes (every byte value, no line structure): the command reports their hash on stderr."""
    cmd = "head -c 3000000 /dev/urandom > /tmp/b; sha256sum /tmp/b >&2; cat /tmp/b"
    code, out, err, _ = _execute(monkeypatch, repo, "k8s-binary-output", cmd, 60)
    assert code == 0, err
    assert len(out) == 3_000_000 and hashlib.sha256(out).hexdigest() in err


def test_environment_values_keep_quotes_newlines_and_unicode(monkeypatch, repo):
    value = "a 'single' \"double\" $(not run) `nor this` \\ back\nsecond line\tünïcödé €"
    code, out, err, _ = _execute(
        monkeypatch, repo, "k8s-env-values", 'printf %s "$CONTRACT_VALUE"', 60, {"CONTRACT_VALUE": value}
    )
    assert code == 0, err
    assert out.decode() == value


def test_a_background_process_does_not_hold_the_execution_open(monkeypatch, repo):
    """As with Docker (`--init`): when the command exits, what it left running is ended."""
    cmd = "(sleep 1000 &); sleep 1000 & echo started; exit 3"
    code, out, err, elapsed = _execute(monkeypatch, repo, "k8s-background", cmd, 60)
    assert code == 3, err
    assert out == b"started\n" and elapsed < 60
