"""scripts/sonar-scan.sh: exit codes report the failure class (ADR 0035, sysexits 75/78).

Runs against a guaranteed-closed port or a health stub; `docker` and `uv` are stubs in the PATH.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import SERVER_POLL_INTERVAL_S

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "sonar-scan.sh"
PROBE = SCRIPT.parent / "sonar_probe.py"


def _copy_scan_script(dest: Path) -> None:
    """Copy the script together with its HTTP probe (sonar-scan.sh resolves it next to itself)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(SCRIPT, dest)
    shutil.copy(PROBE, dest.parent / PROBE.name)


EX_GATE_RED = 1
EX_TEMPFAIL = 75
EX_CONFIG = 78
EX_NOTFOUND = 127


# The script's built-in SonarQube address (`SONAR_HOST_URL` unset): `http://127.0.0.1:9000`.
DEFAULT_HOST = ("127.0.0.1", 9000)


def _default_host_listening() -> bool:
    """Whether something answers on the script's default address (e.g. a developer's local SonarQube)."""
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(DEFAULT_HOST) == 0


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _stub(bindir: Path, name: str, body: str) -> None:
    exe = bindir / name
    exe.write_text(f"#!/bin/sh\n{body}\n")
    exe.chmod(0o755)


def _sonar_stub(health_status: int = 200, token_body: bytes = b'{"token": "new"}') -> type[BaseHTTPRequestHandler]:
    """SonarQube stub: GET (Health) answers `health_status` with GREEN, POST (token creation) `token_body`."""

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler-API
            self._reply(health_status, b'{"health": "GREEN"}')

        def do_POST(self):  # noqa: N802
            self._reply(200, token_body)

        def log_message(self, *_args):
            pass

    return Handler


