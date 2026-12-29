"""Shared fixtures: import fabrikant, isolate RUNS_DIR / PROJECTS_DIR / env per test."""

import functools
import itertools
import logging
import os
import shlex
import shutil
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import js_coverage
import pytest

# Before the first fabrikant import: the developer's fabrikant.env must not leak into tests (CI has none).
os.environ["FABRIKANT_NO_ENV_FILE"] = "1"

from pg_support import TEST_DB_URL, DatabasePerTest, template_database
from sqlite_support import SqliteFromTemplate, build_template

from fabrikant import agentenv, auth, config, connections, engine, procs, runs, sandbox, schedule
from fabrikant import llm as llm_registry
from fabrikant.runstore import sql_store
from fabrikant.server import FabrikantHandler

# Env prefixes of real external backends (LLM providers, agent servers) that config
# loads locally from fabrikant.env — in CI there are none.
EXTERNAL_BACKEND_ENV_PREFIXES = ("FABRIKANT_LLM_", "FABRIKANT_AGENT_")

# Auth and sandbox variables that can also come from the developer's shell.
AMBIENT_ENV_VARS = (
    *agentenv.CLAUDE_AUTH_VARS,
    *agentenv.CODEX_AUTH_VARS,
    *agentenv.COPILOT_AUTH_VARS,
    agentenv.EXTRA_ALLOWLIST_VAR,
    "FABRIKANT_SANDBOX",
    "FABRIKANT_SANDBOX_RUNTIME",
    "FABRIKANT_REVIEWER_LOGIN",
    "FABRIKANT_ENV_FILE",
    "FABRIKANT_PROJECT_ENV_FILE",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITHUB_REVIEWER_TOKEN",
)

# serve_forever() checks the shutdown flag only every poll_interval seconds; the
# default (0.5 s) cost every HTTP test half a second in teardown.
SERVER_POLL_INTERVAL_S = 0.01
# Stand-in agent CLIs for integration tests, and the container image built from them (docs/ci.md).
STUB_DIR = Path(__file__).parent / "sandbox_stub"
# The stand-in agent CLIs in STUB_DIR (also in the stub image).
STUB_CLIS = ("claude", "copilot", "opencode")
# Every agent CLI the backends and LLM CLI providers can start (src/fabrikant/backends, llm_cli).
AGENT_CLIS = ("claude", "codex", "copilot", "opencode")
AGENT_CLI_GUARD_EXIT_CODE = 97
# Wrapper files written into a temporary directory prepended to PATH: they record an attempt and refuse to start.
AGENT_CLI_GUARD_SCRIPT = """#!/bin/sh
# Written by tests/conftest.py: fail the test instead of starting a real agent CLI.
printf '%s\\n' {program} >> {marker}
echo "fabrikant test guard: real agent CLI '{program}' would be started; mock the backend or use the agent_runtime fixture" >&2
exit {exit_code}
"""


def install_agent_cli_guard(guard_dir: Path) -> Path:
    """Write refusing wrappers for :data:`AGENT_CLIS` into ``guard_dir``; return the attempt-marker file."""
    guard_dir.mkdir(parents=True, exist_ok=True)
    marker = guard_dir / "attempted"
    for program in AGENT_CLIS:
        wrapper = guard_dir / program
        wrapper.write_text(
            AGENT_CLI_GUARD_SCRIPT.format(
                program=shlex.quote(program), marker=shlex.quote(str(marker)), exit_code=AGENT_CLI_GUARD_EXIT_CODE
            )
        )
        wrapper.chmod(0o755)
    return marker


def agent_cli_guard_failure(marker: Path) -> str | None:
    """The failure message naming every attempted real agent CLI, or None when the guard caught nothing."""
    if not marker.exists():
        return None
    attempted = sorted({line for line in marker.read_text().splitlines() if line.strip()})
    if not attempted:
        return None
    return (
        f"real agent CLI would be started: {', '.join(attempted)} (mock the backend or use the agent_runtime fixture)"
    )


