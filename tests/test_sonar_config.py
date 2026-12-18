"""`[tool.sonar]` of pyproject.toml: the analysis covers the infrastructure code (issue #756).

Guards for the scanner configuration scripts/sonar-scan.sh runs with (pysonar reads it):
sources/test are comma-separated strings, the nested `[tool.sonar.coverage]` table becomes
`sonar.coverage.exclusions`. A typo would silently narrow (or empty) the analysis.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"

# The infrastructure paths the analysis must cover (issue #756).
_INFRA = ("scripts", "deploy", ".github", "Dockerfile", "compose.yaml")


def _sonar() -> dict:
    with open(PYPROJECT, "rb") as f:
        return tomllib.load(f)["tool"]["sonar"]


def _sources(sonar: dict) -> list[str]:
    return sonar["sources"].split(",")


def test_sources_cover_the_infrastructure_code():
    sources = _sources(_sonar())
    assert sources[0] == "src"  # the package stays first
    for path in _INFRA:
        assert path in sources, f"sonar sources miss {path}"


def test_sources_and_test_point_at_existing_paths():
    sonar = _sonar()
    for path in _sources(sonar) + sonar["test"].split(","):
        assert (ROOT / path).exists(), f"sonar path does not exist: {path}"


def test_tests_stay_out_of_sources():
    sonar = _sonar()
    assert sonar["test"] == "tests"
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
    assert "REPORT_RUFF_PATHS=(src tests scripts)" in lint


def test_pysonar_maps_the_configuration_to_sonar_properties():
    """The nested [tool.sonar.coverage] table must reach the scanner as sonar.coverage.exclusions."""
    from pysonar_scanner.configuration.pyproject_toml import TomlConfigurationLoader

    sonar = _sonar()
    props = TomlConfigurationLoader.load(PYPROJECT).sonar_properties
    assert props["sonar.sources"] == sonar["sources"]
    assert props["sonar.test"] == sonar["test"]
    assert props["sonar.coverage.exclusions"] == sonar["coverage"]["exclusions"]