@contextmanager
def _serve(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, args=(SERVER_POLL_INTERVAL_S,), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def green_server() -> Iterator[str]:
    with _serve(_sonar_stub()) as url:
        yield url


def _run(
    tmp_path: Path,
    *,
    token: str | None,
    docker_exit: int = 0,
    host_url: str | None = None,
    uv: str | None = None,
    bindir: Path | None = None,
    script: Path = SCRIPT,
    extra_env: Mapping[str, str | None] | None = None,
    args: list[str] | None = None,
    docker_on_path: bool = True,
) -> subprocess.CompletedProcess:
    """Run the script with stubs; an ``extra_env`` value of ``None`` removes the variable."""
    if bindir is None:
        bindir = tmp_path / "bin"
        bindir.mkdir()
    if docker_on_path:
        _stub(bindir, "docker", f"exit {docker_exit}")
    if uv is not None:
        _stub(bindir, "uv", uv)
    if not (bindir / "python3").exists():
        # The script starts python3 many times: skip a version manager's slow shim (pyenv) on the PATH.
        (bindir / "python3").symlink_to(os.path.realpath(sys.executable))
    token_file = tmp_path / "sonar-token.txt"
    if token is not None:
        token_file.write_text(token)
    # No inherited SONAR_* (e.g. the suite itself runs under `SONAR_BRANCH=auto sonar-scan.sh`).
    inherited = {k: v for k, v in os.environ.items() if not k.startswith("SONAR_")}
    base_path = os.environ["PATH"]
    if not docker_on_path:  # sandbox: no docker anywhere in the PATH
        base_path = os.pathsep.join(_dirs_without_docker(base_path.split(os.pathsep), tmp_path))
    env = {
        **inherited,
        "PATH": f"{bindir}{os.pathsep}{base_path}",
        "SONAR_HOST_URL": host_url or f"http://127.0.0.1:{_closed_port()}",
        "SONAR_TOKEN_FILE": str(token_file),
        "SONAR_READY_TIMEOUT": "1",
        "SONAR_LINT_CMD": "",  # analyzer reports only in the tests for them (else scripts/lint.sh would run against the uv stub)
        **(extra_env or {}),
    }
    env = {k: v for k, v in env.items() if v is not None}
    return subprocess.run(["bash", str(script), *(args or [])], env=env, capture_output=True, text=True, timeout=60)


def _dirs_without_docker(dirs: list[str], tmp_path: Path) -> list[str]:
    """PATH dirs, where a dir that holds `docker` is replaced by a symlink mirror without it."""
    out = []
    for n, d in enumerate(dirs):
        src = Path(d)
        if not (src / "docker").exists():
            out.append(d)
            continue
        mirror = tmp_path / f"nodocker{n}"
        mirror.mkdir()
        for f in src.iterdir():
            if f.name != "docker":
                (mirror / f.name).symlink_to(f)
        out.append(str(mirror))
    return out


def test_unreachable_server_with_cached_token_is_tempfail(tmp_path):
    p = _run(tmp_path, token="tok")
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "not GREEN" in p.stdout


def test_unreachable_server_without_token_is_tempfail(tmp_path):
    p = _run(tmp_path, token=None)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "token generation failed" in p.stdout


def test_docker_start_failure_is_config(tmp_path):
    p = _run(tmp_path, token="tok", docker_exit=1)
    assert p.returncode == EX_CONFIG, p.stdout + p.stderr


@pytest.mark.skipif(
    _default_host_listening(), reason="a SonarQube listens on the default 127.0.0.1:9000, so the default is reachable"
)
def test_missing_docker_cli_without_host_url_is_config_with_hint(tmp_path):
    """No docker in the sandbox (k8s runner, #529), default name, no SONAR_HOST_URL: clear config error."""
    p = _run(tmp_path, token="tok", docker_on_path=False, extra_env={"SONAR_HOST_URL": None})
    assert p.returncode == EX_CONFIG, p.stdout + p.stderr
    assert "SONAR_HOST_URL" in p.stdout
    assert "docker compose up" not in p.stdout
    assert "command not found" not in p.stderr


def test_missing_docker_cli_with_explicit_host_url_stays_tempfail(tmp_path):
    """An explicitly configured but unreachable instance is a transient outage (ADR 0036), not config."""
    p = _run(tmp_path, token="tok", docker_on_path=False)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "command not found" not in p.stderr


def test_missing_pysonar_is_not_found_not_tempfail(tmp_path, green_server):
    """`uv run pysonar` ends with 2 when the scanner is missing — the script must report 127, not 75."""
    uv = 'case "$*" in *"command -v pysonar"*) exit 1;; *pysonar*) exit 2;; *) exit 0;; esac'
    p = _run(tmp_path, token="tok", host_url=green_server, uv=uv)
    assert p.returncode == EX_NOTFOUND, p.stdout + p.stderr
    assert "pysonar not found" in p.stdout


def test_failed_upload_is_tempfail(tmp_path, green_server):
    uv = 'case "$*" in *"command -v pysonar"*) exit 0;; *pysonar*) exit 1;; *) exit 0;; esac'
    p = _run(tmp_path, token="tok", host_url=green_server, uv=uv)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "scanner failed" in p.stdout


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_cached_token_is_config_not_tempfail(tmp_path, status):
    """Revoked token: waiting does not fix it (ADR 0035 → environment)."""
    with _serve(_sonar_stub(health_status=status)) as url:
        p = _run(tmp_path, token="old", host_url=url)
    assert p.returncode == EX_CONFIG, p.stdout + p.stderr
    assert "scanner token rejected" in p.stdout


def test_malformed_token_response_is_config_not_outcome(tmp_path):
    with _serve(_sonar_stub(token_body=b"<html>proxy</html>")) as url:
        p = _run(tmp_path, token=None, host_url=url)
    assert p.returncode == EX_CONFIG, p.stdout + p.stderr
    assert "contains no token" in p.stdout


@pytest.mark.parametrize(("pytest_exit", "expected"), [(1, EX_GATE_RED), (2, EX_GATE_RED), (4, EX_CONFIG), (137, 137)])
def test_pytest_exit_maps_to_kind(tmp_path, green_server, pytest_exit, expected):
    """Failing tests/collection errors → outcome (1); invocation/setup errors → 78; signal unchanged."""
    uv = f'case "$*" in *pytest*) exit {pytest_exit};; *) exit 0;; esac'
    p = _run(tmp_path, token="tok", host_url=green_server, uv=uv)
    assert p.returncode == expected, p.stdout + p.stderr


# --- Secrets: never on a command line, never in the PR head's test/lint commands ---------------------------
def _recording_stub(seen: list[tuple[str, str | None]]) -> type[BaseHTTPRequestHandler]:
    """SonarQube stub (health GREEN, token generation OK) that records (method, Authorization) per request."""

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, body: bytes) -> None:
            seen.append((self.command, self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler API
            self._reply(b'{"health": "GREEN"}')

        def do_POST(self):  # noqa: N802
            self._reply(b'{"token": "generated-token"}')

        def log_message(self, *_args):
            pass

    return Handler


def _basic(user_pass: str) -> str:
    return "Basic " + base64.b64encode(user_pass.encode()).decode()


@pytest.mark.parametrize("token_file", [None, "file-token"])
def test_sonar_token_from_env_wins_over_token_file_and_generation(tmp_path, token_file):
    seen: list[tuple[str, str | None]] = []
    with _serve(_recording_stub(seen)) as url:
        p = _run(tmp_path, token=token_file, host_url=url, uv="exit 1", extra_env={"SONAR_TOKEN": "env-token"})
    assert p.returncode == EX_GATE_RED, p.stdout + p.stderr  # stubbed red test run, after the readiness check
    assert "Using SONAR_TOKEN from the environment" in p.stdout
    assert ("POST", _basic("admin:admin")) not in seen  # no token generation
    authed = [auth for method, auth in seen if auth is not None]
    assert authed and set(authed) == {_basic("env-token:")}
    if token_file is None:
        assert not (tmp_path / "sonar-token.txt").exists()  # nothing generated, nothing cached


def test_credentials_never_appear_on_a_command_line(tmp_path):
    """Admin password and scanner token reach the HTTP probe through its environment, not argv (ps, /proc)."""
    argv_log = tmp_path / "python-argv"
    bindir = _bindir_with(tmp_path, python3=f'printf "%s\\n" "$*" >> "{argv_log}"; exec "{sys.executable}" "$@"')
    seen: list[tuple[str, str | None]] = []
    with _serve(_recording_stub(seen)) as url:
        p = _run(
            tmp_path,
            token=None,
            host_url=url,
            uv="exit 1",
            bindir=bindir,
            extra_env={"SONAR_ADMIN_PASSWORD": "admin-secret"},
        )
    assert p.returncode == EX_GATE_RED, p.stdout + p.stderr
    assert ("POST", _basic("admin:admin-secret")) in seen
    assert ("GET", _basic("generated-token:")) in seen
    argv = argv_log.read_text()
    assert "sonar_probe.py" in argv
    assert "admin-secret" not in argv and "generated-token" not in argv


def test_test_and_lint_cmds_run_without_sonar_secrets(tmp_path, green_server):
    """SONAR_TEST_CMD / SONAR_LINT_CMD run the scanned (PR head) code: no SONAR_TOKEN, no admin password."""
    report = 'echo "token=${SONAR_TOKEN-unset} admin=${SONAR_ADMIN_PASSWORD-unset} lint_dir=${SONAR_LINT_DIR-unset}"'
    test_env, lint_env = tmp_path / "test-env", tmp_path / "lint-env"
    bindir = _bindir_with(tmp_path, scanner="exit 1")
    p = _run(
        tmp_path,
        token=None,
        host_url=green_server,
        bindir=bindir,
        extra_env={
            "SONAR_TOKEN": "env-token",
            "SONAR_ADMIN_PASSWORD": "admin-secret",
            "SONAR_TEST_CMD": f'{report} > "{test_env}"',
            "SONAR_LINT_CMD": f'{report} > "{lint_env}"',
            "SONAR_LINT_DIR": str(tmp_path / "lint"),
            "SONAR_SCANNER": "scanner",
            "SONAR_COVERAGE_PATHS": "",
        },
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr  # stubbed scanner failure, after both commands
    assert test_env.read_text().split()[:2] == ["token=unset", "admin=unset"]
    assert lint_env.read_text().split() == ["token=unset", "admin=unset", f"lint_dir={tmp_path / 'lint'}"]


def _full_scan_stub() -> type[BaseHTTPRequestHandler]:
    """SonarQube stub for the full scan: Health GREEN, CE task SUCCESS, Gate OK."""

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler-API
            if "/api/ce/task" in self.path:
                self._reply(200, b'{"task": {"status": "SUCCESS"}}')
            elif "/api/qualitygates/project_status" in self.path:
                self._reply(200, b'{"projectStatus": {"status": "OK"}}')
            else:
                self._reply(200, b'{"health": "GREEN"}')

        def log_message(self, *_args):
            pass

    return Handler


# uv stub for the full main scan (new sonar-scan.sh): pytest green,
# `command -v pysonar` pre-check OK, pysonar uploads (CE task ID in the output),
# cleanup script fails (advisory → warning, exit 0).
_FULL_SCAN_UV = (
    'case "$*" in'
    ' *"command -v pysonar"*) exit 0;;'
    " *pytest*) exit 0;;"
    " *sonar-pr-cleanup*) exit 1;;"
    ' *pysonar*) echo "upload … api/ce/task?id=01234567-89ab-cdef-0123-456789abcdef …"; exit 0;;'
    " *) exit 0;;"
    " esac"
)


def test_cleanup_failure_does_not_break_scan(tmp_path):
    """Legacy PR project cleanup is advisory (ADR 0053): failure → warning, exit 0."""
    with _serve(_full_scan_stub()) as url:
        p = _run(tmp_path, token="tok", host_url=url, uv=_FULL_SCAN_UV)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "Quality Gate OK" in p.stdout
    assert "WARNING" in p.stdout and "cleaning up" in p.stdout


def test_pr_scan_skips_cleanup(tmp_path):
    """PR scan (SONAR_PR set): the legacy cleanup does not run (ADR 0053)."""
    bindir = _bindir_with(
        tmp_path,
        gh=f"printf '42\\tfeat/z\\tmain\\t{PR_HEAD_SHA}\\n'",
        git=f'case "$*" in *rev-parse*) echo {PR_HEAD_SHA};; esac',
    )
    with _serve(_full_scan_stub()) as url:
        p = _run(
            tmp_path,
            token="tok",
            host_url=url,
            uv=_FULL_SCAN_UV,
            bindir=bindir,
            extra_env={"SONAR_PR": "42"},
        )
    assert p.returncode == 0, p.stdout + p.stderr
    assert "Quality Gate OK" in p.stdout
    assert "Cleaning up orphaned" not in p.stdout  # cleanup only in the main scan


def test_unexpected_command_failure_is_config(tmp_path, green_server):
    """An unprotected command fails (set -e): not exit 1 (= "gate red"), but 78."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _stub(bindir, "mktemp", "exit 1")
    uv = 'case "$*" in *"command -v pysonar"*) exit 0;; *) exit 0;; esac'
    p = _run(tmp_path, token="tok", host_url=green_server, uv=uv, bindir=bindir)
    assert p.returncode == EX_CONFIG, p.stdout + p.stderr
    assert "unexpected error" in p.stdout


# ---------------------------------------------------------------- PR-Head-Checkout (SONAR_PR_HEAD_REF)
def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def pr_repo(tmp_path) -> dict[str, Path | str]:
    """origin (main + branch `feat`) and a clone with a copy of the script under ``fabrikant/scripts/``."""
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "f.txt").write_text("main")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "main")
    _git(origin, "checkout", "-qb", "feat")
    (origin / "f.txt").write_text("feat")
    _git(origin, "commit", "-qam", "feat")
    feat_sha = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "main")
    main_sha = _git(origin, "rev-parse", "HEAD")
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _git(clone, "checkout", "-q", "--detach", "origin/main")
    script = clone / "fabrikant" / "scripts" / "sonar-scan.sh"
    _copy_scan_script(script)
    return {"clone": clone, "script": script, "feat": feat_sha, "main": main_sha}


def _scan_head(tmp_path: Path, repo: dict, green_server: str, ref: str | None) -> str:
    """Run the script; the uv stub pins the scanned HEAD (pytest invocation → red, ends before pysonar)."""
    clone = repo["clone"]
    uv = f'git -C "{clone}" rev-parse HEAD > "{tmp_path}/head.txt"; exit 1'
    env: dict[str, str | None] = {} if ref is None else {"SONAR_PR_HEAD_REF": ref}
    p = _run(tmp_path, token="tok", host_url=green_server, uv=uv, script=repo["script"], extra_env=env)
    assert p.returncode == EX_GATE_RED, p.stdout + p.stderr
    return (tmp_path / "head.txt").read_text().strip()


def test_pr_run_checks_out_pr_head(tmp_path, green_server, pr_repo):
    assert _scan_head(tmp_path, pr_repo, green_server, "feat") == pr_repo["feat"]


@pytest.mark.parametrize("ref", [None, "", "{pr_head_ref}"])
def test_no_pr_scans_default_checkout(tmp_path, green_server, pr_repo, ref):
    assert _scan_head(tmp_path, pr_repo, green_server, ref) == pr_repo["main"]


def _advance_origin_main(tmp_path: Path) -> str:
    """One more commit on origin's main (after the clone): the clone's local `main` is now stale."""
    origin = tmp_path / "origin"
    (origin / "g.txt").write_text("later on main")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "later")
    return _git(origin, "rev-parse", "HEAD")


def _pr_scan_env(tmp_path: Path, repo: dict, green_server: str, project_dir: Path) -> dict[str, str]:
    """PR-mode run (PR 42, feat → main) up to the scanner; returns what the scanner saw.

    The scanner stub records its base-lookup environment and the refs it would resolve, then fails
    (no upload → 75), which is enough to check the scanner's view.
    """
    out = tmp_path / "scanner-view"
    record = (
        f'git -C "{project_dir}" rev-parse refs/remotes/origin/main > "{out}.origin"; '
        f'git -C "{project_dir}" rev-parse -q --verify refs/heads/main > "{out}.local"; '
        f'printf "%s\\n%s" "${{CIRCLECI:-}}" "${{CIRCLE_SHA1:-}}" > "{out}.env"; exit 1'
    )
    bindir = _bindir_with(tmp_path, gh=f"printf '42\\tfeat\\tmain\\t{repo['feat']}\\n'", scanner=record)
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        bindir=bindir,
        script=repo["script"],
        extra_env={
            "SONAR_PR": "42",
            "SONAR_PROJECT_DIR": str(project_dir),
            "SONAR_SCANNER": "scanner",
            "SONAR_TEST_CMD": "true",
            "SONAR_COVERAGE_PATHS": "",
            "CIRCLECI": None,
            "CIRCLE_SHA1": None,
        },
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr  # stubbed upload failure
    circleci, sha = (Path(f"{out}.env").read_text().split("\n") + [""])[:2]
    return {
        "origin": Path(f"{out}.origin").read_text().strip(),
        "local": Path(f"{out}.local").read_text().strip(),
        "circleci": circleci,
        "sha": sha,
        "head": _git(project_dir, "rev-parse", "HEAD"),
        "log": p.stdout,
    }


def test_pr_scan_points_scanner_at_fresh_origin_base_when_base_is_checked_out(tmp_path, green_server, pr_repo):
    """Usual layout: the user's checkout has a stale `main` checked out, the run worktree is detached.

    The scanner resolves refs/heads/<base> first; the local branch must not move, so the scan refreshes
    origin/<base> and makes the scanner look that up first (CIRCLECI=true).
    """
    clone = pr_repo["clone"]
    new_main = _advance_origin_main(tmp_path)
    _git(clone, "checkout", "-q", "main")
    run_dir = tmp_path / "run"
    _git(clone, "worktree", "add", "-q", "--detach", str(run_dir), "origin/main")
    view = _pr_scan_env(tmp_path, pr_repo, green_server, run_dir)
    assert view["origin"] == new_main
    assert view["local"] == pr_repo["main"]  # checked-out local base untouched
    assert view["circleci"] == "true"
    assert view["sha"] == view["head"]


def test_pr_scan_without_local_base_creates_none(tmp_path, green_server, pr_repo):
    clone = pr_repo["clone"]
    new_main = _advance_origin_main(tmp_path)
    _git(clone, "branch", "-q", "-D", "main")
    view = _pr_scan_env(tmp_path, pr_repo, green_server, clone)
    assert view["origin"] == new_main
    assert view["local"] == ""
    assert view["circleci"] == "true"


def test_pr_scan_with_failed_base_fetch_warns_and_keeps_scanner_defaults(tmp_path, green_server, pr_repo):
    clone = pr_repo["clone"]
    _git(clone, "remote", "set-url", "origin", str(tmp_path / "nowhere"))
    view = _pr_scan_env(tmp_path, pr_repo, green_server, clone)
    assert "WARNING: git fetch origin main failed" in view["log"]
    assert view["circleci"] == ""
    assert view["sha"] == ""


def test_unfetchable_pr_head_is_tempfail(tmp_path, green_server, pr_repo):
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        uv="exit 0",
        script=pr_repo["script"],
        extra_env={"SONAR_PR_HEAD_REF": "gone"},
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "not fetchable" in p.stdout


# --- Branch/PR analysis (Community Branch Plugin) ---------------------------------------------

# Log the pysonar invocation and make it fail: enough to check the scanner parameters.
_UV_RECORD = (
    'case "$*" in *"command -v pysonar"*) exit 0;; *pysonar*) echo "$*" > "$SCAN_ARGS_FILE"; exit 1;; *) exit 0;; esac'
)
PR_HEAD_SHA = "abc123"


def _scan_args(
    tmp_path: Path,
    green_server: str,
    env: dict[str, str],
    bindir: Path | None = None,
    args: list[str] | None = None,
) -> str:
    args_file = tmp_path / "scan-args"
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        uv=_UV_RECORD,
        bindir=bindir,
        extra_env={**env, "SCAN_ARGS_FILE": str(args_file)},
        args=args,
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr  # stubbed upload error
    return args_file.read_text()


def _bindir_with(tmp_path: Path, **stubs: str) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in stubs.items():
        _stub(bindir, name, body)
    return bindir


def test_default_scan_has_no_branch_params(tmp_path, green_server):
    """Without SONAR_BRANCH/SONAR_PR it stays with the main-branch analysis (loop `sonar-scan`)."""
    args = _scan_args(tmp_path, green_server, {})
    assert "sonar.branch" not in args and "sonar.pullrequest" not in args


def test_explicit_branch_is_passed_to_scanner(tmp_path, green_server):
    args = _scan_args(tmp_path, green_server, {"SONAR_BRANCH": "feature/x"})
    assert "-Dsonar.branch.name=feature/x" in args


def test_auto_branch_uses_current_git_branch(tmp_path, green_server):
    bindir = _bindir_with(tmp_path, git='case "$*" in *symbolic-ref*) echo topic/y;; esac')
    args = _scan_args(tmp_path, green_server, {"SONAR_BRANCH": "auto"}, bindir=bindir)
    assert "-Dsonar.branch.name=topic/y" in args


def test_pr_passes_pull_request_params(tmp_path, green_server):
    bindir = _bindir_with(
        tmp_path,
        gh=f"printf '42\\tfeat/z\\tmain\\t{PR_HEAD_SHA}\\n'",
        git=f'case "$*" in *rev-parse*) echo {PR_HEAD_SHA};; esac',
    )
    args = _scan_args(tmp_path, green_server, {"SONAR_PR": "42", "SONAR_BRANCH": "ignored"}, bindir=bindir)
    for param in ("sonar.pullrequest.key=42", "sonar.pullrequest.branch=feat/z", "sonar.pullrequest.base=main"):
        assert f"-D{param}" in args
    assert "sonar.branch.name" not in args  # PR takes precedence


def test_cli_pr_scan_uses_native_pull_request_params(tmp_path, green_server):
    """CLI PR mode (--pr N): native plugin PR analysis (sonar.pullrequest.*), no separate key —
    the project key comes from [tool.sonar] (pyproject.toml), no -Dsonar.projectKey override."""
    bindir = _bindir_with(
        tmp_path,
        gh=f"printf '449\\tfeat/z\\tmain\\t{PR_HEAD_SHA}\\n'",
        git=f'case "$*" in *rev-parse*) echo {PR_HEAD_SHA};; esac',
    )
    args = _scan_args(tmp_path, green_server, {}, bindir=bindir, args=["--pr", "449"])
    for param in ("sonar.pullrequest.key=449", "sonar.pullrequest.branch=feat/z", "sonar.pullrequest.base=main"):
        assert f"-D{param}" in args
    assert "sonar.projectKey" not in args


def test_project_key_for_api_queries_comes_from_pyproject(tmp_path, green_server):
    """Without SONAR_PROJECT_KEY the key for the API queries (Gate/Measures/Issues) is derived
    from [tool.sonar] of the project — the same source as the scanner. A wrong key =
    404 on the gate query = Gate UNKNOWN (exit 75), even though the analysis was SUCCESS."""
    project = tmp_path / "proj"
    project.mkdir()
    (project / "pyproject.toml").write_text('[tool.sonar]\nprojectKey = "acme:app"\n')
    bindir = _bindir_with(tmp_path, scanner="exit 1")
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        bindir=bindir,
        extra_env={
            "SONAR_PROJECT_DIR": str(project),
            "SONAR_TEST_CMD": "true",
            "SONAR_COVERAGE_PATHS": "",
            "SONAR_SCANNER": "scanner",
        },
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr  # stubbed scanner error
    assert "projectKey=acme:app" in p.stdout


# pysonar detection ok, scanner invocation fails (→ EX_TEMPFAIL); other invocations = noise.
_NOISE_UV = 'case "$*" in *"command -v pysonar"*) exit 0;; *pysonar*) exit 1;; *) echo NOISE-ON-STDOUT;; esac'


def test_cli_pr_mode_keeps_intermediate_output_off_stdout(tmp_path, green_server):
    """PR mode: stdout carries only the PR report — test/analyzer output goes to stderr."""
    bindir = _bindir_with(
        tmp_path,
        gh=f"printf '449\\tfeat/z\\tmain\\t{PR_HEAD_SHA}\\n'",
        git=f'case "$*" in *rev-parse*) echo {PR_HEAD_SHA};; esac',
    )
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        uv=_NOISE_UV,
        bindir=bindir,
        args=["--pr", "449"],
        extra_env={
            "SONAR_PROJECT_DIR": str(tmp_path),  # hermetic: no coverage.xml → the tests always run
            "SONAR_TEST_CMD": "echo NOISE-ON-STDOUT",
            "SONAR_LINT_CMD": "echo LINT-NOISE-ON-STDOUT",
        },
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "NOISE-ON-STDOUT" not in p.stdout and "LINT-NOISE-ON-STDOUT" not in p.stdout
    assert "NOISE-ON-STDOUT" in p.stderr and "LINT-NOISE-ON-STDOUT" in p.stderr


def test_main_mode_keeps_test_output_on_stdout(tmp_path, green_server):
    """Main/branch mode: stdout stays the log channel (no OUT_FD redirection)."""
    p = _run(tmp_path, token="tok", host_url=green_server, uv=_NOISE_UV)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "NOISE-ON-STDOUT" in p.stdout


def test_unknown_pr_is_config(tmp_path, green_server):
    """Invocation error is caught before the test run (→ environment, not transient)."""
    bindir = _bindir_with(tmp_path, gh="exit 1")
    p = _run(tmp_path, token="tok", host_url=green_server, bindir=bindir, extra_env={"SONAR_PR": "999"})
    assert p.returncode == EX_CONFIG, p.stdout + p.stderr
    assert "PR '999' not found" in p.stdout


def test_auto_on_detached_head_is_config(tmp_path, green_server):
    bindir = _bindir_with(tmp_path, git="exit 1")
    p = _run(tmp_path, token="tok", host_url=green_server, bindir=bindir, extra_env={"SONAR_BRANCH": "auto"})
    assert p.returncode == EX_CONFIG, p.stdout + p.stderr
    assert "detached" in p.stdout


def test_unresolved_placeholder_means_no_pr(tmp_path, green_server):
    """Cron run of the same loop: `{pr_number}` stays literal → main-branch analysis, no gh call."""
    bindir = _bindir_with(tmp_path, gh="exit 99")
    args = _scan_args(tmp_path, green_server, {"SONAR_PR": "{pr_number}", "SONAR_BRANCH": "{x}"}, bindir=bindir)
    assert "sonar.branch" not in args and "sonar.pullrequest" not in args


# --- Result report (SONAR_REPORT_FILE) ---------------------------------------------------------

_REPORT_API = {
    "/api/ce/task": {"task": {"status": "SUCCESS"}},
    "/api/qualitygates/project_status": {
        "projectStatus": {
            "status": "ERROR",
            "conditions": [{"status": "ERROR", "metricKey": "new_coverage", "actualValue": "50.0"}],
        }
    },
    "/api/measures/component": {
        "component": {
            "measures": [{"metric": "new_coverage", "period": {"value": "50.0"}}, {"metric": "coverage", "value": "90"}]
        }
    },
    "/api/issues/search": {
        "total": 1,
        "issues": [
            {
                "rule": "python:S1",
                "severity": "MINOR",
                "impacts": [{"severity": "LOW"}, {"severity": "HIGH"}],
                "message": "m",
                "component": "fabrikant:src/x.py",
                "line": 3,
            }
        ],
    },
}


def _report_stub(seen: list[str] | None = None) -> type[BaseHTTPRequestHandler]:
    """SonarQube stub for the full run: Health GREEN + fixed answers per API path."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler-API
            if seen is not None:
                seen.append(self.path)
            path = self.path.split("?", 1)[0]
            body = json.dumps(_REPORT_API.get(path, {"health": "GREEN", "status": "UP"})).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    return Handler


def test_report_file_is_written_even_when_gate_is_red(tmp_path):
    """Red gate: exit 1 (outcome), but the report is written — the PR comment needs it."""
    report = tmp_path / "out" / "report.json"
    comment = tmp_path / "out" / "comment.md"
    uv = (
        'case "$*" in *"command -v pysonar"*) exit 0;; '
        '*pysonar*) echo "INFO: http://x/api/ce/task?id=abc-123"; exit 0;; *) exit 0;; esac'
    )
    with _serve(_report_stub()) as url:
        p = _run(
            tmp_path,
            token="tok",
            host_url=url,
            uv=uv,
            extra_env={
                "SONAR_REPORT_FILE": str(report),
                "SONAR_COMMENT_FILE": str(comment),
                "SONAR_LINK_BASE": "https://github.com/o/r/blob/abc",
                "SONAR_PROJECT_KEY": "fabrikant",
            },
        )
    assert p.returncode == EX_GATE_RED, p.stdout + p.stderr
    data = json.loads(report.read_text())
    assert data["status"] == "ERROR"
    assert data["conditions"][0]["metricKey"] == "new_coverage"
    assert data["measures"] == {"new_coverage": "50.0", "coverage": "90"}  # period value for new_*
    issue = data["issues"][0]
    assert issue["path"] == "src/x.py"  # repo-relative (standalone: no monorepo prefix), not the Sonar component
    assert issue["severity"] == "HIGH"  # highest impact severity instead of legacy MINOR
    assert data["dashboard"].endswith("dashboard?id=fabrikant")
    assert "[src/x.py:3](https://github.com/o/r/blob/abc/src/x.py#L3)" in comment.read_text()


def test_report_requests_new_cognitive_complexity(tmp_path):
    """Main/branch scan asks SonarQube for the new-code cognitive complexity measure."""
    report = tmp_path / "out" / "report.json"
    seen: list[str] = []
    uv = (
        'case "$*" in *"command -v pysonar"*) exit 0;; '
        '*pysonar*) echo "INFO: http://x/api/ce/task?id=abc-123"; exit 0;; *) exit 0;; esac'
    )
    with _serve(_report_stub(seen)) as url:
        p = _run(
            tmp_path,
            token="tok",
            host_url=url,
            uv=uv,
            extra_env={
                "SONAR_REPORT_FILE": str(report),
                "SONAR_PROJECT_KEY": "fabrikant",
            },
        )
    assert p.returncode == EX_GATE_RED, p.stdout + p.stderr
    measure_requests = [path for path in seen if path.startswith("/api/measures/component?")]
    assert len(measure_requests) == 1
    assert "new_cognitive_complexity" in measure_requests[0]


def _measure_request_with_metric_list(tmp_path, monkeypatch, metric_list) -> str:
    """Run the main/branch report against a stub whose /api/metrics/search answers `metric_list`."""
    monkeypatch.setitem(_REPORT_API, "/api/metrics/search", metric_list)
    seen: list[str] = []
    uv = (
        'case "$*" in *"command -v pysonar"*) exit 0;; '
        '*pysonar*) echo "INFO: http://x/api/ce/task?id=abc-123"; exit 0;; *) exit 0;; esac'
    )
    with _serve(_report_stub(seen)) as url:
        p = _run(
            tmp_path,
            token="tok",
            host_url=url,
            uv=uv,
            extra_env={"SONAR_REPORT_FILE": str(tmp_path / "out" / "report.json"), "SONAR_PROJECT_KEY": "fabrikant"},
        )
    assert p.returncode == EX_GATE_RED, p.stdout + p.stderr
    measure_requests = [path for path in seen if path.startswith("/api/measures/component?")]
    assert len(measure_requests) == 1
    return measure_requests[0]


def test_report_requests_only_metrics_the_instance_defines(tmp_path, monkeypatch):
    """An instance without `new_cognitive_complexity`: the measures request leaves it out (the API would
    answer 404 for the whole request) and keeps the defined metrics."""
    defined = ["new_coverage", "new_duplicated_lines_density", "new_violations", "new_security_hotspots", "coverage"]
    request = _measure_request_with_metric_list(
        tmp_path, monkeypatch, {"metrics": [{"key": k} for k in defined], "paging": {"total": len(defined)}}
    )
    assert "new_cognitive_complexity" not in request
    assert (
        "metricKeys=new_coverage,new_duplicated_lines_density,new_violations,new_security_hotspots,coverage" in request
    )


def test_report_requests_all_metrics_when_the_list_is_truncated(tmp_path, monkeypatch):
    """A truncated metric list (paging total above the entries) proves nothing: every metric is requested."""
    request = _measure_request_with_metric_list(
        tmp_path, monkeypatch, {"metrics": [{"key": "coverage"}], "paging": {"total": 900}}
    )
    assert "new_cognitive_complexity" in request and "new_violations" in request


# --- External projects (SONAR_PROJECT_DIR, SONAR_TEST_CMD, SONAR_SCANNER, SONAR_SCANNER_ARGS) ------------


def test_other_project_uses_its_dir_test_cmd_scanner_and_args(tmp_path, green_server):
    """Merchant Assistant & co.: tests/scanner run in the project, not in the fabrikant directory."""
    project = tmp_path / "proj"
    project.mkdir()
    out = tmp_path / "scanner-call"
    bindir = _bindir_with(tmp_path, scanner=f'echo "cwd=$(pwd) args=$*" > "{out}"; exit 1')
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        bindir=bindir,
        extra_env={
            "SONAR_PROJECT_DIR": str(project),
            "SONAR_TEST_CMD": "pwd > tests-ran-here",
            "SONAR_COVERAGE_PATHS": "cov/coverage-*.xml",
            "SONAR_SCANNER": "scanner --flag",
            "SONAR_SCANNER_ARGS": "-Dsonar.projectKey=merchant -Dsonar.sources=src,libs",
        },
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr  # stubbed scanner error
    assert (project / "tests-ran-here").read_text().strip() == str(project)
    assert "WARNING: no coverage report" in p.stdout  # cov/coverage-*.xml does not exist
    call = out.read_text()
    assert call.startswith(f"cwd={project} args=--flag ")
    for arg in ("-Dsonar.python.coverage.reportPaths=cov/coverage-*.xml", "-Dsonar.projectKey=merchant",
                "-Dsonar.sources=src,libs"):  # fmt: skip
        assert arg in call


def test_javascript_coverage_report_is_passed_to_scanner(tmp_path, green_server):
    """The browser tests' LCOV report is read next to the Python coverage report."""
    project = tmp_path / "proj"
    project.mkdir()
    (project / "coverage-js.lcov").write_text("SF:src/fabrikant/web/app.js\nend_of_record\n")
    args = _scan_args(
        tmp_path,
        green_server,
        {
            "SONAR_PROJECT_DIR": str(project),
            "SONAR_TEST_CMD": "true",
            "SONAR_JS_COVERAGE_PATHS": "coverage-js.lcov",
        },  # fmt: skip
    )
    assert "-Dsonar.javascript.lcov.reportPaths=coverage-js.lcov" in args
    assert "-Dsonar.python.coverage.reportPaths=coverage.xml" in args


def test_missing_javascript_coverage_report_warns(tmp_path, green_server):
    args_file = tmp_path / "scan-args"
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        uv=_UV_RECORD,
        extra_env={
            "SCAN_ARGS_FILE": str(args_file),
            "SONAR_TEST_CMD": "true",
            "SONAR_JS_COVERAGE_PATHS": "missing-js.lcov",
        },
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "-Dsonar.javascript.lcov.reportPaths=missing-js.lcov" in args_file.read_text()
    assert "WARNING: no JavaScript coverage report" in p.stdout


@pytest.mark.parametrize(("js_lcov", "expect_flag"), [(True, True), (False, False)])
def test_report_file_script_gets_javascript_coverage_flag(tmp_path, js_lcov, expect_flag):
    """Main-mode report script receives --javascript-coverage only when the LCOV exists."""
    script = tmp_path / "fabrikant" / "scripts" / "sonar-scan.sh"
    _copy_scan_script(script)
    args_file = tmp_path / "report-args.json"
    (script.parent / "sonar_report.py").write_text(
        "import json, os, sys\nwith open(os.environ['REPORT_ARGS_FILE'], 'w') as f:\n    json.dump(sys.argv[1:], f)\n"
    )
    project = tmp_path / "proj"
    project.mkdir()
    (project / "coverage.xml").write_text("<coverage/>")
    if js_lcov:
        (project / "coverage-js.lcov").write_text("SF:src/fabrikant/web/app.js\nend_of_record\n")
    bindir = _bindir_with(
        tmp_path,
        scanner='echo "INFO: http://sonar/api/ce/task?id=abc-123"; exit 0',
        git='case "$*" in *"rev-parse --show-prefix"*) echo "";; *) exit 0;; esac',
    )
    with _serve(_report_stub()) as url:
        p = _run(
            tmp_path,
            token="tok",
            host_url=url,
            bindir=bindir,
            script=script,
            extra_env={
                "SONAR_PROJECT_DIR": str(project),
                "SONAR_TEST_CMD": "true",
                "SONAR_COVERAGE_PATHS": "coverage.xml",
                "SONAR_JS_COVERAGE_PATHS": "coverage-js.lcov",
                "SONAR_SCANNER": "scanner",
                "SONAR_REPORT_FILE": str(tmp_path / "report.json"),
                "SONAR_PROJECT_KEY": "fabrikant",
                "REPORT_ARGS_FILE": str(args_file),
            },
        )
    assert p.returncode == EX_GATE_RED, p.stdout + p.stderr
    assert ("--javascript-coverage" in json.loads(args_file.read_text())) is expect_flag


@pytest.mark.parametrize(("js_lcov", "expect_flag"), [(True, True), (False, False)])
def test_cli_pr_report_script_gets_javascript_coverage_flag(tmp_path, js_lcov, expect_flag):
    """PR-mode report script receives --javascript-coverage only when the LCOV exists."""
    project = tmp_path / "proj"
    project.mkdir()
    if js_lcov:
        (project / "coverage-js.lcov").write_text("SF:src/fabrikant/web/app.js\nend_of_record\n")
    args_file = tmp_path / "report-args"
    uv = (
        'case "$*" in '
        '*sonar-pr-report.py*) printf "%s\\n" "$*" > "$REPORT_ARGS_FILE"; exit 0;; '
        '*"command -v pysonar"*) exit 0;; '
        '*pysonar*) echo "INFO: http://sonar/api/ce/task?id=abc-123"; exit 0;; '
        "*) exit 0;; esac"
    )
    bindir = _bindir_with(
        tmp_path,
        gh=f"printf '449\\tfeat/z\\tmain\\t{PR_HEAD_SHA}\\n'",
        git=f'case "$*" in *rev-parse*) echo {PR_HEAD_SHA};; *) exit 1;; esac',
        uv=uv,
    )
    with _serve(_report_stub()) as url:
        p = _run(
            tmp_path,
            token="tok",
            host_url=url,
            bindir=bindir,
            args=["--pr", "449"],
            extra_env={
                "SONAR_PROJECT_DIR": str(project),
                "SONAR_TEST_CMD": "true",
                "SONAR_JS_COVERAGE_PATHS": "coverage-js.lcov",
                "REPORT_ARGS_FILE": str(args_file),
            },
        )
    assert p.returncode == 0, p.stdout + p.stderr
    assert ("--javascript-coverage" in args_file.read_text()) is expect_flag


def test_default_test_cmd_runs_python_and_browser_tests(tmp_path, green_server):
    calls = tmp_path / "pytest-calls"
    uv = (
        'case "$*" in '
        f'*playwright.sync_api*) echo PROBE >> "{calls}"; exit 0;; '
        '*"command -v pysonar"*) exit 0;; '
        "*pysonar*) exit 1;; "
        f'*) echo "$*" >> "{calls}"; exit 0;; esac'
    )
    p = _run(tmp_path, token="tok", host_url=green_server, uv=uv)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    logged = calls.read_text()
    assert "PROBE" in logged
    assert "not browser and not perf" in logged and "coverage.xml" in logged
    assert "--dist worksteal" in logged
    assert "skipping browser tests" not in p.stdout


def test_default_test_cmd_skips_browser_tests_without_chromium(tmp_path, green_server):
    """No Playwright Chromium: skip only the browser half, keep coverage.xml, claim no JS LCOV."""
    project = tmp_path / "proj"
    project.mkdir()
    # A stale LCOV from an earlier run must not be passed on / reported as this run's coverage.
    (project / "coverage-js.lcov").write_text("SF:src/fabrikant/web/app.js\nend_of_record\n")
    calls = tmp_path / "pytest-calls"
    args_file = tmp_path / "scan-args"
    bindir = _bindir_with(tmp_path, scanner=f'printf "%s\\n" "$@" > "{args_file}"; exit 1')
    uv = f'case "$*" in *playwright.sync_api*) exit 1;; *) echo "$*" >> "{calls}"; exit 0;; esac'
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        uv=uv,
        bindir=bindir,
        extra_env={"SONAR_PROJECT_DIR": str(project), "SONAR_SCANNER": "scanner"},
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    logged = calls.read_text()
    assert "not browser and not perf" in logged and "coverage.xml" in logged
    assert "--dist worksteal" not in logged
    assert "WARNING: Playwright Chromium not found — skipping browser tests" in p.stdout
    assert "no JavaScript coverage report" not in p.stdout
    assert "sonar.javascript.lcov.reportPaths" not in args_file.read_text()


def test_default_test_cmd_runs_browser_tests_with_chromium_and_js_lcov(tmp_path, green_server):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "coverage-js.lcov").write_text("SF:src/fabrikant/web/app.js\nend_of_record\n")
    calls = tmp_path / "pytest-calls"
    args_file = tmp_path / "scan-args"
    bindir = _bindir_with(tmp_path, scanner=f'printf "%s\\n" "$@" > "{args_file}"; exit 1')
    uv = f'case "$*" in *playwright.sync_api*) exit 0;; *) echo "$*" >> "{calls}"; exit 0;; esac'
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        uv=uv,
        bindir=bindir,
        extra_env={"SONAR_PROJECT_DIR": str(project), "SONAR_SCANNER": "scanner"},
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    logged = calls.read_text()
    assert "not browser and not perf" in logged and "coverage.xml" in logged
    assert "--dist worksteal" in logged
    assert "skipping browser tests" not in p.stdout
    assert "-Dsonar.javascript.lcov.reportPaths=coverage-js.lcov" in args_file.read_text()


def test_explicit_test_cmd_skips_browser_detection(tmp_path, green_server):
    """An explicit SONAR_TEST_CMD is used as is, with no Chromium probe and no skip."""
    calls = tmp_path / "calls"
    bindir = _bindir_with(tmp_path, scanner="exit 1")
    uv = f'case "$*" in *playwright.sync_api*) echo PROBE >> "{calls}"; exit 1;; *) exit 0;; esac'
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        uv=uv,
        bindir=bindir,
        extra_env={"SONAR_TEST_CMD": f'echo CUSTOM >> "{calls}"', "SONAR_SCANNER": "scanner"},
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    content = calls.read_text()
    assert "CUSTOM" in content
    assert "PROBE" not in content
    assert "skipping browser tests" not in p.stdout


def test_existing_coverage_report_gives_no_warning(tmp_path, green_server):
    project = tmp_path / "proj"
    (project / "cov").mkdir(parents=True)
    (project / "cov" / "coverage-0.xml").write_text("<coverage/>")
    bindir = _bindir_with(tmp_path, scanner="exit 1")
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        bindir=bindir,
        extra_env={
            "SONAR_PROJECT_DIR": str(project),
            "SONAR_TEST_CMD": "true",
            "SONAR_COVERAGE_PATHS": "other.xml,cov/coverage-*.xml",  # comma list: one match suffices
            "SONAR_SCANNER": "scanner",
        },
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "no coverage report" not in p.stdout


def test_missing_custom_scanner_is_not_found(tmp_path, green_server):
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        uv="exit 0",
        extra_env={"SONAR_SCANNER": "/nonexistent/pysonar"},
    )
    assert p.returncode == EX_NOTFOUND, p.stdout + p.stderr
    assert "scanner not found" in p.stdout


@pytest.mark.parametrize(("gate_status", "expected"), [("OK", EX_GATE_RED), ("ERROR", EX_GATE_RED)])
def test_scanner_failure_after_upload_is_outcome_with_report(tmp_path, gate_status, expected, monkeypatch):
    """Project script uploads and then reports failing tests (exit 1): not "transient", the report is still produced."""
    monkeypatch.setitem(_REPORT_API, "/api/qualitygates/project_status", {"projectStatus": {"status": gate_status}})
    report = tmp_path / "report.json"
    bindir = _bindir_with(tmp_path, scanner='echo "INFO: http://x/api/ce/task?id=abc-123"; exit 1')
    with _serve(_report_stub()) as url:
        p = _run(
            tmp_path,
            token="tok",
            host_url=url,
            bindir=bindir,
            extra_env={"SONAR_SCANNER": "scanner", "SONAR_TEST_CMD": "true", "SONAR_COVERAGE_PATHS": "",
                       "SONAR_REPORT_FILE": str(report)},
        )  # fmt: skip
    assert p.returncode == expected, p.stdout + p.stderr
    assert json.loads(report.read_text())["status"] == gate_status
    assert "no coverage report" not in p.stdout  # empty = project config, no warning


def test_empty_coverage_paths_passes_no_coverage_arg(tmp_path, green_server):
    out = tmp_path / "scanner-call"
    bindir = _bindir_with(tmp_path, scanner=f'echo "$*" > "{out}"; exit 1')
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        bindir=bindir,
        extra_env={"SONAR_SCANNER": "scanner", "SONAR_TEST_CMD": "true", "SONAR_COVERAGE_PATHS": "",
                   "SONAR_BRANCH": "feat/x"},
    )  # fmt: skip
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr  # no CE task in the output → upload failed
    assert out.read_text().split() == ["-Dsonar.branch.name=feat/x"]