@pytest.fixture(scope="session")
def _agent_cli_guard_dirs(tmp_path_factory):
    """New directories for the guard of each test, below one directory per pytest process.

    ``mktemp`` per test would list the whole base directory each time, which grows with every test."""
    root = tmp_path_factory.mktemp("agent-cli-guard")
    return (root / str(n) / "_agent-cli-guard" for n in itertools.count())


@pytest.fixture(autouse=True)
def _guard_real_agent_clis(_agent_cli_guard_dirs, monkeypatch):
    """Refuse to start real agent CLIs by default (#88).

    The guard directory comes first on PATH, so a test that forgets to mock a backend fails with the program
    name instead of running an installed CLI. The ``agent_runtime`` stand-ins and tests that prepend
    ``STUB_DIR`` still win because they are put in front of it. Docker/Kubernetes runtimes drop the guard
    directory together with the host CLIs via ``path_without(STUB_CLIS)``."""
    # Keep the guard out of the test's own tmp_path: tests assert on its exact contents.
    guard_dir = next(_agent_cli_guard_dirs)
    marker = install_agent_cli_guard(guard_dir)
    monkeypatch.setenv("PATH", f"{guard_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    yield
    failure = agent_cli_guard_failure(marker)
    if failure:
        pytest.fail(failure, pytrace=False)


def path_without(programs: tuple[str, ...]) -> str:
    """The host's PATH without the directories that hold one of ``programs`` (e.g. a real ``claude``)."""
    dirs = os.environ["PATH"].split(os.pathsep)
    return os.pathsep.join(d for d in dirs if not any(os.path.exists(os.path.join(d, p)) for p in programs))


SANDBOX_IMAGE_ENV = "FABRIKANT_TEST_SANDBOX_IMAGE"
# Kubernetes sandbox runtime tests (marker ``k8s``): a throwaway namespace and the stub image in the cluster.
K8S_NAMESPACE_ENV = "FABRIKANT_TEST_K8S_NAMESPACE"
K8S_IMAGE_ENV = "FABRIKANT_TEST_K8S_IMAGE"
K8S_CONTEXT_ENV = "FABRIKANT_TEST_K8S_CONTEXT"
# Set in the kind CI job: a missing cluster or setting fails the Kubernetes tests instead of skipping them.
K8S_REQUIRED_ENV = "FABRIKANT_TEST_K8S_REQUIRED"
# Network isolation (the step namespace chart deploy/helm/fabrikant-steps installed in the namespace): the proxy as
# http://<cluster IP>:<port> and an image with python3 for the gate. Without them the tests run with isolation off;
# with K8S_REQUIRED_ENV they are required.
K8S_PROXY_URL_ENV = "FABRIKANT_TEST_K8S_PROXY_URL"
K8S_GATE_IMAGE_ENV = "FABRIKANT_TEST_K8S_GATE_IMAGE"
# Set in the CI jobs that install a pinned helm: a missing binary fails the chart rendering tests instead of
# skipping them.
HELM_REQUIRED_ENV = "FABRIKANT_TEST_HELM_REQUIRED"


@pytest.fixture
def logs(caplog):
    """Reader of the process log (all levels): each call returns the messages logged since the last call, one
    per line (the operational messages of server, scheduler and runs go to module loggers, ADR 0091 decision 6)."""
    caplog.set_level(logging.DEBUG)

    def read() -> str:
        text = "".join(record.getMessage() + "\n" for record in caplog.records)
        caplog.clear()
        return text

    return read


@pytest.fixture
def needs_helm():
    """The ``helm`` binary, or a skip (locally) / failure (``HELM_REQUIRED_ENV``) when it is missing."""
    if shutil.which("helm") is None:
        if os.environ.get(HELM_REQUIRED_ENV):
            pytest.fail(f"helm is required here ({HELM_REQUIRED_ENV}) but not installed")
        pytest.skip("helm not installed")


def use_kubernetes_runtime(monkeypatch) -> None:
    """Point the sandbox at the Kubernetes runtime from the ``FABRIKANT_TEST_K8S_*`` variables.

    Without them the test is skipped, or fails when ``K8S_REQUIRED_ENV`` is set (ADR 0075 decision 12.1)."""
    namespace, image = os.environ.get(K8S_NAMESPACE_ENV), os.environ.get(K8S_IMAGE_ENV)
    problem = None
    try:
        import kubernetes  # noqa: F401
    except ImportError:
        problem = "the kubernetes library is not installed (extra fabrikant[k8s])"
    if not namespace or not image:
        problem = f"{K8S_NAMESPACE_ENV} and {K8S_IMAGE_ENV} are not set"
    proxy_url, gate_image = os.environ.get(K8S_PROXY_URL_ENV, ""), os.environ.get(K8S_GATE_IMAGE_ENV, "")
    if os.environ.get(K8S_REQUIRED_ENV) and not (proxy_url and gate_image):
        problem = problem or f"{K8S_PROXY_URL_ENV} and {K8S_GATE_IMAGE_ENV} are not set (network isolation)"
    if problem:
        if os.environ.get(K8S_REQUIRED_ENV):
            pytest.fail(f"Kubernetes tests are required here: {problem}")
        pytest.skip(problem)
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "kubernetes")
    monkeypatch.setenv(sandbox.IMAGE_VAR, image)
    monkeypatch.setenv("FABRIKANT_K8S_NAMESPACE", namespace)
    monkeypatch.setenv("FABRIKANT_K8S_CONTEXT", os.environ.get(K8S_CONTEXT_ENV, ""))
    monkeypatch.setenv("FABRIKANT_K8S_INSTALLATION", "test")
    monkeypatch.setenv("FABRIKANT_K8S_PULL_POLICY", "IfNotPresent")
    monkeypatch.setenv("FABRIKANT_K8S_STARTUP_TIMEOUT", "120")
    isolated = bool(proxy_url and gate_image)
    monkeypatch.setenv("FABRIKANT_K8S_NETWORK_ISOLATION", "required" if isolated else "off")
    monkeypatch.setenv("FABRIKANT_K8S_PROXY_URL", proxy_url if isolated else "")
    monkeypatch.setenv("FABRIKANT_K8S_GATE_IMAGE", gate_image if isolated else "")


