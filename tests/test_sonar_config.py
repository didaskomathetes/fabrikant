"""`[tool.sonar]` of pyproject.toml: the analysis covers the infrastructure code (issue #756).

Guards for the scanner configuration scripts/sonar-scan.sh runs with (pysonar reads it):
sources/tests are comma-separated strings, the nested `[tool.sonar.coverage]` table becomes
`sonar.coverage.exclusions`. A typo would silently narrow (or empty) the analysis.
"""

from __future__ import annotations

import re
import shlex
import tomllib
from pathlib import Path
from typing import TypedDict, cast

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"

# The infrastructure paths the analysis must cover (issue #756).
_INFRA = ("scripts", "deploy", ".github", "Dockerfile", "compose.yaml")


class _Coverage(TypedDict):
    exclusions: str


class _Sonar(TypedDict):
    sources: str
    tests: str
    coverage: _Coverage


def _sonar() -> _Sonar:
    with open(PYPROJECT, "rb") as f:
        return cast(_Sonar, tomllib.load(f)["tool"]["sonar"])


def _sources(sonar: _Sonar) -> list[str]:
    return sonar["sources"].split(",")


def _lint_array(lint: str, name: str) -> list[str]:
    """Parse a bash array assignment from lint.sh, ignoring layout and comments."""
    match = re.search(rf"^\s*{re.escape(name)}=\(([^)]*)\)", lint, flags=re.MULTILINE | re.DOTALL)
    assert match, f"scripts/lint.sh has no {name}=(...) assignment"
    return shlex.split(match.group(1), comments=True)


def test_sources_cover_the_infrastructure_code():
    sources = _sources(_sonar())
    assert sources[0] == "src"  # the package stays first
    for path in _INFRA:
        assert path in sources, f"sonar sources miss {path}"


def test_sources_and_test_point_at_existing_paths():
    sonar = _sonar()
    for path in _sources(sonar) + sonar["tests"].split(","):
        assert (ROOT / path).exists(), f"sonar path does not exist: {path}"


def test_tests_stay_out_of_sources():
    sonar = _sonar()
    assert sonar["tests"] == "tests"
    assert "tests" not in _sources(sonar)


def test_coverage_exclusions_keep_unmeasured_files_out():
    """The test run measures the package only (--cov=src): everything else would count as 0 %."""
    exclusions = _sonar()["coverage"]["exclusions"].split(",")
    for path in _INFRA:
        assert any(e == path or e.startswith(f"{path}/") for e in exclusions), f"coverage counts {path} as 0 %"
    assert not any(e == "src" or e.startswith("src/") for e in exclusions), "the package stays covered"


def test_ruff_report_paths_match_what_sonar_indexes():
    """lint.sh --reports warns 'unresolved file' for paths Sonar does not index — keep them equal."""
    lint = (ROOT / "scripts" / "lint.sh").read_text()
    assert _lint_array(lint, "REPORT_RUFF_PATHS") == ["src", "tests", "scripts"]


def test_ruff_report_paths_guard_tolerates_layout_but_rejects_an_extra_path():
    lint = "REPORT_RUFF_PATHS=(\n  src\n  tests  # test scope\n  scripts\n)\n"
    assert _lint_array(lint, "REPORT_RUFF_PATHS") == ["src", "tests", "scripts"]
    assert _lint_array(lint.replace("scripts", "scripts extra"), "REPORT_RUFF_PATHS") != ["src", "tests", "scripts"]


def test_ruff_report_paths_guard_requires_the_assignment():
    try:
        _lint_array("RUFF_PATHS=(src)\n", "REPORT_RUFF_PATHS")
    except AssertionError as exc:
        assert "REPORT_RUFF_PATHS" in str(exc)
    else:
        raise AssertionError("missing assignment must fail")


def test_pysonar_maps_the_configuration_to_sonar_properties():
    """The nested [tool.sonar.coverage] table must reach the scanner as sonar.coverage.exclusions."""
    from pysonar_scanner.configuration.pyproject_toml import TomlConfigurationLoader

    sonar = _sonar()
    props = TomlConfigurationLoader.load(PYPROJECT).sonar_properties
    assert props["sonar.sources"] == sonar["sources"]
    assert props["sonar.tests"] == sonar["tests"]  # sonar.test is ignored by the scanner
    assert "sonar.test" not in props
    assert props["sonar.coverage.exclusions"] == sonar["coverage"]["exclusions"]