# --- Analyzer reports (SONAR_LINT_CMD → ruff/bandit/pyright as external issues) ---------------------------------


def test_lint_reports_are_passed_to_scanner(tmp_path, green_server):
    """Only existing, non-empty reports are passed as import parameters."""
    lint_dir = tmp_path / "lint"
    cmd = 'echo "[]" > "$SONAR_LINT_DIR/ruff.json"; echo "{}" > "$SONAR_LINT_DIR/external-issues.json"'
    args = _scan_args(tmp_path, green_server, {"SONAR_LINT_CMD": cmd, "SONAR_LINT_DIR": str(lint_dir)})
    assert f"-Dsonar.python.ruff.reportPaths={lint_dir}/ruff.json" in args
    assert f"-Dsonar.externalIssuesReportPaths={lint_dir}/external-issues.json" in args
    assert "bandit" not in args


def test_stale_lint_reports_are_removed_before_run(tmp_path, green_server):
    lint_dir = tmp_path / "lint"
    lint_dir.mkdir()
    (lint_dir / "bandit.json").write_text("{}")  # leftover from an earlier run
    args = _scan_args(tmp_path, green_server, {"SONAR_LINT_CMD": "true", "SONAR_LINT_DIR": str(lint_dir)})
    assert "reportPaths" not in args.replace("coverage.reportPaths", "").replace("javascript.lcov.reportPaths", "")
    assert not (lint_dir / "bandit.json").exists()