# Run store backend: the SQL store is the only backend (the JSON backend was removed, #62).


@pytest.fixture(scope="session")
def _default_db_factory(tmp_path_factory):
    """Makes the default database of a test: a copy of one migrated template per pytest process, on PostgreSQL if
    requested (see pg_support), else a SQLite file (sqlite_support)."""
    if TEST_DB_URL:
        with template_database(TEST_DB_URL) as template:
            yield functools.partial(DatabasePerTest, TEST_DB_URL, template)
    else:
        yield functools.partial(SqliteFromTemplate, build_template(tmp_path_factory.mktemp("sqlite") / "template.db"))


@pytest.fixture(autouse=True)
def _isolate_kill_switch_pipeline(monkeypatch):
    """Each test gets its own kill-switch sample pipeline, source registry and configured switch, so a
    switch created in one test never consumes another test's samples on the process-wide pipeline."""
    from fabrikant import observability_live as live
    from fabrikant.observability import EventPipeline
    from fabrikant.secrets import redact_cached

    monkeypatch.setattr(live, "KILL_SWITCH_PIPELINE", EventPipeline(redact=redact_cached))
    monkeypatch.setattr(live, "_registered_kill_switch_sources", set())
    monkeypatch.setattr(live, "_kill_switch", None)
    yield
    if live._kill_switch is not None:
        live._kill_switch.close()


