"""scripts/sonar-pr-quality.sh: the quality-step wrapper makes failures visible in the summary."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "sonar-pr-quality.sh"


def _setup(tmp_path: Path, scan_body: str) -> Path:
    """Clone the wrapper next to a stub sonar-scan.sh and return the wrapper path."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    wrapper = scripts / "sonar-pr-quality.sh"
    shutil.copy(SCRIPT, wrapper)
    scan = scripts / "sonar-scan.sh"
    scan.write_text("#!/usr/bin/env bash\n" + scan_body + "\n")
    scan.chmod(0o755)
    return wrapper


def _run(wrapper: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(wrapper), *args], capture_output=True, text=True, check=False)


def test_success_passes_report_through_and_says_posted(tmp_path):
    import os

    wrapper = _setup(
        tmp_path,
        'echo "## Quality report PR #7"\n'
        'echo "<!-- fabrikant-quality sha=abc -->"\n'
        'printf "%s\\n" "$*" > "$SONAR_CALL"',
    )
    call = tmp_path / "call"
    env = {**os.environ, "SONAR_CALL": str(call)}
    p = subprocess.run(
        ["bash", str(wrapper), "--pr", "7", "--base", "develop"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert p.returncode == 0
    assert "## Quality report PR #7" in p.stdout
    assert p.stdout.strip().splitlines()[-1] == "quality: report posted for PR #7"
    assert call.read_text().split() == ["--pr", "7", "--base", "develop", "--post"]


def test_failed_scan_reports_the_actual_error_and_exits_zero(tmp_path):
    wrapper = _setup(
        tmp_path,
        'echo "tests + coverage …" >&2\necho "[sonar-scan] ERROR: scanner failed (exit 2)" >&2\nexit 75',
    )
    p = _run(wrapper, "--pr", "819")
    assert p.returncode == 0
    assert "tests + coverage" in p.stdout
    line = p.stdout.strip().splitlines()[-1]
    assert line.startswith("quality: no report made for PR #819 — scan failed (exit 75): ")
    assert "ERROR: scanner failed (exit 2)" in line
    assert line.rstrip().endswith("scanner failed (exit 2)")  # the [sonar-scan] prefix is stripped


def test_failed_scan_without_error_line_uses_last_output_line(tmp_path):
    wrapper = _setup(tmp_path, 'echo "network down" >&2\n exit 78')
    p = _run(wrapper, "--pr", "3")
    assert p.returncode == 0
    line = p.stdout.strip().splitlines()[-1]
    assert "scan failed (exit 78): network down" in line


def test_failed_scan_with_generic_error_line_uses_it(tmp_path):
    wrapper = _setup(tmp_path, 'echo "fatal: no token configured" >&2\n exit 78')
    p = _run(wrapper, "--pr", "3")
    assert p.returncode == 0
    assert "scan failed (exit 78): fatal: no token configured" in p.stdout.strip().splitlines()[-1]


def test_failed_scan_without_output_still_names_the_exit_code(tmp_path):
    wrapper = _setup(tmp_path, "exit 127")
    p = _run(wrapper, "--pr", "3")
    assert p.returncode == 0
    line = p.stdout.strip().splitlines()[-1]
    assert line == "quality: no report made for PR #3 — scan failed (exit 127): scan exited 127 without output"


def test_missing_pr_argument_is_reported_honestly(tmp_path):
    wrapper = _setup(tmp_path, "exit 0")
    p = _run(wrapper, "--pr")
    assert p.returncode == 0
    assert p.stdout.strip() == "quality: no report made — --pr expects a PR number"