@pytest.mark.parametrize(("lint_exit", "expected"), [(1, EX_CONFIG), (2, EX_CONFIG), (127, EX_NOTFOUND), (137, 137)])
def test_lint_failure_maps_to_kind(tmp_path, green_server, lint_exit, expected):
    """Findings are not exit ≠ 0 (lint.sh --reports) — a failure is setup (78), a missing tool is 127, the signal stays."""
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        uv="exit 0",
        extra_env={"SONAR_LINT_CMD": f"exit {lint_exit}", "SONAR_LINT_DIR": str(tmp_path / "lint")},
    )
    assert p.returncode == expected, p.stdout + p.stderr
    assert "analyzer reports failed" in p.stdout
    assert 'SONAR_LINT_CMD=""' in p.stdout


def test_custom_lint_cmd_keeps_callers_lint_project_dir(tmp_path, green_server):
    """LINT_PROJECT_DIR is passed only to the default lint.sh command, never overwriting a custom caller's."""
    out = tmp_path / "lint-project-dir"
    cmd = f'printf "%s" "${{LINT_PROJECT_DIR-unset}}" > "{out}"'
    _scan_args(
        tmp_path,
        green_server,
        {"SONAR_LINT_CMD": cmd, "SONAR_LINT_DIR": str(tmp_path / "lint"), "LINT_PROJECT_DIR": "/caller/dir"},
    )
    assert out.read_text() == "/caller/dir"