@pytest.fixture(autouse=True)
def _isolate_fabrikant_home(tmp_path, monkeypatch, _default_db_factory):
    """Redirect all writing FABRIKANT_HOME paths (runs/, state/)
    for every test into a tmp directory. Without this, engine tests that
    only isolate PROJECTS_DIR would write run records into the real fabrikant/runs/ (visible
    in `fabrikant runs` / UI). Tests that need their own paths override them
    afterwards per monkeypatch (e.g. fixture `runs_dir`). The default database is per test as well
    (a copy of a PostgreSQL or SQLite template) and is dropped again after the test."""
    home = tmp_path / "_fabrikant_home"
    monkeypatch.setattr(config, "RUNS_DIR", home / "runs")
    monkeypatch.setattr(config, "STATE_DIR", home / "state")
    monkeypatch.setattr(config, "SCRATCH_DIR", home / "state" / "scratch")
    # Never write/clean up worktrees in the real roots (XDG state or legacy in the repo).
    monkeypatch.setattr(config, "WORKTREES_DIR", home / "worktrees")
    monkeypatch.setattr(config, "LEGACY_WORKTREES_DIR", home / "legacy-worktrees")
    for removed in config.REMOVED_RUN_STORE_ENVS:  # a leftover in the shell would fail every CLI/MCP test
        monkeypatch.delenv(removed, raising=False)
    monkeypatch.delenv(config.DB_URL_ENV, raising=False)
    for checkpoint_env in (
        "FABRIKANT_CHECKPOINT_STORE",
        "FABRIKANT_CHECKPOINT_DIR",
        "FABRIKANT_ARTIFACTS",
        "FABRIKANT_ARTIFACTS_DIR",
    ):  # ADR 0082: the host default (and the retired parallel artifacts variables)
        monkeypatch.delenv(checkpoint_env, raising=False)
    for runlog_env in ("FABRIKANT_RUN_LOG_STORE", "FABRIKANT_RUN_LOG_DIR"):  # ADR 0083: the host (file) default
        monkeypatch.delenv(runlog_env, raising=False)
    # The test runner may itself sit in a Kubernetes pod: the run-log/checkpoint defaults must stay the
    # host ones unless a test opts in (ADR 0082/0083 select ``database`` on Kubernetes).
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    default_db = _default_db_factory()
    monkeypatch.setattr(config, "db_url", default_db)
    connections._invalidate()  # secret cache belongs to the previous test's DB
    yield
    default_db.drop()


#: scrypt cost the tests run with. The parameters ride in every hash string, so the code path is unchanged.
TEST_SCRYPT_N = 2**8
#: The production cost, captured before the fixture lowers it: keeps a silent downgrade in ``auth`` visible.
PRODUCTION_SCRYPT_N = auth.SCRYPT_N


@pytest.fixture(autouse=True)
def _fast_scrypt(monkeypatch):
    """Cheaper scrypt cost parameter for the tests: hashing and verification still run the full code path —
    the parameters travel inside every hash string and ``verify_password`` reads them back — but with
    ``TEST_SCRYPT_N`` instead of the production cost. The auth tests spent ~100 ms per hash/verify on the KDF
    alone. The dummy hash for unknown users is built at import time, so it is replaced here by one at the cheap
    cost (built once per session: a KDF in every test's setup would give part of the saving back)."""
    monkeypatch.setattr(auth, "SCRYPT_N", TEST_SCRYPT_N)
    monkeypatch.setattr(auth, "_DUMMY_HASH", _test_dummy_hash())


@functools.cache
def _test_dummy_hash() -> str:
    """The unknown-user dummy hash at ``TEST_SCRYPT_N`` (``_fast_scrypt`` lowers the cost before the first call)."""
    return auth.hash_password("dummy")


@pytest.fixture(autouse=True)
def _isolated_proc_registry(monkeypatch):
    """Fresh procs registry per test: backend tests register fake popens (invented PIDs)
    that a later `kill_all()` would otherwise send to real process groups."""
    monkeypatch.setattr(procs, "_live", set())


