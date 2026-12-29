"""Guards for the CI workflow (docs/ci.md): no secret/state leaks."""

import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml
from conftest import pytest_collection_modifyitems

ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = ROOT  # standalone repo: repo root == package root; GitHub only loads <repo-root>/.github/workflows
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "fabrikant-ci.yml"


def _steps(wf: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for job in wf["jobs"].values():
        if called := job.get("uses"):  # reusable workflow of this repository: its steps are CI steps too
            yield from _steps(yaml.safe_load((REPO_ROOT / called).read_text()))
        else:
            yield from job["steps"]


def _load() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text())


def test_release_publishes_only_after_the_whole_ci():
    release = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release.yml").read_text())
    jobs = release["jobs"]
    gate = next(name for name, job in jobs.items() if job.get("uses") == f"./{WORKFLOW.relative_to(REPO_ROOT)}")

    # "on" is YAML 1.1 for true.
    assert "workflow_call" in yaml.safe_load(WORKFLOW.read_text())[True]
    assert gate in jobs["build"]["needs"]
    assert all("build" in jobs[publish]["needs"] for publish in ("pypi", "image"))


def test_state_not_uploaded_as_artifact():
    workflows = sorted(WORKFLOW.parent.glob("*.y*ml"))
    uploads = [
        step
        for workflow in workflows
        for step in _steps(yaml.safe_load(workflow.read_text()))
        if "upload-artifact" in step.get("uses", "")
    ]
    assert uploads, "no workflow uploads an artifact any more: this guard checks nothing"
    for step in uploads:
        paths = str(step.get("with", {}).get("path", "")).split("\n")
        for path in [p.strip() for p in paths if p.strip()] or [""]:
            assert "state" not in path
            assert path not in {".", "./", ""}


def test_sonar_password_not_exposed_to_pr_code():
    """Browser tests run PR code: no secret in their environment."""
    text = WORKFLOW.read_text()
    assert "secrets.SONAR_ADMIN_PASSWORD" not in text
    assert "echo $SONAR_ADMIN_PASSWORD" not in text


def test_playwright_installed_with_deps_before_browser_tests():
    runs = [s.get("run", "") for s in _steps(_load())]
    install = next(i for i, r in enumerate(runs) if "playwright install" in r)
    browser = next(i for i, r in enumerate(runs) if re.search(r"""-m\s+["']?browser\b""", r))
    assert "--with-deps" in runs[install]
    assert install < browser


def test_postgres_service_has_enough_shared_memory():
    """Parallel test workers exhaust Docker's 64 MB /dev/shm; health check options stay unchanged."""
    options = _load()["jobs"]["postgres"]["services"]["postgres"]["options"]
    shm = re.search(r"--shm-size\s+(\d+)([mg])", options)
    assert shm is not None, f"--shm-size missing from options: {options}"
    size_mb = int(shm.group(1)) * (1024 if shm.group(2) == "g" else 1)
    assert size_mb >= 512
    assert (
        '--health-cmd "pg_isready -U postgres" --health-interval 5s --health-timeout 5s --health-retries 10' in options
    )


def test_default_job_excludes_browser_tests():
    assert any('-m "not browser' in s.get("run", "") for s in _steps(_load()))


def test_perf_tests_run_serially():
    """Wall-clock budgets not under xdist CPU contention: parallel without perf, perf without -n."""
    runs = [s.get("run", "") for s in _steps(_load())]
    parallel = [r for r in runs if "pytest" in r and " -n " in r]
    assert parallel and all("not perf" in r for r in parallel)
    assert any("-m perf" in r and " -n " not in r for r in runs)


def test_state_and_token_gitignored():
    assert "state/" in (ROOT / ".gitignore").read_text().split()