def test_foreign_project_can_opt_out_of_default_lint_cmd(tmp_path, green_server):
    """Empty SONAR_LINT_CMD still skips analyzer reports for projects that do not use fabrikant's linters."""
    project = tmp_path / "proj"
    project.mkdir()
    bindir = _bindir_with(tmp_path, scanner="exit 1")
    env: dict[str, str | None] = {
        "SONAR_PROJECT_DIR": str(project),
        "SONAR_TEST_CMD": "true",
        "SONAR_SCANNER": "scanner",
        "SONAR_LINT_CMD": "",
    }
    p = _run(tmp_path, token="tok", host_url=green_server, bindir=bindir, extra_env=env)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "Analyzer reports" not in p.stdout


_TEST_LINT_SH = """#!/bin/sh
while [ $# -gt 0 ]; do
  case "$1" in
    --project) project="$2"; shift 2 ;;
    --reports) dir="$2"; shift 2 ;;
    *) shift ;;
  esac
done
printf '%s\\n%s\\n%s\\n%s\\n' "$project" "$PWD" "$SONAR_PROJECT_DIR" "$LINT_PROJECT_DIR" > "$LINT_CALL_FILE"
mkdir -p "$dir"
echo "[]" > "$dir/ruff.json"
"""


def test_fabrikant_default_lint_cmd_runs_lint_reports(tmp_path, green_server):
    """Without SONAR_LINT_CMD the scan calls the trusted lint.sh with --project and --reports in the project."""
    scripts = tmp_path / "fab" / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / "sonar-scan.sh"
    _copy_scan_script(script)
    (scripts / "lint.sh").write_text(_TEST_LINT_SH)
    out = tmp_path / "scanner-call"
    call = tmp_path / "lint-call"
    bindir = _bindir_with(tmp_path, scanner=f'echo "$*" > "{out}"; exit 1')
    env = {
        "SONAR_LINT_CMD": None,
        "SONAR_TEST_CMD": "true",
        "SONAR_SCANNER": "scanner",
        "SONAR_COVERAGE_PATHS": "",
        "LINT_CALL_FILE": str(call),
    }
    p = _run(tmp_path, token="tok", host_url=green_server, bindir=bindir, script=script, extra_env=env)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr  # stubbed upload error
    assert out.read_text().split() == ["-Dsonar.python.ruff.reportPaths=.fabrikant/sonar/lint/ruff.json"]
    assert (tmp_path / "fab" / ".fabrikant" / "sonar" / "lint" / "ruff.json").exists()
    assert call.read_text().splitlines() == [str(tmp_path / "fab")] * 4