@pytest.fixture(autouse=True)
def _isolated_cron_fires(monkeypatch):
    """Fresh in-memory cron fire registry per test (the schedule outlook's `last_fire`, #389)."""
    monkeypatch.setattr(schedule, "_cron_fires", {})


@pytest.fixture(autouse=True)
def _isolated_run_state(monkeypatch):
    """Fresh process-global slot and queued-trigger registries per test.

    A test can shut down its own worker pool while trigger work is still queued (e.g. the
    paused-while-queued run-slot test): the dropped work never runs, so without this its key
    would remain in ``_queued_triggers`` and a later test's ``/api/schedule`` queue snapshot
    (same xdist worker) would count the foreign project. Fresh slot state likewise keeps a
    previous test's active claims and waiters out of the next schedule view."""
    monkeypatch.setattr(runs, "_slots_used", {})
    monkeypatch.setattr(runs, "_active_keys", set())
    monkeypatch.setattr(runs, "_priority_waiters", {})
    monkeypatch.setattr(runs, "_loop_waiters", {})
    monkeypatch.setattr(engine, "_queued_triggers", {})
    monkeypatch.setattr(engine, "_inflight_triggers", {})
    monkeypatch.setattr(engine, "_inflight_waiters", {})


@pytest.fixture(autouse=True)
def _no_real_backends(monkeypatch):
    """No real LLM/agent backends in tests: remove FABRIKANT_LLM_*/FABRIKANT_AGENT_* (loaded locally from
    fabrikant.env) so local runs behave like CI without backends. Otherwise
    tests pass locally only because a real model/a real server answers — and
    fail in CI. Tests that need a backend set it per monkeypatch.setenv."""
    ambient = [k for k in os.environ if k.startswith(EXTERNAL_BACKEND_ENV_PREFIXES) or k in AMBIENT_ENV_VARS]
    for key in ambient:
        monkeypatch.delenv(key)
    llm_registry.reset_cache()
    yield
    llm_registry.reset_cache()


@pytest.fixture(autouse=True)
def _isolated_spec_sources(tmp_path, monkeypatch):
    """Clear the spec search path (ADR 0047) per test: no real example specs/templates/registrations."""
    monkeypatch.delenv(config.PROJECTS_PATH_ENV, raising=False)
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path / "_projects")
    monkeypatch.setattr(config, "BUNDLED_PROJECTS_DIR", tmp_path / "_bundled-projects")
    monkeypatch.setattr(config, "USER_TEMPLATES_DIR", tmp_path / "_user-templates")
    monkeypatch.setattr(config, "REGISTRY_FILE", tmp_path / "_state" / "registered-projects.json")


@pytest.fixture(autouse=True)
def _dispose_sql_stores():
    """Close SQL run stores (own DB URL in the tmp state dir per test) after the test."""
    yield
    sql = sys.modules.get("fabrikant.runs.store_sql") or sys.modules.get("fabrikant.runstore_sql")
    if sql is not None:
        sql.dispose_stores()


@pytest.fixture
def store_backend(runs_dir):
    """The run store backend under test — SQL is the only backend (#62)."""
    return "sql"


@pytest.fixture
def store(store_backend):
    """Concrete backend behind ``STORE`` for the parametrized store suite."""
    return sql_store()


@pytest.fixture
def runs_dir(tmp_path, monkeypatch):
    d = tmp_path / "runs"
    d.mkdir()
    monkeypatch.setattr(config, "RUNS_DIR", d)
    return d


@pytest.fixture
def projects_dir(tmp_path, monkeypatch):
    d = tmp_path / "projects"
    d.mkdir()
    monkeypatch.setattr(config, "PROJECTS_DIR", d)
    return d


@pytest.fixture
def clean_token(monkeypatch):
    monkeypatch.delenv("FABRIKANT_TOKEN", raising=False)
    return monkeypatch


