"""scripts/lint.sh: Gate (alle Checks, Exit 1 bei rot) und Sonar-Report-Modus (Funde ≠ Fehler)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "lint.sh"
EX_FINDINGS = 1
EX_CONFIG = 78
# pyright --outputjson gibt JSON auf stdout aus; die übrigen Tools schreiben per --output-file / -o.
_PYRIGHT_OUT = '{"generalDiagnostics": [{"file": "/x/src/m.py", "severity": "error", "message": "m", "rule": "r", "range": {"start": {"line": 0}}}]}'
# --reports mode: the file linters print JSON to stdout (the file arguments are ignored by the stubs).
_DEFAULT_TOOL_STUBS = {
    "shellcheck": """echo '{"comments": []}'""",
    "hadolint": "echo '[]'",
    "actionlint": "echo '[]'",
}
# One finding each — for the merge test.
_FILE_LINTER_FIXTURES = {
    "shellcheck": """echo '{"comments": [{"file": "scripts/x.sh", "line": 3, "column": 1, "level": "warning", "code": 2086, "message": "quote it"}]}'""",
    "hadolint": """echo '[{"file": "Dockerfile", "line": 12, "column": 1, "level": "warning", "code": "DL3013", "message": "pin it"}]'""",
    "actionlint": """echo '[{"message": "undefined property", "filepath": ".github/workflows/ci.yml", "line": 7, "column": 2, "kind": "expression", "snippet": "", "end_column": 9}]'""",
}


def _run(tmp_path: Path, uv: str, *args: str, tools: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "uv"
    stub.write_text(f"#!/bin/sh\n{uv}\n")
    stub.chmod(0o755)
    for name, body in {**_DEFAULT_TOOL_STUBS, **(tools or {})}.items():
        tool = bindir / name
        tool.write_text(f"#!/bin/sh\n{body}\n")
        tool.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)


def test_gate_green(tmp_path):
    p = _run(tmp_path, "exit 0")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "alle Checks grün" in p.stdout


def test_gate_runs_all_checks_and_lists_red_ones(tmp_path):
    p = _run(tmp_path, 'case "$*" in *pyright*|*bandit*) exit 1;; *) exit 0;; esac')
    assert p.returncode == EX_FINDINGS, p.stdout + p.stderr
    assert "ROT: pyright bandit" in p.stdout


def test_reports_mode_tolerates_findings_and_converts_pyright(tmp_path):
    uv = f"case \"$*\" in *pyright*) echo '{_PYRIGHT_OUT}'; exit 1;; *) exit 1;; esac"
    out = tmp_path / "reports"
    p = _run(tmp_path, uv, "--reports", str(out))
    assert p.returncode == 0, p.stdout + p.stderr
    sonar = json.loads((out / "external-issues.json").read_text())
    assert sonar["issues"][0]["ruleId"] == "pyright:r"


def test_reports_mode_runs_file_linters_and_merges_into_external_issues(tmp_path):
    out = tmp_path / "reports"
    p = _run(
        tmp_path,
        'case "$*" in *pyright*) echo "{}";; *) exit 1;; esac',
        "--reports",
        str(out),
        tools=_FILE_LINTER_FIXTURES,
    )
    assert p.returncode == 0, p.stdout + p.stderr
    sonar = json.loads((out / "external-issues.json").read_text())
    assert sorted(i["ruleId"] for i in sonar["issues"]) == [
        "actionlint:expression",
        "hadolint:DL3013",
        "shellcheck:SC2086",
    ]
    assert {r["engineId"] for r in sonar["rules"]} == {"actionlint", "hadolint", "shellcheck"}


@pytest.mark.parametrize("tool", ["shellcheck", "hadolint", "actionlint"])
def test_reports_mode_file_linter_error_is_config(tmp_path, tool):
    p = _run(
        tmp_path,
        'case "$*" in *pyright*) echo "{}";; *) exit 1;; esac',
        "--reports",
        str(tmp_path / "r"),
        tools={tool: "exit 2"},
    )
    assert p.returncode == EX_CONFIG, p.stdout + p.stderr
    assert f"FEHLER: {tool}" in p.stdout


@pytest.mark.parametrize("tool", ["ruff", "bandit", "pyright"])
def test_reports_mode_tool_error_is_config(tmp_path, tool):
    uv = f'case "$*" in *{tool}*) exit 2;; *pyright*) echo "{{}}";; esac'
    p = _run(tmp_path, uv, "--reports", str(tmp_path / "reports"))
    assert p.returncode == EX_CONFIG, p.stdout + p.stderr
    assert f"FEHLER: {tool}" in p.stdout


def test_reports_mode_broken_pyright_output_is_config(tmp_path):
    p = _run(tmp_path, 'case "$*" in *pyright*) echo "nicht json";; esac', "--reports", str(tmp_path / "r"))
    assert p.returncode == EX_CONFIG, p.stdout + p.stderr
    assert "FEHLER: sonar_issues" in p.stdout