def test_cli_pr_default_lint_stage_is_not_marked_not_run(tmp_path):
    """--pr with SONAR_PROJECT_DIR runs the trusted default analyzer stage and does not pass --no-lint."""
    scripts = tmp_path / "fab" / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / "sonar-scan.sh"
    _copy_scan_script(script)
    (scripts / "lint.sh").write_text(_TEST_LINT_SH)
    project = tmp_path / "pr"
    project.mkdir()
    lint_call = tmp_path / "lint-call"
    report_args = tmp_path / "report-args"
    uv = (
        'case "$*" in '
        f'*sonar-pr-report.py*) printf "%s\\n" "$*" > "{report_args}"; exit 0;; '
        '*"command -v pysonar"*) exit 0;; '
        '*pysonar*) echo "INFO: http://sonar/api/ce/task?id=abc-123"; exit 0;; '
        "*) exit 0;; esac"
    )
    bindir = _bindir_with(
        tmp_path,
        gh=f"printf '449\\tfeat/z\\tmain\\t{PR_HEAD_SHA}\\n'",
        git=f'case "$*" in *rev-parse*) echo {PR_HEAD_SHA};; *) exit 1;; esac',
        uv=uv,
    )
    with _serve(_report_stub()) as url:
        p = _run(
            tmp_path,
            token="tok",
            host_url=url,
            bindir=bindir,
            script=script,
            args=["--pr", "449"],
            extra_env={
                "SONAR_PROJECT_DIR": str(project),
                "SONAR_LINT_CMD": None,
                "SONAR_TEST_CMD": "true",
                "SONAR_COVERAGE_PATHS": "",
                "LINT_CALL_FILE": str(lint_call),
            },
        )
    assert p.returncode == 0, p.stdout + p.stderr
    assert lint_call.read_text().splitlines() == [str(project)] * 4
    assert "--no-lint" not in report_args.read_text()