@pytest.mark.parametrize(
    ("path", "ignored"),
    [
        ("fabrikant.env", True),
        ("fabrikant.env.bak", True),
        ("fabrikant.env~", True),
        (".fabrikant.env.swp", True),
        ("deploy/fabrikant.env.old", True),
        ("fabrik.env.bak", True),
        ("fabrikant.env.example", False),
        ("src/fabrikant/examples/fabrikant.env.example", False),
    ],
)
def test_env_file_copies_gitignored(path, ignored):
    """Backup/editor copies of the env file hold the same secrets; the examples stay committable."""
    # --no-index: judge the rules alone, tracked files would otherwise never count as ignored.
    result = subprocess.run(["git", "check-ignore", "--quiet", "--no-index", path], cwd=ROOT, check=False)
    assert result.returncode == (0 if ignored else 1)


def test_workflow_at_repo_root_where_github_discovers_it():
    assert WORKFLOW.is_file()
    assert REPO_ROOT == ROOT  # workflow sits directly at the repo root (no monorepo subdirectory)


def test_kubernetes_job_installs_the_chart_for_the_run_job_scenario():
    """The kind job installs the server and dispatcher next to the step namespace and runs the scenario."""
    kubernetes = _load()["jobs"]["kubernetes"]
    env = kubernetes["env"]
    assert env["FABRIKANT_TEST_K8S_NAMESPACE"] == "fabrikant-test"
    assert env["FABRIKANT_TEST_K8S_OPEN_NAMESPACE"] == "fabrikant-test-open"
    assert env["FABRIKANT_TEST_K8S_APP_NAMESPACE"] == "fabrikant"
    assert env["FABRIKANT_TEST_K8S_APP_RELEASE"] == "fabrikant"
    assert env["FABRIKANT_TEST_K8S_APP_TOKEN"]
    runs = [s.get("run", "") for s in kubernetes["steps"]]
    install = next(r for r in runs if "kind-cluster.sh app" in r)
    assert "kind-cluster.sh isolate" in next(r for r in runs if "isolate" in r)
    assert "FABRIKANT_TEST_K8S_APP_TOKEN" in install and '>> "$GITHUB_ENV"' in install
    # The tests that disrupt the shared server (deleting its Pod) run serially after the parallel ones.
    k8s_runs = [r for r in runs if "pytest" in r and "k8s" in r]
    assert len(k8s_runs) == 2, k8s_runs
    parallel, serial = k8s_runs
    assert '-m "k8s and not perf and not k8s_disruptive"' in parallel and " -n " in parallel
    assert '-m "k8s and k8s_disruptive and not perf"' in serial and " -n " not in serial


def test_quality_gates_present():
    """Coverage gate, JS lint and dependency audit run in CI (AGENTS.md)."""
    runs = [s.get("run", "") for s in _steps(_load())]
    assert any("--cov=fabrikant" in r and "not browser" in r for r in runs)
    assert any("biome" in r and "lint" in r for r in runs)
    assert any("pip-audit" in r for r in runs)
    assert any("actionlint" in r and "command -v shellcheck" in r for r in runs)
    assert "fail_under" in (ROOT / "pyproject.toml").read_text()


def test_release_sets_docker_latest_only_for_the_highest_release():
    """Issue #145: `latest` comes from scripts/release-latest.py, never from every tag (`raw` or `auto`)."""
    release = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release.yml").read_text())
    steps = release["jobs"]["image"]["steps"]
    latest = next(s for s in steps if s.get("id") == "latest")
    meta = next(s for s in steps if s.get("id") == "meta")
    assert "scripts/release-latest.py" in latest["run"]
    assert meta["with"]["flavor"] == "latest=${{ steps.latest.outputs.latest }}"
    assert "latest" not in meta["with"]["tags"]


@pytest.mark.parametrize(("markers", "refused"), [({"browser", "perf"}, True), ({"browser"}, False), ({"perf"}, False)])
def test_collection_refuses_a_browser_perf_test(markers, refused):
    item = cast(
        pytest.Item,
        SimpleNamespace(nodeid="tests/test_x.py::test_y", get_closest_marker=lambda name: name in markers or None),
    )
    if not refused:
        pytest_collection_modifyitems([item])
        return
    with pytest.raises(pytest.UsageError, match="test_x.py::test_y"):
        pytest_collection_modifyitems([item])
