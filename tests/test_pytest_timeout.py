"""Per-test timeout configuration (pytest-timeout): a hung test fails while the run continues."""

from __future__ import annotations

import subprocess
import sys
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_pytest_config_sets_per_test_timeout():
    """The repo test config enables a 480 s per-test timeout (below the 1800 s test-step budget)."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    options = config["tool"]["pytest"]["ini_options"]
    assert options["timeout"] == 480
    assert options["timeout_method"] == "signal"


def test_hung_test_is_killed_and_run_continues(tmp_path):
    """A hung test fails with a timeout and the following test still runs (observed via a subprocess)."""
    test_file = tmp_path / "test_hang.py"
    test_file.write_text(
        "import time\n\ndef test_hangs():\n    time.sleep(60)\n\ndef test_after_hang():\n    assert True\n"
    )
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(ROOT / "pyproject.toml"), "-o", "timeout=1", str(test_file)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    elapsed = time.monotonic() - started
    output = proc.stdout + proc.stderr
    assert proc.returncode == 1, output
    assert "Failed: Timeout (>1.0s) from pytest-timeout" in output
    assert "test_hangs" in output
    assert "1 failed, 1 passed" in output
    assert elapsed < 15