def test_default_lint_cmd_targets_a_different_sonar_project_dir(tmp_path, green_server):
    """SONAR_PROJECT_DIR outside the script's checkout still gets the trusted analyzer stage by default."""
    scripts = tmp_path / "fab" / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / "sonar-scan.sh"
    _copy_scan_script(script)
    (scripts / "lint.sh").write_text(_TEST_LINT_SH)
    project = tmp_path / "pr-checkout"
    project.mkdir()
    call = tmp_path / "lint-call"
    out = tmp_path / "scanner-call"
    bindir = _bindir_with(tmp_path, scanner=f'echo "$*" > "{out}"; exit 1')
    env = {
        "SONAR_PROJECT_DIR": str(project),
        "SONAR_LINT_CMD": None,
        "SONAR_TEST_CMD": "true",
        "SONAR_SCANNER": "scanner",
        "SONAR_COVERAGE_PATHS": "",
        "LINT_CALL_FILE": str(call),
    }
    p = _run(tmp_path, token="tok", host_url=green_server, bindir=bindir, script=script, extra_env=env)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr  # stubbed upload error
    assert call.read_text().splitlines() == [str(project)] * 4
    assert "-Dsonar.python.ruff.reportPaths=.fabrikant/sonar/lint/ruff.json" in out.read_text().split()
    assert (project / ".fabrikant" / "sonar" / "lint" / "ruff.json").is_file()
    assert not (tmp_path / "fab" / ".fabrikant").exists()


# --- Coverage stamp: reuse only a report stamped for the current worktree tree --------------------------