@pytest.fixture
def live_server():
    """Factory: start fabrikant HTTP servers on free ports (without scheduler) → base URL.

    All started servers are stopped in teardown."""
    servers: list[ThreadingHTTPServer] = []

    def start() -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), FabrikantHandler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, args=(SERVER_POLL_INTERVAL_S,), daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def _default_message_language(monkeypatch):
    """Server messages are asserted in German (the suite predates the English default), independent of the host env.

    Tests of the default language itself unset the variable explicitly (see test_backend_i18n.py).
    """
    monkeypatch.setenv("FABRIKANT_LANG", "de")


@pytest.fixture(
    params=["host", pytest.param("docker", marks=pytest.mark.docker), pytest.param("kubernetes", marks=pytest.mark.k8s)]
)
def agent_runtime(request, monkeypatch) -> str:
    """Where the stand-in agent CLIs run: as host processes (``host``), in a real agent container
    (``docker``) or in a pod (``kubernetes``). Docker needs the image::

        docker build -t fabrikant-sandbox-stub tests/sandbox_stub
        FABRIKANT_TEST_SANDBOX_IMAGE=fabrikant-sandbox-stub uv run pytest -m docker

    Kubernetes needs a namespace and the image in the cluster (see :func:`use_kubernetes_runtime`) and
    runs with ``-m k8s``.

    Only the host gets the stand-ins on its PATH; an isolated runtime finds them in its image alone.
    """
    if request.param == "host":
        monkeypatch.setenv("PATH", f"{STUB_DIR}{os.pathsep}{os.environ['PATH']}")
        return "host"
    # An isolated CLI comes from the image: the server's PATH must not need it, so the host has none of them.
    monkeypatch.setenv("PATH", path_without(STUB_CLIS))
    if request.param == "kubernetes":
        use_kubernetes_runtime(monkeypatch)
        return "kubernetes"
    image = os.environ.get(SANDBOX_IMAGE_ENV)
    if not image:
        pytest.skip(f"{SANDBOX_IMAGE_ENV} is not set (see the agent_runtime fixture)")
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv(sandbox.IMAGE_VAR, image)
    monkeypatch.setenv(sandbox.NETWORK_VAR, "none")  # the stand-ins need no network
    return "docker"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Refuse a test that is both `browser` and `perf`: no CI job can run it. The browser job runs in parallel and
    excludes `perf` (wall-clock budgets would measure the other workers); the perf step has no Chromium.
    This aborts every pytest run that collects such a test, whatever `-m` selects, so it shows up locally at once."""
    both = [i.nodeid for i in items if i.get_closest_marker("browser") and i.get_closest_marker("perf")]
    if both:
        raise pytest.UsageError(f"a test cannot be both `browser` and `perf` (see the CI browser job): {both}")


# JavaScript coverage of the web UI (browser tests): write coverage-js.lcov (see tests/js_coverage.py).
_JS_COVERAGE = js_coverage.CoverageCollector()
_RESTORE_PLAYWRIGHT: object = None


def _xdist_worker_id(config: pytest.Config) -> str | None:
    """Worker id for an xdist worker process; None on the controller/normal pytest run."""
    workerinput = getattr(config, "workerinput", None)
    if not isinstance(workerinput, dict):
        return None
    return str(workerinput.get("workerid", f"worker-{os.getpid()}"))


def pytest_sessionstart(session: pytest.Session) -> None:
    global _RESTORE_PLAYWRIGHT
    if _xdist_worker_id(session.config) is None:
        shutil.rmtree(js_coverage.partial_dir(), ignore_errors=True)
    try:
        _RESTORE_PLAYWRIGHT = js_coverage.install(_JS_COVERAGE)
    except (ImportError, AttributeError):
        _RESTORE_PLAYWRIGHT = None


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if callable(_RESTORE_PLAYWRIGHT):
        _RESTORE_PLAYWRIGHT()
    worker = _xdist_worker_id(session.config)
    js_coverage.write_partial(_JS_COVERAGE, worker or "main")
    if worker is None:
        js_coverage.merge_partials()