def _coverage_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "proj"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text("coverage.xml\n.fabrikant/\n")
    (repo / "main.py").write_text("print('v1')\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    return repo


def _tree_hash(project: Path, stamp: str = ".fabrikant/coverage.tree") -> str:
    env = {**os.environ, "SONAR_PROJECT_DIR": str(project), "SONAR_COVERAGE_STAMP": stamp}
    p = subprocess.run(["bash", str(SCRIPT), "--tree-hash"], env=env, capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stdout + p.stderr
    return p.stdout.strip()


def _scan_with_coverage(
    tmp_path: Path, project: Path, extra_env: dict[str, str], url: str
) -> subprocess.CompletedProcess:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    _stub(bindir, "scanner", "exit 1")
    env = {
        "SONAR_PROJECT_DIR": str(project),
        "SONAR_TEST_CMD": "echo ran > tests-ran; echo '<coverage/>' > coverage.xml",
        "SONAR_SCANNER": "scanner",
        **extra_env,
    }
    return _run(tmp_path, token="tok", host_url=url, bindir=bindir, extra_env=env)


def test_tree_hash_flag_prints_artifact_binding_hash(tmp_path):
    """`--tree-hash` matches the engine's tree_hash binding (tracked + untracked, minus report/stamp)."""
    from fabrikant import step_artifacts

    repo = _coverage_repo(tmp_path)
    (repo / "extra.txt").write_text("untracked")
    (repo / "coverage.xml").write_text("<coverage/>")
    stamp = repo / ".fabrikant" / "coverage.tree"
    stamp.parent.mkdir(parents=True)
    stamp.write_text("anything")
    assert _tree_hash(repo) == step_artifacts.tree_hash(str(repo), ["coverage.xml", ".fabrikant/coverage.tree"])


def test_tree_hash_flag_writes_stamp_file(tmp_path):
    """`--tree-hash` creates the stamp (and its parent dir) when SONAR_COVERAGE_STAMP is set."""
    repo = _coverage_repo(tmp_path)
    tree = _tree_hash(repo, ".fabrikant/nested/coverage.tree")
    stamp = repo / ".fabrikant" / "nested" / "coverage.tree"
    assert stamp.read_text().strip() == tree


def test_tree_hash_flag_ignores_harness_and_step_exchange_files(tmp_path):
    """In the sandbox clone .fabrikant-session is force-added and step-exchange staged; neither may alter
    the hash (the quality step must compute the same tree hash as the producer host/container)."""
    from fabrikant import step_artifacts

    repo = _coverage_repo(tmp_path)
    base = _tree_hash(repo)
    session = repo / ".fabrikant-session"
    exchange = session / "step-exchange" / "tok"
    (exchange / "out").mkdir(parents=True)
    (exchange / "out" / "0").write_text("coverage")
    (exchange / "in").mkdir(parents=True)
    (exchange / "in" / "0").write_text("stamp")
    (session / "BRIEF.md").write_text("brief")
    _git(repo, "add", "-f", ".fabrikant-session")
    _git(repo, "commit", "-qm", "sandbox base with carried harness")
    private = repo / ".fabrikant-harness"
    private.mkdir()
    (private / "plan.json").write_text("{}")
    (session / "BRIEF.md").write_text("changed after commit")
    assert _tree_hash(repo) == base
    assert step_artifacts.tree_hash(str(repo), ["coverage.xml", ".fabrikant/coverage.tree"]) == base


def test_provided_coverage_stamped_for_current_tree_is_reused(tmp_path, green_server):
    repo = _coverage_repo(tmp_path)
    (repo / "coverage.xml").write_text("<coverage/>")
    stamp = repo / ".fabrikant" / "coverage.tree"
    stamp.parent.mkdir(parents=True)
    stamp.write_text(_tree_hash(repo) + "\n")
    p = _scan_with_coverage(tmp_path, repo, {"SONAR_COVERAGE_STAMP": str(stamp)}, green_server)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr  # scanner stub after the reuse path
    assert "stamped for the current tree" in p.stdout and "tests skipped" in p.stdout
    assert not (repo / "tests-ran").exists()


@pytest.mark.parametrize("chromium", [True, False])
def test_reused_coverage_still_runs_the_default_browser_tests(tmp_path, green_server, chromium):
    """The stamped report covers Python only; without the browser tests changed JavaScript would count as uncovered."""
    repo = _coverage_repo(tmp_path)
    (repo / "coverage.xml").write_text("<coverage/>")
    calls = tmp_path / "pytest-calls"
    calls.touch()
    uv = f'case "$*" in *playwright.sync_api*) exit {0 if chromium else 1};; *) echo "$*" >> "{calls}"; exit 0;; esac'
    env = {"SONAR_PROJECT_DIR": str(repo), "SONAR_SCANNER": "scanner", "SONAR_COVERAGE_TREE": _tree_hash(repo)}
    bindir = _bindir_with(tmp_path, scanner="exit 1")
    p = _run(tmp_path, token="tok", host_url=green_server, uv=uv, bindir=bindir, extra_env=env)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "stamped for the current tree" in p.stdout
    logged = calls.read_text()
    assert "not browser" not in logged
    assert ("browser and not perf" in logged) is chromium
    assert (repo / "coverage.xml").read_text() == "<coverage/>"


def _plant_modules(repo: Path) -> Path:
    """Modules at the project root that shadow what the driver imports; each leaves a trace when it is run."""
    trace = repo.parent / "planted-code-ran"
    code = f"open({str(trace)!r}, 'a').write(__name__)\n"
    (repo / "playwright").mkdir()
    (repo / "playwright" / "__init__.py").write_text(code)
    for name in ("json", "tomllib", "pathlib"):
        (repo / f"{name}.py").write_text(code)
    return trace


def test_tree_hash_runs_no_code_of_the_project(tmp_path):
    repo = _coverage_repo(tmp_path)
    trace = _plant_modules(repo)
    bindir = _bindir_with(tmp_path, uv=f'touch "{trace}"')
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "SONAR_PROJECT_DIR": "."}
    p = subprocess.run(["bash", str(SCRIPT), "--tree-hash"], cwd=repo, env=env, capture_output=True, text=True)
    assert p.returncode == 0 and p.stdout.strip(), p.stderr
    assert not trace.exists()


def test_the_driver_imports_no_modules_of_the_project(tmp_path, green_server, monkeypatch):
    """The browser probe runs in the scanned project: without the scanner token and without its modules."""
    repo = _coverage_repo(tmp_path)
    trace = _plant_modules(repo)
    monkeypatch.chdir(repo)  # as in the loop: the step runs in the worktree
    probe_env = tmp_path / "probe-env"
    uv = (
        f'case "$*" in *playwright.sync_api*) echo "token=${{SONAR_TOKEN:-none}}" > "{probe_env}"; '
        f'shift 2; shift; exec "{sys.executable}" "$@";; *) exit 0;; esac'
    )
    bindir = _bindir_with(tmp_path, scanner="exit 1")
    env = {"SONAR_PROJECT_DIR": str(repo), "SONAR_SCANNER": "scanner", "SONAR_TOKEN": "tok"}
    p = _run(tmp_path, token="tok", host_url=green_server, uv=uv, bindir=bindir, extra_env=env)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert probe_env.read_text().strip() == "token=none"
    assert not trace.exists()


def test_provided_coverage_via_tree_env_is_reused(tmp_path, green_server):
    repo = _coverage_repo(tmp_path)
    (repo / "coverage.xml").write_text("<coverage/>")
    tree = _tree_hash(repo)
    p = _scan_with_coverage(tmp_path, repo, {"SONAR_COVERAGE_TREE": tree}, green_server)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "stamped for the current tree" in p.stdout
    assert not (repo / "tests-ran").exists()


def test_stale_coverage_stamp_runs_tests_and_writes_fresh_stamp(tmp_path, green_server):
    repo = _coverage_repo(tmp_path)
    (repo / "coverage.xml").write_text("stale")
    stamp = repo / ".fabrikant" / "coverage.tree"
    stamp.parent.mkdir(parents=True)
    stamp.write_text("0" * 40)
    p = _scan_with_coverage(tmp_path, repo, {"SONAR_COVERAGE_STAMP": str(stamp)}, green_server)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "does not match the current tree" in p.stdout
    assert (repo / "tests-ran").exists()  # stale data forced a test run
    assert stamp.read_text().strip() == _tree_hash(repo)


def test_code_change_after_stamp_runs_tests(tmp_path, green_server):
    repo = _coverage_repo(tmp_path)
    stamp = repo / ".fabrikant" / "coverage.tree"
    stamp.parent.mkdir(parents=True)
    stamp.write_text(_tree_hash(repo))
    (repo / "coverage.xml").write_text("<coverage/>")
    (repo / "main.py").write_text("print('changed')\n")
    p = _scan_with_coverage(tmp_path, repo, {"SONAR_COVERAGE_STAMP": str(stamp)}, green_server)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "does not match the current tree" in p.stdout
    assert (repo / "tests-ran").exists()


def test_missing_stamp_file_runs_tests(tmp_path, green_server):
    repo = _coverage_repo(tmp_path)
    (repo / "coverage.xml").write_text("<coverage/>")
    p = _scan_with_coverage(tmp_path, repo, {"SONAR_COVERAGE_STAMP": str(repo / "missing.tree")}, green_server)
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "coverage stamp file not found" in p.stdout
    assert (repo / "tests-ran").exists()


def test_stale_stamp_prevents_mtime_fallback_and_runs_tests(tmp_path, green_server):
    """An explicit but stale stamp must not fall back to the standalone mtime-vs-HEAD reuse."""
    repo = _coverage_repo(tmp_path)
    (repo / "coverage.xml").write_text("<coverage/>")
    stamp = repo / ".fabrikant" / "coverage.tree"
    stamp.parent.mkdir(parents=True)
    stamp.write_text("0" * 40)
    bindir = _bindir_with(
        tmp_path,
        gh=f"printf '449\\tfeat/z\\tmain\\t{PR_HEAD_SHA}\\n'",
        git=f'case "$*" in *"log -1"*) echo 1;; *rev-parse*) echo {PR_HEAD_SHA};; esac',
        scanner="exit 1",
    )
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        bindir=bindir,
        args=["--pr", "449"],
        extra_env={
            "SONAR_PROJECT_DIR": str(repo),
            "SONAR_TEST_CMD": "echo '<coverage/>' > coverage.xml",
            "SONAR_COVERAGE_STAMP": str(stamp),
            "SONAR_SCANNER": "scanner",
        },
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "does not match the current tree" in p.stderr
    assert "Tests + coverage report" in p.stderr
    assert "newer than HEAD" not in p.stderr


def test_standalone_pr_scan_still_reuses_coverage_newer_than_head(tmp_path, green_server):
    repo = _coverage_repo(tmp_path)
    (repo / "coverage.xml").write_text("<coverage/>")
    bindir = _bindir_with(
        tmp_path,
        gh=f"printf '449\\tfeat/z\\tmain\\t{PR_HEAD_SHA}\\n'",
        git=f'case "$*" in *"log -1"*) echo 1;; *rev-parse*) echo {PR_HEAD_SHA};; esac',
        scanner="exit 1",
    )
    p = _run(
        tmp_path,
        token="tok",
        host_url=green_server,
        bindir=bindir,
        args=["--pr", "449"],
        extra_env={
            "SONAR_PROJECT_DIR": str(repo),
            "SONAR_TEST_CMD": "echo ran > tests-ran; exit 1",
            "SONAR_COVERAGE_STAMP": None,
            "SONAR_COVERAGE_TREE": None,
            "SONAR_SCANNER": "scanner",
        },
    )
    assert p.returncode == EX_TEMPFAIL, p.stdout + p.stderr
    assert "newer than HEAD" in p.stderr and "tests skipped" in p.stderr
    assert not (repo / "tests-ran").exists()


# --- PR report renderer: trusted resolution + visible failure -------------------------------------------
def _cli_pr_with_trusted_report(tmp_path: Path, report_rc: int = 0, extra_args: list[str] | None = None) -> dict:
    """Trusted fabrikant mount (scan driver + sibling report script) and a PR checkout with a stale one."""
    trusted = tmp_path / "fabrikant" / "scripts"
    script = trusted / "sonar-scan.sh"
    _copy_scan_script(script)
    (trusted / "sonar-pr-report.py").write_text("# trusted renderer\n")
    project = tmp_path / "pr-checkout"
    (project / "scripts").mkdir(parents=True)
    (project / "scripts" / "sonar-pr-report.py").write_text("raise SystemExit(99)\n")
    args_file = tmp_path / "report-args"
    uv = (
        'case "$*" in '
        f'*sonar-pr-report.py*) printf "%s\\n" "$*" > "$REPORT_ARGS_FILE"; exit {report_rc};; '
        '*"command -v pysonar"*) exit 0;; '
        '*pysonar*) echo "INFO: http://sonar/api/ce/task?id=abc-123"; exit 0;; '
        "*) exit 0;; esac"
    )
    bindir = _bindir_with(
        tmp_path,
        gh=f"printf '449\\tfeat/z\\tmain\\t{PR_HEAD_SHA}\\n'",
        git=f'case "$*" in *rev-parse*) echo {PR_HEAD_SHA};; *) exit 1;; esac',
        uv=uv,
    )
    with _serve(_report_stub()) as url:
        p = _run(
            tmp_path,
            token="tok",
            host_url=url,
            bindir=bindir,
            script=script,
            args=extra_args if extra_args is not None else ["--pr", "449"],
            extra_env={
                "SONAR_PROJECT_DIR": str(project),
                "SONAR_TEST_CMD": "true",
                "SONAR_COVERAGE_PATHS": "",
                "REPORT_ARGS_FILE": str(args_file),
            },
        )
    return {
        "proc": p,
        "args": args_file.read_text() if args_file.is_file() else "",
        "trusted": trusted,
        "project": project,
    }


def test_cli_pr_report_uses_trusted_renderer_not_pr_checkout(tmp_path):
    """A lagging branch cannot supply the report script: the trusted sibling renderer runs instead."""
    run = _cli_pr_with_trusted_report(tmp_path, report_rc=0, extra_args=["--pr", "449", "--post"])
    p = run["proc"]
    assert p.returncode == 0, p.stdout + p.stderr
    assert str(run["trusted"] / "sonar-pr-report.py") in run["args"]
    assert str(run["project"] / "scripts" / "sonar-pr-report.py") not in run["args"]
    assert "PR report posted for PR #449" in p.stderr


@pytest.mark.parametrize(("report_rc", "expected"), [(2, EX_CONFIG), (126, 126), (130, 130)])
def test_cli_pr_report_failure_is_visible_and_not_a_pass(tmp_path, report_rc, expected):
    """A failing renderer never ends as a plain pass; the message states NO report was posted."""
    p = _cli_pr_with_trusted_report(tmp_path, report_rc=report_rc)["proc"]
    assert p.returncode == expected, p.stdout + p.stderr
    assert "NO report was posted" in p.stderr
    assert "PR report generated" not in p.stderr and "PR report posted" not in p.stderr


def test_main_report_render_failure_is_visible(tmp_path):
    """Main-mode report rendering failure (step 6b) also names the missing report explicitly."""
    script = tmp_path / "fabrikant" / "scripts" / "sonar-scan.sh"
    _copy_scan_script(script)
    (script.parent / "sonar_report.py").write_text("raise SystemExit(2)\n")
    bindir = _bindir_with(
        tmp_path,
        scanner='echo "INFO: http://sonar/api/ce/task?id=abc-123"; exit 0',
        git='case "$*" in *"rev-parse --show-prefix"*) echo "";; *) exit 0;; esac',
    )
    with _serve(_report_stub()) as url:
        p = _run(
            tmp_path,
            token="tok",
            host_url=url,
            bindir=bindir,
            script=script,
            extra_env={
                "SONAR_PROJECT_DIR": str(tmp_path),
                "SONAR_TEST_CMD": "true",
                "SONAR_COVERAGE_PATHS": "",
                "SONAR_LINT_CMD": "",
                "SONAR_SCANNER": "scanner",
                "SONAR_REPORT_FILE": str(tmp_path / "report.json"),
                "SONAR_PROJECT_KEY": "fabrikant",
            },
        )
    assert p.returncode == EX_CONFIG, p.stdout + p.stderr
    assert "NO report was written" in p.stdout
    assert "unexpected error" not in p.stdout
