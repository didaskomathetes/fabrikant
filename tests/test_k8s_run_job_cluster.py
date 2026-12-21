"""End-to-end runs as run Jobs on a real cluster (ADR 0075 stage 3, #647).

The fabrikant chart installed by the CI ``kubernetes`` job (``scripts/kind-cluster.sh app``) runs the server
and dispatcher in the release namespace with the Kubernetes sandbox runtime on; the dispatcher starts each run
as a run Job in that namespace and its execution pods in the step namespace. The stand-ins are the stub
sandbox image (agent CLIs), gate-free develop loops (no GitHub calls), gate-scenario loops carrying a static
approval (``approval: true``) shell gate or a ``human_gate`` step, and an in-cluster fake GitLab serving the
human gate's critical ADR diff. The runs are started through the server's HTTP API: a normal run must end
as a terminal ``pass`` run record while its run Job exists in the cluster, deleting the server Pod mid-run
must leave the run Job running and the run still ends ``pass`` (#858), deleting a running run's Job must
book its run record as ``interrupted``, canceling a running run must book it ``canceled`` while removing its
run Job and pods from the cluster, and the static approval (``approval: true``) and ``human_gate`` gate
scenarios must pause at the gate and resume in a new run Job after a human operator approves them.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import IO, TypeVar, cast

import pytest
from conftest import K8S_CONTEXT_ENV, K8S_IMAGE_ENV, K8S_NAMESPACE_ENV, K8S_REQUIRED_ENV

from fabrikant import auth
from fabrikant.k8s import manifests
from fabrikant.k8s.job_launcher import job_ended
from fabrikant.k8s.request import run_label
from fabrikant.runmodel import TERMINAL_RUN_STATUSES, FailureKind

APP_NAMESPACE_ENV = "FABRIKANT_TEST_K8S_APP_NAMESPACE"
APP_RELEASE_ENV = "FABRIKANT_TEST_K8S_APP_RELEASE"
APP_TOKEN_ENV = "FABRIKANT_TEST_K8S_APP_TOKEN"
PROJECT = "develop-job"
SERVER_KILL_PROJECT = "develop-server-kill"
KILL_PROJECT = "develop-kill"
CANCEL_PROJECT = "develop-cancel"
APPROVAL_PROJECT = "approval-gate"
HUMAN_GATE_PROJECT = "human-gate"
APPROVAL_OPERATOR = "approval-operator"
APPROVAL_PASSWORD = "approval-operator-pass"
HUMAN_GATE_OPERATOR = "human-gate-operator"
HUMAN_GATE_PASSWORD = "human-gate-operator-pass"
FAKE_GITLAB_SERVICE = "human-gate-gitlab"
GITLAB_TEST_TOKEN = "e2e-gitlab-token"  # nosec B105 # test credential, not a secret
ANSWER = "answer = 42"
# Keeps the killed/canceled run in its last step long enough to observe and act while the run record is running.
KILL_SLEEP_SECONDS = 120
TERMINAL = {status.value for status in TERMINAL_RUN_STATUSES}
SERVER_PORT = 8321
DATA_MOUNT_PATH = "/data"
HEALTH_DEADLINE_SECONDS = 30
HEALTH_POLL_INTERVAL_SECONDS = 0.25
RUN_DEADLINE_SECONDS = 180
RUN_POLL_INTERVAL_SECONDS = 0.2
HTTP_RETRY_ATTEMPTS = 6
HTTP_RETRY_BACKOFF_SECONDS = 2.0
TUNNEL_RESTART_ATTEMPTS = 5
T = TypeVar("T")


def _kubectl(
    *args: str, namespace: str = "", input_text: str | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    cmd = ["kubectl"]
    context = os.environ.get(K8S_CONTEXT_ENV, "").strip()
    if context:
        cmd += ["--context", context]
    if namespace:
        cmd += ["-n", namespace]
    cmd += list(args)
    return subprocess.run(
        cmd,
        input=input_text,
        text=True,
        capture_output=True,
        check=check,
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _is_connection_refused(exc: BaseException) -> bool:
    """Whether ``exc`` is a connection-refused failure (directly or wrapped in ``URLError``)."""
    if isinstance(exc, ConnectionRefusedError):
        return True
    return isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, ConnectionRefusedError)


def _origin(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _retry_transient_http(
    operation: Callable[[], T],
    recover: Callable[[BaseException], None] | None = None,
) -> T:
    """Run an HTTP operation with bounded retries on transient connection drops.

    A dropped ``kubectl port-forward`` surfaces as ``http.client.RemoteDisconnected``,
    ``ConnectionError`` or another connection ``OSError``; a drop mid-body surfaces as
    ``http.client.IncompleteRead``. Retry those up to ``HTTP_RETRY_ATTEMPTS`` total attempts
    with a short fixed backoff; when the budget is exhausted, re-raise the last error unchanged
    so a genuine outage still fails the test. ``recover`` is called before each retry so a
    connection-refused failure can re-establish a dead port-forward tunnel. Truncated JSON
    bodies (``json.JSONDecodeError``) are not retried, by design: a parse failure is a content
    problem, not a connection drop.
    """
    for attempt in range(HTTP_RETRY_ATTEMPTS):
        try:
            return operation()
        except (OSError, http.client.IncompleteRead) as exc:
            if recover is not None:
                recover(exc)
            if attempt == HTTP_RETRY_ATTEMPTS - 1:
                raise
            time.sleep(HTTP_RETRY_BACKOFF_SECONDS)
    raise AssertionError("unreachable")  # pragma: no cover


class _PortForward:
    """A restartable ``kubectl port-forward`` tunnel to the server Service."""

    def __init__(self, namespace: str, fullname: str) -> None:
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        cmd = ["kubectl"]
        context = os.environ.get(K8S_CONTEXT_ENV, "").strip()
        if context:
            cmd += ["--context", context]
        cmd += ["-n", namespace, "port-forward", f"svc/{fullname}", f"{self.port}:{SERVER_PORT}"]
        self.command = cmd
        self.process: subprocess.Popen[str] | None = None
        self._stderr_file: IO[str] | None = None
        self.failure_detail = ""

    def _close_stderr(self) -> None:
        if self._stderr_file is not None:
            self._stderr_file.close()
            self._stderr_file = None

    def _stderr_tail(self, max_lines: int = 5) -> str:
        if self._stderr_file is None:
            return ""
        self._stderr_file.flush()
        self._stderr_file.seek(0)
        lines = [line.strip() for line in self._stderr_file.read().splitlines() if line.strip()]
        return " | ".join(lines[-max_lines:])

    def _failure_message(self, reason: str) -> str:
        tail = self._stderr_tail()
        return f"{reason}: {tail}" if tail else reason

    def start(self) -> bool:
        """Spawn kubectl and wait (bounded by ``HEALTH_DEADLINE_SECONDS``) for ``/api/health``.

        kubectl's stderr goes to a temporary file so an early exit (for example a same-port rebind
        failure) reports the actual error instead of an unexplained dead tunnel.
        """
        self._close_stderr()
        # Kept open on the instance until the process exits; stop()/start() close it.
        self._stderr_file = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")  # noqa: SIM115
        self.process = subprocess.Popen(
            self.command,
            stdout=subprocess.DEVNULL,
            stderr=self._stderr_file,
            text=True,
        )
        deadline = time.monotonic() + HEALTH_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                self.failure_detail = self._failure_message(
                    f"kubectl port-forward exited with code {self.process.returncode}"
                )
                return False
            try:
                with urllib.request.urlopen(f"{self.base}/api/health", timeout=10) as resp:
                    if resp.status == 200:
                        self.failure_detail = ""
                        return True
            except OSError:
                pass
            time.sleep(HEALTH_POLL_INTERVAL_SECONDS)
        self.failure_detail = self._failure_message(
            f"kubectl port-forward did not answer /api/health within {HEALTH_DEADLINE_SECONDS}s"
        )
        return False

    def is_alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def stop(self) -> None:
        if self.process is None:
            self._close_stderr()
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
        self.process = None
        self._close_stderr()

    def ensure_alive(self) -> None:
        """Restart the tunnel if its kubectl process has exited."""
        if not self.is_alive():
            self.restart()

    def restart(self) -> None:
        """Restart kubectl on the same free port, bounded by ``TUNNEL_RESTART_ATTEMPTS``."""
        failures: list[str] = []
        for attempt in range(TUNNEL_RESTART_ATTEMPTS):
            self.stop()
            if self.start():
                return
            failures.append(self.failure_detail)
            if attempt < TUNNEL_RESTART_ATTEMPTS - 1:
                time.sleep(HTTP_RETRY_BACKOFF_SECONDS)
        self.stop()
        detail = f"; last failure: {failures[-1]}" if failures and failures[-1] else ""
        pytest.fail(
            "kubectl port-forward to the fabrikant server could not be re-established after "
            f"{TUNNEL_RESTART_ATTEMPTS} attempts{detail}"
        )


_ACTIVE_FORWARDS: dict[str, _PortForward] = {}


def _http_response(
    url: str,
    method: str = "GET",
    body: dict | None = None,
    token: str = "",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict, dict[str, str]]:
    forward = _ACTIVE_FORWARDS.get(_origin(url))
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {token}"} if token else {}),
            **(headers or {}),
        },
    )

    def send() -> tuple[int, dict, dict[str, str]]:
        if forward is not None:
            forward.ensure_alive()
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode()
                return resp.status, json.loads(raw) if raw else {}, {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            return e.code, json.loads(raw) if raw else {}, {k.lower(): v for k, v in e.headers.items()}

    def recover(exc: BaseException) -> None:
        if forward is not None and _is_connection_refused(exc):
            forward.restart()

    return _retry_transient_http(send, recover)


def _http(
    url: str,
    method: str = "GET",
    body: dict | None = None,
    token: str = "",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    status, payload, _ = _http_response(url, method, body, token, headers)
    return status, payload


def _project_spec(name: str, steps: list[dict], *, extra: dict | None = None) -> dict:
    return {
        "name": name,
        "root": f"{DATA_MOUNT_PATH}/repos/{name}",
        "repo": {"branch": "main"},
        **(extra or {}),
        "loops": {"develop": {"steps": steps}},
    }


def _project_setup_script(name: str, spec: dict) -> str:
    return f"""set -eu
rm -rf {DATA_MOUNT_PATH}/repos/{name} {DATA_MOUNT_PATH}/repos/{name}-origin.git {DATA_MOUNT_PATH}/projects/{name}.fabrikant.yaml
mkdir -p {DATA_MOUNT_PATH}/projects {DATA_MOUNT_PATH}/repos
git init -q --bare -b main {DATA_MOUNT_PATH}/repos/{name}-origin.git
mkdir -p {DATA_MOUNT_PATH}/repos/{name}
cd {DATA_MOUNT_PATH}/repos/{name}
git init -q -b main
git config user.name t
git config user.email t@t
git config commit.gpgsign false
git remote add origin {DATA_MOUNT_PATH}/repos/{name}-origin.git
cat > README.md <<'EOF'
readme
EOF
cat > app.py <<'EOF'
answer = 0
EOF
cat > {DATA_MOUNT_PATH}/projects/builder.md <<'EOF'
You are the developer. Make the answer right.
EOF
cat > {DATA_MOUNT_PATH}/projects/{name}.fabrikant.yaml <<'EOF'
{json.dumps(spec)}
EOF
git add -A
git commit -q -m init
git push -q origin HEAD:main
"""


def _project_script(name: str = PROJECT, *, hold_seconds: int = 0) -> str:
    sleep = hold_seconds or 2
    test_cmd = f'test "$(cat app.py)" = "{ANSWER}" && sleep {sleep} && echo test-ok'
    spec = _project_spec(
        name,
        [
            {"name": "prepare", "type": "git", "branch": "fabrikant/auto/42", "base": "main"},
            {
                "name": "changes",
                "type": "agent",
                "backend": "claude_code",
                "model": "builder-model",
                "prompt_file": "builder.md",
            },
            {
                "name": "lint",
                "type": "shell",
                "cmd": f"grep -q '{ANSWER}' app.py && echo lint-ok",
                "sandboxed": True,
                "timeout": 300,
            },
            {
                "name": "test",
                "type": "shell",
                "cmd": test_cmd,
                "sandboxed": True,
                "timeout": 300,
            },
        ],
    )
    return _project_setup_script(name, spec)


# Gate scenarios. The CI e2e runs the server in-cluster as a CI-harness simplification; ADR 0075's
# acceptance criterion (server outside the cluster) is tracked for the maintainer's decision (issue
# #654 / ADR 0075 amendment). The gate semantics under test — pause at the gate, approval starts a
# resume Job — are placement-independent.
def _approval_spec(name: str = APPROVAL_PROJECT) -> dict:
    return _project_spec(
        name,
        [
            {"name": "prepare", "type": "git", "branch": "fabrikant/auto/42", "base": "main"},
            {
                "name": "work",
                "type": "shell",
                "cmd": f"mkdir -p docs/adr && printf '# ADR 0010\\n' > docs/adr/0010-x.md && printf '{ANSWER}\\n' > app.py",
                "timeout": 300,
            },
            {"name": "gate", "type": "shell", "approval": True, "cmd": "echo gate-ok", "timeout": 300},
            {
                "name": "finish",
                "type": "shell",
                "cmd": (
                    f'test "$(cat app.py)" = "{ANSWER}" && '
                    'test "$(cat docs/adr/0010-x.md)" = "# ADR 0010" && echo finish-ok'
                ),
                "timeout": 300,
            },
        ],
    )


def _human_gate_spec(gitlab_url: str, name: str = HUMAN_GATE_PROJECT) -> dict:
    return _project_spec(
        name,
        [
            {"name": "prepare", "type": "git", "branch": "fabrikant/auto/42", "base": "main"},
            {
                "name": "work",
                "type": "shell",
                "cmd": f"mkdir -p docs/adr && printf '# ADR 0010\\n' > docs/adr/0010-x.md && printf '{ANSWER}\\n' > app.py",
                "timeout": 300,
            },
            {
                "name": "gate",
                "type": "human_gate",
                "repo": "o/r",
                "pr": "7",
                "llm": False,
                "adr_paths": ["docs/adr"],
            },
            {
                "name": "finish",
                "type": "shell",
                "cmd": (
                    f'test "$(cat app.py)" = "{ANSWER}" && '
                    'test "$(cat docs/adr/0010-x.md)" = "# ADR 0010" && echo finish-ok'
                ),
                "timeout": 300,
            },
        ],
        extra={"hosting": "gitlab", "gitlab_base_url": gitlab_url},
    )


def _fullname(release: str) -> str:
    # Mirrors the default nameOverride/fullnameOverride case of `fabrikant.fullname`
    # (deploy/helm/fabrikant/templates/_helpers.tpl); keep the two in sync.
    return release if "fabrikant" in release else f"{release}-fabrikant"


@pytest.mark.parametrize(
    ("release", "expected"),
    [("fabrikant", "fabrikant"), ("ops", "ops-fabrikant"), ("ops-fabrikant", "ops-fabrikant")],
)
def test_fullname_mirrors_the_chart_release_naming(release: str, expected: str):
    assert _fullname(release) == expected


def _clear_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (APP_NAMESPACE_ENV, APP_RELEASE_ENV, APP_TOKEN_ENV, K8S_REQUIRED_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(K8S_NAMESPACE_ENV, "fabrikant-test")
    monkeypatch.setenv(K8S_IMAGE_ENV, "fabrikant-sandbox-stub:ci")


def _app_target() -> tuple[str, str, str, str]:
    """The configured server target (namespace, release, token, fullname), or skip/fail when unconfigured."""
    namespace = os.environ.get(APP_NAMESPACE_ENV, "").strip()
    release = os.environ.get(APP_RELEASE_ENV, "").strip()
    token = os.environ.get(APP_TOKEN_ENV, "").strip()
    required = os.environ.get(K8S_REQUIRED_ENV)
    missing = [
        name
        for name, value in ((APP_NAMESPACE_ENV, namespace), (APP_RELEASE_ENV, release), (APP_TOKEN_ENV, token))
        if not value
    ]
    if missing or not os.environ.get(K8S_NAMESPACE_ENV) or not os.environ.get(K8S_IMAGE_ENV):
        message = f"Kubernetes run Job scenario is not configured: {', '.join(missing) or 'FABRIKANT_TEST_K8S_*'}"
        if required:
            pytest.fail(message)
        pytest.skip(message)
    assert namespace and release and token  # narrowed above
    step_namespace = os.environ.get(K8S_NAMESPACE_ENV, "").strip()
    assert step_namespace and step_namespace != namespace, (
        f"the server and run Jobs ({namespace}) must sit outside the step namespace ({step_namespace})"
    )
    fullname = _fullname(release)
    deployments = _kubectl("get", "deployments", "-o", "name", namespace=namespace).stdout.split()
    assert f"deployment.apps/{fullname}" in deployments, f"server Deployment missing: {deployments}"
    assert f"deployment.apps/{fullname}-dispatcher" in deployments, f"dispatcher Deployment missing: {deployments}"
    return namespace, release, token, fullname


def _exec_server(namespace: str, fullname: str, script: str) -> None:
    result = _kubectl(
        "exec", "-i", f"deploy/{fullname}", "--", "sh", "-eu", "-s", namespace=namespace, input_text=script, check=False
    )
    assert result.returncode == 0, result.stderr


def _start_project(namespace: str, fullname: str, script: str) -> None:
    _exec_server(namespace, fullname, script)


def _write_gitlab_token(namespace: str, fullname: str, token: str) -> None:
    _exec_server(
        namespace,
        fullname,
        f"set -eu\numask 077\nmkdir -p {DATA_MOUNT_PATH}/.config/gitlab\n"
        f"printf '%s\\n' {json.dumps(token)} > {DATA_MOUNT_PATH}/.config/gitlab/token\n",
    )


def _create_operator(namespace: str, fullname: str, user: str, password: str) -> None:
    """Create a local operator in the server pod; serialize the CLI's users.json write across test workers."""
    quoted_user = json.dumps(user)
    quoted_password = json.dumps(password)
    lock = f"{DATA_MOUNT_PATH}/state/fabrikant-test-user.lock"
    _exec_server(
        namespace,
        fullname,
        f"""set -eu
mkdir -p {DATA_MOUNT_PATH}/state
lock={lock}
waited=0
until mkdir "$lock" 2>/dev/null; do
  waited=$((waited + 1))
  if [ "$waited" -ge 600 ]; then
    echo "timed out waiting for the user store lock" >&2
    exit 1
  fi
  sleep 0.1
done
trap 'rmdir "$lock" 2>/dev/null || true' 0 1 2 15
if ! printf '%s\\n' {quoted_password} | fabrikant user add {quoted_user} operator --password-stdin; then
  printf '%s\\n' {quoted_password} | fabrikant user passwd {quoted_user} --password-stdin
fi
""",
    )


def _fake_gitlab_script() -> str:
    return f"""\
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

TOKEN = {GITLAB_TEST_TOKEN!r}
DIFF = {{
    "diffs": [
        {{
            "old_path": "docs/adr/0010-x.md",
            "new_path": "docs/adr/0010-x.md",
            "new_file": True,
            "diff": "@@ -0,0 +1 @@\\n+# ADR 0010\\n",
        }}
    ]
}}


class Handler(BaseHTTPRequestHandler):
    def _send(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/health":
            self._send(200, {{"ok": True}})
            return
        if self.headers.get("PRIVATE-TOKEN", "") != TOKEN:
            self._send(401, {{"message": "401 Unauthorized"}})
            return
        if path == "/api/v4/version":
            self._send(200, {{"version": "17.0.0", "enterprise": False}})
        elif path == "/api/v4/projects/o%2Fr/merge_requests/7/versions":
            self._send(200, [{{"id": 1}}])
        elif path == "/api/v4/projects/o%2Fr/merge_request_diffs/1":
            self._send(200, DIFF)
        else:
            self._send(404, {{"message": "404 Not Found"}})

    def log_message(self, *args):
        return


ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
"""


def _manifest_list(items: list[dict]) -> dict:
    """Wrap Kubernetes objects in a ``v1/List`` so ``kubectl apply -f -`` accepts the JSON stream."""
    return {"apiVersion": "v1", "kind": "List", "items": items}


def _fake_gitlab_manifest(image: str, image_pull_policy: str = "") -> list[dict]:
    container: dict = {
        "name": "gitlab",
        "image": image,
        "command": ["python", "-B", "-c", _fake_gitlab_script()],
        "ports": [{"name": "http", "containerPort": 8080}],
        "readinessProbe": {
            "httpGet": {"path": "/health", "port": 8080},
            "initialDelaySeconds": 1,
            "periodSeconds": 2,
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
    }
    if image_pull_policy:
        container["imagePullPolicy"] = image_pull_policy
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": FAKE_GITLAB_SERVICE, "labels": {"app": FAKE_GITLAB_SERVICE}},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": FAKE_GITLAB_SERVICE}},
            "template": {
                "metadata": {"labels": {"app": FAKE_GITLAB_SERVICE}},
                "spec": {
                    "automountServiceAccountToken": False,
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 10001,
                        "runAsGroup": 10001,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [container],
                },
            },
        },
    }
    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": FAKE_GITLAB_SERVICE},
        "spec": {
            "selector": {"app": FAKE_GITLAB_SERVICE},
            "ports": [{"name": "http", "port": 8080, "targetPort": 8080, "protocol": "TCP"}],
        },
    }
    return [deployment, service]


def _wait_deployment_available(namespace: str, name: str) -> None:
    deadline = time.monotonic() + HEALTH_DEADLINE_SECONDS
    last = ""
    while time.monotonic() < deadline:
        result = _kubectl("get", "deployment", name, "-o", "json", namespace=namespace, check=False)
        if result.returncode == 0:
            payload = json.loads(result.stdout or "{}")
            conditions = (payload.get("status") or {}).get("conditions") or []
            if any(c.get("type") == "Available" and c.get("status") == "True" for c in conditions):
                return
            last = result.stdout
        else:
            last = result.stderr
        time.sleep(HEALTH_POLL_INTERVAL_SECONDS)
    pytest.fail(f"deployment {name} did not become available in namespace {namespace}: {last}")


@contextmanager
def _fake_gitlab(namespace: str, fullname: str) -> Iterator[str]:
    """Temporary restricted fake GitLab API in the release namespace; yields its API base URL."""
    server = json.loads(_kubectl("get", "deployment", fullname, "-o", "json", namespace=namespace).stdout)
    containers = server["spec"]["template"]["spec"]["containers"]
    container = next((c for c in containers if c.get("name") == "server"), containers[0])
    manifest = _fake_gitlab_manifest(str(container["image"]), str(container.get("imagePullPolicy") or ""))
    _kubectl("apply", "-f", "-", namespace=namespace, input_text=json.dumps(_manifest_list(manifest)))
    try:
        _wait_deployment_available(namespace, FAKE_GITLAB_SERVICE)
        yield f"http://{FAKE_GITLAB_SERVICE}.{namespace}.svc:8080/api/v4"
    finally:
        _kubectl(
            "delete",
            "deployment,service",
            FAKE_GITLAB_SERVICE,
            "--ignore-not-found",
            namespace=namespace,
            check=False,
        )


@contextmanager
def _server_forward(namespace: str, fullname: str) -> Iterator[str]:
    """Port-forward the server Service and yield its base URL once /api/health answers.

    The tunnel is registered by origin so ``_http_response`` can restart kubectl on the same free
    port if the process exits mid-test instead of failing every later request with connection refused.
    """
    forward = _PortForward(namespace, fullname)
    if not forward.start():
        detail = f": {forward.failure_detail}" if forward.failure_detail else ""
        forward.stop()
        pytest.fail(f"manager API did not become reachable through port-forward{detail}")
    _ACTIVE_FORWARDS[forward.base] = forward
    try:
        yield forward.base
    finally:
        _ACTIVE_FORWARDS.pop(forward.base, None)
        forward.stop()


def _start_run(base: str, token: str, project: str) -> str:
    status, started = _http(f"{base}/api/runs", "POST", {"project": project, "loop": "develop"}, token=token)
    assert status in (200, 202), started
    return str(started["run_id"])


def _read_record(base: str, token: str, project: str, run_id: str) -> dict:
    try:
        status, record = _http(f"{base}/api/run/{run_id}?project={project}", token=token)
    except (ConnectionRefusedError, urllib.error.URLError) as exc:
        if _is_connection_refused(exc):
            return {}
        raise
    assert status == 200, record
    return record


def _login(base: str, user: str, password: str) -> tuple[str, str]:
    status, payload, headers = _http_response(f"{base}/api/login", "POST", {"user": user, "password": password})
    assert status == 200, (status, payload)
    csrf = str(payload.get("csrf") or "")
    assert csrf, payload
    cookie = headers.get("set-cookie", "").split(";", 1)[0].strip()
    assert cookie.startswith(f"{auth.COOKIE_NAME}="), headers
    return cookie, csrf


def _approve(base: str, project: str, run_id: str, cookie: str, csrf: str) -> None:
    status, payload, _ = _http_response(
        f"{base}/api/approve",
        "POST",
        {"project": project, "run_id": run_id},
        headers={"Cookie": cookie, auth.CSRF_HEADER: csrf},
    )
    assert status == 200, (status, payload)
    assert payload.get("ok") is True, payload
    assert payload.get("resumed") is True, payload


def test_run_job_scenario_skips_when_not_configured(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    with pytest.raises(pytest.skip.Exception):
        test_develop_run_passes_as_a_run_job()


def test_run_job_scenario_fails_when_required_but_not_configured(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    monkeypatch.setenv(K8S_REQUIRED_ENV, "1")
    with pytest.raises(pytest.fail.Exception, match="not configured"):
        test_develop_run_passes_as_a_run_job()


def test_run_job_scenario_refuses_the_step_namespace_as_run_namespace(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    monkeypatch.setenv(APP_NAMESPACE_ENV, "fabrikant-test")
    monkeypatch.setenv(APP_RELEASE_ENV, "fabrikant")
    monkeypatch.setenv(APP_TOKEN_ENV, "e2e-token")
    with pytest.raises(AssertionError, match="must sit outside the step namespace"):
        test_develop_run_passes_as_a_run_job()


def _cancel_run(base: str, token: str, project: str, run_id: str) -> dict:
    status, body = _http(
        f"{base}/api/run/{run_id}/cancel",
        "POST",
        {"project": project, "note": "e2e cancel"},
        token=token,
    )
    assert status == 200, body
    assert body.get("cancel_requested") is True, body
    return body


def test_server_pod_scenario_skips_when_not_configured(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    with pytest.raises(pytest.skip.Exception):
        test_deleting_the_server_pod_does_not_stop_the_run()


def test_kill_run_job_scenario_skips_when_not_configured(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    with pytest.raises(pytest.skip.Exception):
        test_deleting_the_run_job_books_the_run_interrupted()


def test_cancel_run_job_scenario_skips_when_not_configured(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    with pytest.raises(pytest.skip.Exception):
        test_cancel_books_canceled_and_removes_the_run_job_and_its_pods()


def test_gate_run_job_scenarios_skip_when_not_configured(monkeypatch: pytest.MonkeyPatch):
    _clear_app_env(monkeypatch)
    with pytest.raises(pytest.skip.Exception):
        test_approval_gate_pauses_and_resumes_as_a_run_job()
    with pytest.raises(pytest.skip.Exception):
        test_human_gate_pauses_and_resumes_as_a_run_job()


def test_gate_scenario_specs_use_static_approval_and_human_gate_steps():
    approval = _approval_spec()
    approval_steps = approval["loops"]["develop"]["steps"]
    assert [s["name"] for s in approval_steps] == ["prepare", "work", "gate", "finish"]
    assert approval_steps[0] == {"name": "prepare", "type": "git", "branch": "fabrikant/auto/42", "base": "main"}
    assert approval_steps[2]["type"] == "shell"
    assert approval_steps[2]["approval"] is True

    gitlab_url = "http://gitlab.example.svc:8080/api/v4"
    human = _human_gate_spec(gitlab_url)
    assert human["hosting"] == "gitlab"
    assert human["gitlab_base_url"] == gitlab_url
    human_steps = human["loops"]["develop"]["steps"]
    assert [s["name"] for s in human_steps] == ["prepare", "work", "gate", "finish"]
    gate = human_steps[2]
    assert gate["type"] == "human_gate"
    assert gate["repo"] == "o/r"
    assert gate["pr"] == "7"
    assert gate["llm"] is False
    assert gate["adr_paths"] == ["docs/adr"]


def test_fake_gitlab_manifest_is_restricted_and_uses_the_server_image():
    compile(_fake_gitlab_script(), "<fake-gitlab>", "exec")
    deployment, service = _fake_gitlab_manifest("fabrikant:dev", "IfNotPresent")
    pod = deployment["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": 10001,
        "runAsGroup": 10001,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    container = pod["containers"][0]
    assert container["image"] == "fabrikant:dev"
    assert container["imagePullPolicy"] == "IfNotPresent"
    assert container["command"][:2] == ["python", "-B"]
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert container["readinessProbe"]["httpGet"]["path"] == "/health"
    assert service["spec"]["ports"][0]["port"] == 8080
    objects = [deployment, service]
    assert _manifest_list(objects) == {"apiVersion": "v1", "kind": "List", "items": objects}


class _StubHttpResponse:
    """Minimal ``urlopen`` response double for the HTTP retry unit tests."""

    status = 200

    def __init__(self, payload: dict) -> None:
        self.headers = {"Content-Type": "application/json"}
        self._body = json.dumps(payload)

    def read(self) -> bytes:
        return self._body.encode()

    def __enter__(self) -> _StubHttpResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_http_retries_transient_port_forward_drops(monkeypatch: pytest.MonkeyPatch):
    errors: list[OSError] = [
        http.client.RemoteDisconnected("remote end closed connection"),
        ConnectionResetError("connection reset by peer"),
    ]
    attempts = 0

    def fake_urlopen(_req: urllib.request.Request, timeout: int = 0) -> _StubHttpResponse:
        nonlocal attempts
        attempts += 1
        if errors:
            raise errors.pop(0)
        return _StubHttpResponse({"ok": True})

    sleeps: list[float] = []
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    status, payload = _http("http://server.test/api/health")

    assert (status, payload) == (200, {"ok": True})
    assert attempts == 3
    assert sleeps == [HTTP_RETRY_BACKOFF_SECONDS, HTTP_RETRY_BACKOFF_SECONDS]


def test_http_retries_incomplete_read(monkeypatch: pytest.MonkeyPatch):
    errors: list[Exception] = [http.client.IncompleteRead(b'{"ok": ')]
    attempts = 0

    def fake_urlopen(_req: urllib.request.Request, timeout: int = 0) -> _StubHttpResponse:
        nonlocal attempts
        attempts += 1
        if errors:
            raise errors.pop(0)
        return _StubHttpResponse({"ok": True})

    sleeps: list[float] = []
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    status, payload = _http("http://server.test/api/health")

    assert (status, payload) == (200, {"ok": True})
    assert attempts == 2
    assert sleeps == [HTTP_RETRY_BACKOFF_SECONDS]


def test_http_retry_budget_exhausted_propagates_the_last_error(monkeypatch: pytest.MonkeyPatch):
    failure = http.client.RemoteDisconnected("port-forward dropped")
    attempts = 0

    def fake_urlopen(_req: urllib.request.Request, timeout: int = 0) -> _StubHttpResponse:
        nonlocal attempts
        attempts += 1
        raise failure

    sleeps: list[float] = []
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    with pytest.raises(http.client.RemoteDisconnected, match="port-forward dropped") as exc_info:
        _read_record("http://server.test", "token", "project", "run-1")

    assert exc_info.value is failure
    assert attempts == HTTP_RETRY_ATTEMPTS
    assert sleeps == [HTTP_RETRY_BACKOFF_SECONDS] * (HTTP_RETRY_ATTEMPTS - 1)


def test_http_retry_budget_exhausted_propagates_incomplete_read(monkeypatch: pytest.MonkeyPatch):
    failure = http.client.IncompleteRead(b'{"ok": ')
    attempts = 0

    def fake_urlopen(_req: urllib.request.Request, timeout: int = 0) -> _StubHttpResponse:
        nonlocal attempts
        attempts += 1
        raise failure

    sleeps: list[float] = []
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    with pytest.raises(http.client.IncompleteRead) as exc_info:
        _read_record("http://server.test", "token", "project", "run-1")

    assert exc_info.value is failure
    assert attempts == HTTP_RETRY_ATTEMPTS
    assert sleeps == [HTTP_RETRY_BACKOFF_SECONDS] * (HTTP_RETRY_ATTEMPTS - 1)


class _FakeForwardProcess:
    """Stand-in for a ``kubectl port-forward`` Popen whose liveness tests control."""

    def __init__(self, returncode: int | None = None) -> None:
        self.returncode = returncode
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0


class _StubbornForwardProcess(_FakeForwardProcess):
    """Popen double that ignores SIGTERM until ``kill`` is called."""

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            raise subprocess.TimeoutExpired("kubectl", timeout or 0)
        return self.returncode


def test_server_forward_restarts_tunnel_after_process_exit(monkeypatch: pytest.MonkeyPatch):
    processes: list[_FakeForwardProcess] = []
    commands: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeForwardProcess:
        process = _FakeForwardProcess()
        processes.append(process)
        commands.append(list(cmd))
        return process

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(urllib.request, "urlopen", lambda _req, timeout=0: _StubHttpResponse({"status": "ok"}))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    with _server_forward("ns", "release") as base:
        processes[0].returncode = 1
        status, payload = _http(f"{base}/api/health")
        assert (status, payload) == (200, {"status": "ok"})

    assert len(processes) == 2
    assert commands[0] == commands[1]
    assert processes[0].terminated
    assert processes[1].terminated


def test_server_forward_restarts_on_connection_refused_while_process_alive(monkeypatch: pytest.MonkeyPatch):
    processes: list[_FakeForwardProcess] = []
    failed = False

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeForwardProcess:
        process = _FakeForwardProcess()
        processes.append(process)
        return process

    def fake_urlopen(req: urllib.request.Request | str, timeout: int = 0) -> _StubHttpResponse:
        nonlocal failed
        url = req if isinstance(req, str) else req.full_url
        if url.endswith("/api/health"):
            return _StubHttpResponse({"status": "ok"})
        if not failed:
            failed = True
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        return _StubHttpResponse({"status": "ok"})

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    with _server_forward("ns", "release") as base:
        status, payload = _http(f"{base}/api/run/run-1")

    assert (status, payload) == (200, {"status": "ok"})
    assert len(processes) == 2
    assert processes[0].terminated


def test_http_does_not_restart_tunnel_on_established_connection_drop(monkeypatch: pytest.MonkeyPatch):
    processes: list[_FakeForwardProcess] = []
    drop = False

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeForwardProcess:
        process = _FakeForwardProcess()
        processes.append(process)
        return process

    def fake_urlopen(req: urllib.request.Request | str, timeout: int = 0) -> _StubHttpResponse:
        nonlocal drop
        url = req if isinstance(req, str) else req.full_url
        if url.endswith("/api/health"):
            return _StubHttpResponse({"status": "ok"})
        if not drop:
            drop = True
            raise http.client.RemoteDisconnected("port-forward dropped")
        return _StubHttpResponse({"ok": True})

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    with _server_forward("ns", "release") as base:
        status, payload = _http(f"{base}/api/run/run-1")

    assert (status, payload) == (200, {"ok": True})
    assert len(processes) == 1


def test_server_forward_restart_retries_bind_failure_then_succeeds(monkeypatch: pytest.MonkeyPatch):
    processes: list[_FakeForwardProcess] = []
    commands: list[list[str]] = []
    sleeps: list[float] = []
    restarted = False

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeForwardProcess:
        nonlocal restarted
        process = _FakeForwardProcess()
        processes.append(process)
        commands.append(list(cmd))
        if len(processes) > 1 and not restarted:
            restarted = True
            process.returncode = 1
            stderr = cast(IO[str], kwargs.get("stderr"))
            stderr.write("error: unable to listen on port 8321: address already in use\n")
            stderr.flush()
        return process

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(urllib.request, "urlopen", lambda _req, timeout=0: _StubHttpResponse({"status": "ok"}))
    monkeypatch.setattr(time, "sleep", sleeps.append)

    with _server_forward("ns", "release") as base:
        processes[0].returncode = 1
        status, payload = _http(f"{base}/api/health")
        assert (status, payload) == (200, {"status": "ok"})

    assert len(processes) == 3
    assert commands[0] == commands[1] == commands[2]
    assert sleeps == [HTTP_RETRY_BACKOFF_SECONDS]
    assert processes[1].terminated
    assert processes[2].terminated


def test_server_forward_restart_is_bounded_when_tunnel_keeps_failing(monkeypatch: pytest.MonkeyPatch):
    processes: list[_FakeForwardProcess] = []
    commands: list[list[str]] = []
    sleeps: list[float] = []

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeForwardProcess:
        process = _FakeForwardProcess(returncode=None if not processes else 1)
        processes.append(process)
        commands.append(list(cmd))
        if processes and len(processes) > 1:
            stderr = cast(IO[str], kwargs.get("stderr"))
            stderr.write("error: unable to listen on port 8321: address already in use\n")
            stderr.flush()
        return process

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(urllib.request, "urlopen", lambda _req, timeout=0: _StubHttpResponse({"ok": True}))
    monkeypatch.setattr(time, "sleep", sleeps.append)

    with _server_forward("ns", "release") as base:
        processes[0].returncode = 1
        with pytest.raises(pytest.fail.Exception, match="could not be re-established") as exc_info:
            _http(f"{base}/api/health")

    assert "address already in use" in str(exc_info.value)
    assert len(processes) == 1 + TUNNEL_RESTART_ATTEMPTS
    assert all(command == commands[0] for command in commands)
    assert sleeps == [HTTP_RETRY_BACKOFF_SECONDS] * (TUNNEL_RESTART_ATTEMPTS - 1)


def test_server_forward_fails_when_initial_process_exits(monkeypatch: pytest.MonkeyPatch):
    process = _FakeForwardProcess(returncode=1)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: process)

    with pytest.raises(pytest.fail.Exception, match="did not become reachable"), _server_forward("ns", "release"):
        pass

    assert process.terminated


def test_server_forward_fails_when_health_times_out(monkeypatch: pytest.MonkeyPatch):
    process = _FakeForwardProcess()
    now = 0.0

    def fake_monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def fake_urlopen(req: urllib.request.Request, timeout: int = 0) -> _StubHttpResponse:
        raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)

    with pytest.raises(pytest.fail.Exception, match="did not become reachable"), _server_forward("ns", "release"):
        pass

    assert process.terminated
    assert now >= HEALTH_DEADLINE_SECONDS


def test_server_forward_kills_process_that_ignores_terminate(monkeypatch: pytest.MonkeyPatch):
    process = _StubbornForwardProcess()
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(urllib.request, "urlopen", lambda _req, timeout=0: _StubHttpResponse({"ok": True}))

    with _server_forward("ns", "release") as base:
        assert base.startswith("http://127.0.0.1:")

    assert process.terminated
    assert process.killed


@pytest.mark.parametrize(
    "failure",
    [
        ConnectionRefusedError(111, "Connection refused"),
        urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")),
    ],
)
def test_read_record_treats_connection_refused_as_not_ready(monkeypatch: pytest.MonkeyPatch, failure: Exception):
    def fake_urlopen(_req: urllib.request.Request, timeout: int = 0) -> _StubHttpResponse:
        raise failure

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    assert _read_record("http://server.test", "token", "project", "run-1") == {}


def test_read_record_propagates_non_refused_url_error(monkeypatch: pytest.MonkeyPatch):
    failure = urllib.error.URLError("timed out")

    def fake_urlopen(_req: urllib.request.Request, timeout: int = 0) -> _StubHttpResponse:
        raise failure

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    with pytest.raises(urllib.error.URLError) as exc_info:
        _read_record("http://server.test", "token", "project", "run-1")

    assert exc_info.value is failure


def _run_object_names(namespace: str, run_id: str, kind: str) -> list[str] | None:
    """Names of the run's Job or Job pods; ``None`` when kubectl failed (not confirmed empty)."""
    result = _kubectl("get", kind, "-o", "json", namespace=namespace, check=False)
    if result.returncode != 0:
        return None
    objects = json.loads(result.stdout or "{}").get("items", [])
    wanted = run_label(run_id)
    return [
        str(obj["metadata"]["name"])
        for obj in objects
        if (obj.get("metadata", {}).get("labels") or {}).get(manifests.LABEL_RUN_ID) == wanted
        and (obj.get("metadata", {}).get("labels") or {}).get(manifests.LABEL_COMPONENT) == manifests.RUN_JOB_COMPONENT
    ]


def _job_names(namespace: str, run_id: str) -> list[str] | None:
    return _run_object_names(namespace, run_id, "jobs")


def _pod_names(namespace: str, run_id: str) -> list[str] | None:
    return _run_object_names(namespace, run_id, "pods")


def _server_pod_names(namespace: str, release: str, *, ready_only: bool = False) -> list[str] | None:
    """Names of the chart's server Pods (never the dispatcher's); ``None`` when kubectl failed."""
    selector = f"app.kubernetes.io/instance={release},app.kubernetes.io/component=server"
    result = _kubectl("get", "pods", "-l", selector, "-o", "json", namespace=namespace, check=False)
    if result.returncode != 0:
        return None
    names = []
    for obj in json.loads(result.stdout or "{}").get("items", []):
        status = obj.get("status") or {}
        if ready_only:
            conditions = status.get("conditions") or []
            ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
            if status.get("phase") != "Running" or not ready:
                continue
        names.append(str(obj["metadata"]["name"]))
    return names


def _execution_pod_names(namespace: str, run_id: str) -> list[str] | None:
    """Names of the run's execution pods; ``None`` when kubectl failed (not confirmed empty)."""
    result = _kubectl("get", "pods", "-o", "json", namespace=namespace, check=False)
    if result.returncode != 0:
        return None
    objects = json.loads(result.stdout or "{}").get("items", [])
    wanted = run_label(run_id)
    names = []
    for obj in objects:
        labels = obj.get("metadata", {}).get("labels") or {}
        if (
            labels.get(manifests.LABEL_RUN_ID) == wanted
            and labels.get(manifests.LABEL_COMPONENT) in manifests.COMPONENTS
        ):
            names.append(str(obj["metadata"]["name"]))
    return names


def _run_jobs(namespace: str, run_id: str) -> list[dict] | None:
    """The run's run-Job objects; ``None`` when kubectl failed (not confirmed empty)."""
    result = _kubectl("get", "jobs", "-o", "json", namespace=namespace, check=False)
    if result.returncode != 0:
        return None
    objects = json.loads(result.stdout or "{}").get("items", [])
    wanted = run_label(run_id)
    return [
        job
        for job in objects
        if (job.get("metadata", {}).get("labels") or {}).get(manifests.LABEL_RUN_ID) == wanted
        and (job.get("metadata", {}).get("labels") or {}).get(manifests.LABEL_COMPONENT) == manifests.RUN_JOB_COMPONENT
    ]


def _job_name(job: dict) -> str:
    return str(job["metadata"]["name"])


def _job_labels(job: dict) -> dict:
    return job.get("metadata", {}).get("labels") or {}


def _wait_for_gate_pause(base: str, token: str, project: str, run_id: str, namespace: str) -> tuple[dict, list[dict]]:
    record: dict = {}
    jobs: list[dict] = []
    deadline = time.monotonic() + RUN_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        record = _read_record(base, token, project, run_id)
        run_status = str(record.get("status") or "")
        jobs = _run_jobs(namespace, run_id) or []
        if (
            run_status == "needs_approval"
            and record.get("waiting_step") == "gate"
            and jobs
            and all(job_ended(job) for job in jobs)
        ):
            return record, jobs
        if run_status in TERMINAL:
            pytest.fail(f"run {run_id} ended before pausing at its gate: {record}")
        time.sleep(RUN_POLL_INTERVAL_SECONDS)
    pytest.fail(f"run {run_id} did not pause at its gate: {record}")


def _wait_for_resumed_run(
    base: str, token: str, project: str, run_id: str, namespace: str, initial_jobs: set[str]
) -> tuple[dict, list[dict]]:
    record: dict = {}
    deadline = time.monotonic() + RUN_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        record = _read_record(base, token, project, run_id)
        jobs = [job for job in (_run_jobs(namespace, run_id) or []) if _job_name(job) not in initial_jobs]
        if str(record.get("status") or "") in TERMINAL:
            return record, jobs
        time.sleep(RUN_POLL_INTERVAL_SECONDS)
    pytest.fail(f"run {run_id} did not reach a terminal status after approval: {record}")


def _assert_gate_pause_then_resume(
    *,
    namespace: str,
    base: str,
    token: str,
    project: str,
    operator: str,
    password: str,
    gate_type: str,
) -> dict:
    run_id = _start_run(base, token, project)
    paused, initial_jobs = _wait_for_gate_pause(base, token, project, run_id, namespace)
    assert paused.get("status") == "needs_approval", paused
    assert paused.get("waiting_step") == "gate", paused
    gate_step = next((step for step in paused.get("steps", []) if step.get("name") == "gate"), {})
    assert gate_step.get("type") == gate_type, paused
    assert gate_step.get("status") == "waiting", paused
    assert all(not _job_labels(job).get(manifests.LABEL_RUN_DISPATCH) for job in initial_jobs), initial_jobs
    initial_names = {_job_name(job) for job in initial_jobs}

    cookie, csrf = _login(base, operator, password)
    _approve(base, project, run_id, cookie, csrf)

    record, resume_jobs = _wait_for_resumed_run(base, token, project, run_id, namespace, initial_names)
    assert record.get("status") == "pass", record
    assert record.get("approved_by") == operator, record
    assert resume_jobs, f"no resume run Job of {run_id} was created in namespace {namespace}"
    assert all(_job_name(job) not in initial_names for job in resume_jobs), resume_jobs
    assert all(_job_labels(job).get(manifests.LABEL_RUN_DISPATCH) for job in resume_jobs), resume_jobs
    steps = record.get("steps", [])
    assert {step.get("name") for step in steps} >= {"prepare", "work", "gate", "finish"}, record
    assert all(step.get("status") in {"pass", "skipped"} for step in steps), record
    return record


@pytest.mark.k8s
def test_develop_run_passes_as_a_run_job():
    namespace, _, token, fullname = _app_target()
    _start_project(namespace, fullname, _project_script())
    with _server_forward(namespace, fullname) as base:
        run_id = _start_run(base, token, PROJECT)

        seen_jobs: set[str] = set()
        seen_while_running: set[str] = set()
        last_jobs: set[str] = set()
        record: dict = {}
        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, PROJECT, run_id)
            run_status = str(record.get("status") or "")
            jobs = set(_job_names(namespace, run_id) or [])
            if jobs:
                last_jobs = jobs
                seen_jobs.update(jobs)
            if run_status not in TERMINAL and last_jobs:
                seen_while_running.update(last_jobs)
            if run_status in TERMINAL:
                break
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(f"run {run_id} did not reach a terminal status: {record}")

        assert record.get("status") == "pass", record
        assert seen_jobs, f"the run Job of {run_id} was never seen in namespace {namespace}"
        assert seen_while_running, f"the run Job of {run_id} was not observed while the run was running"
        assert {s["name"] for s in record.get("steps", [])} >= {"prepare", "changes", "lint", "test"}
        assert all(s.get("status") in {"pass", "skipped"} for s in record.get("steps", [])), record


@pytest.mark.k8s
def test_deleting_the_server_pod_does_not_stop_the_run():
    """Deleting the server Pod mid-run leaves the run Job running; the run still ends ``pass`` (#858).

    Prints the full run record (status, failure_kind, error and steps) so CI logs capture the
    discriminator the issue asks for if the scenario fails."""
    namespace, release, token, fullname = _app_target()
    _start_project(namespace, fullname, _project_script(SERVER_KILL_PROJECT, hold_seconds=KILL_SLEEP_SECONDS))
    with _server_forward(namespace, fullname) as base:
        run_id = _start_run(base, token, SERVER_KILL_PROJECT)

        record: dict = {}
        observed_job = ""
        deleted_pod = ""
        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, SERVER_KILL_PROJECT, run_id)
            run_status = str(record.get("status") or "")
            jobs = _job_names(namespace, run_id)
            pods = _server_pod_names(namespace, release)
            if run_status == "running" and jobs and pods:
                observed_job = jobs[0]
                deleted_pod = pods[0]
                _kubectl("delete", "pod", deleted_pod, namespace=namespace)
                break
            if run_status in TERMINAL:
                pytest.fail(f"run {run_id} ended before its server Pod could be deleted: {record}")
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(f"run {run_id} was not observed running with a run Job and server Pod: {record}")
        assert observed_job and deleted_pod

    # Wait for the Deployment to replace the deleted server Pod (Recreate strategy).
    replacement = ""
    deadline = time.monotonic() + RUN_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        ready = _server_pod_names(namespace, release, ready_only=True) or []
        replacement = next((name for name in ready if name != deleted_pod), "")
        if replacement:
            break
        time.sleep(RUN_POLL_INTERVAL_SECONDS)
    else:
        pytest.fail(f"server Pod {deleted_pod} was not replaced after deletion")

    surviving_jobs = _job_names(namespace, run_id)
    assert surviving_jobs and observed_job in surviving_jobs, (
        f"run Job {observed_job} of {run_id} did not survive deleting server Pod {deleted_pod}: {surviving_jobs}"
    )

    with _server_forward(namespace, fullname) as base:
        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, SERVER_KILL_PROJECT, run_id)
            if str(record.get("status") or "") in TERMINAL:
                break
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(
                f"run {run_id} did not reach a terminal status after replacing server Pod {deleted_pod}: "
                f"{json.dumps(record, indent=2, sort_keys=True, default=str)}"
            )

    full_record = json.dumps(record, indent=2, sort_keys=True, default=str)
    print(f"full run record after deleting server Pod {deleted_pod}:\n{full_record}")
    assert record.get("status") == "pass", full_record
    assert {s["name"] for s in record.get("steps", [])} >= {"prepare", "changes", "lint", "test"}, full_record


@pytest.mark.k8s
def test_deleting_the_run_job_books_the_run_interrupted():
    """Killing a running run's Job makes the launcher book its still-running run record as interrupted."""
    namespace, _, token, fullname = _app_target()
    _start_project(namespace, fullname, _project_script(KILL_PROJECT, hold_seconds=KILL_SLEEP_SECONDS))
    with _server_forward(namespace, fullname) as base:
        run_id = _start_run(base, token, KILL_PROJECT)

        record: dict = {}
        deleted_job = ""
        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, KILL_PROJECT, run_id)
            run_status = str(record.get("status") or "")
            jobs = _job_names(namespace, run_id)
            if run_status == "running" and jobs:
                deleted_job = jobs[0]
                _kubectl("delete", "job", deleted_job, namespace=namespace)
                break
            if run_status in TERMINAL:
                pytest.fail(f"run {run_id} ended before its run Job could be deleted: {record}")
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(f"run {run_id} was not observed running with a run Job: {record}")
        assert deleted_job, f"the run Job of {run_id} was not deleted"

        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, KILL_PROJECT, run_id)
            if str(record.get("status") or "") in TERMINAL:
                break
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(f"run {run_id} did not reach a terminal status after deleting Job {deleted_job}: {record}")

        assert record.get("status") == "error", record
        assert record.get("failure_kind") == FailureKind.INTERRUPTED.value, record


@pytest.mark.k8s
def test_cancel_books_canceled_and_removes_the_run_job_and_its_pods():
    """Canceling a running run books it ``canceled`` and leaves no run Job or pod behind (ADR 0098)."""
    namespace, _, token, fullname = _app_target()
    step_namespace = os.environ.get(K8S_NAMESPACE_ENV, "").strip()
    _start_project(namespace, fullname, _project_script(CANCEL_PROJECT, hold_seconds=KILL_SLEEP_SECONDS))
    with _server_forward(namespace, fullname) as base:
        run_id = _start_run(base, token, CANCEL_PROJECT)

        record: dict = {}
        observed_job = ""
        observed_pods: list[str] = []
        observed_execution_pods: list[str] = []
        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, CANCEL_PROJECT, run_id)
            run_status = str(record.get("status") or "")
            jobs = _job_names(namespace, run_id)
            pods = _pod_names(namespace, run_id)
            run_execution_pods = _execution_pod_names(step_namespace, run_id)
            if run_status == "running" and jobs and pods and run_execution_pods:
                observed_job = jobs[0]
                observed_pods = pods
                observed_execution_pods = run_execution_pods
                break
            if run_status in TERMINAL:
                pytest.fail(f"run {run_id} ended before it could be canceled: {record}")
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(f"run {run_id} was not observed running with a run Job, pod and execution pod: {record}")
        assert observed_job and observed_pods, f"run Job or pod of {run_id} was not observed before cancel"
        assert observed_execution_pods, f"execution pod(s) of {run_id} were not observed before cancel"

        canceled = _cancel_run(base, token, CANCEL_PROJECT, run_id)
        assert canceled.get("run_id") == run_id, canceled

        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            record = _read_record(base, token, CANCEL_PROJECT, run_id)
            if str(record.get("status") or "") in TERMINAL:
                break
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(f"run {run_id} did not reach a terminal status after cancel: {record}")

        assert record.get("status") == "canceled", record
        assert "failure_kind" not in record, record

        deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        jobs: list[str] | None = None
        pods: list[str] | None = None
        execution_pods: list[str] | None = None
        while time.monotonic() < deadline:
            # All three must be confirmed empty: a failed kubectl returns None, never [].
            jobs = _job_names(namespace, run_id)
            pods = _pod_names(namespace, run_id)
            execution_pods = _execution_pod_names(step_namespace, run_id)
            if jobs == [] and pods == [] and execution_pods == []:
                break
            time.sleep(RUN_POLL_INTERVAL_SECONDS)
        else:
            pytest.fail(
                f"run {run_id} objects remained or could not be observed after cancel: "
                f"jobs={jobs}, pods={pods}, execution_pods={execution_pods}"
            )
        assert jobs == [], f"run Job(s) of {run_id} remained after cancel: {jobs}"
        assert pods == [], f"pod(s) of run {run_id} remained after cancel: {pods}"
        assert execution_pods == [], f"execution pod(s) of run {run_id} remained after cancel: {execution_pods}"


@pytest.mark.k8s
def test_approval_gate_pauses_and_resumes_as_a_run_job():
    """The static approval gate pauses the run and a human approval starts a resume Job that completes it."""
    namespace, _, token, fullname = _app_target()
    _start_project(namespace, fullname, _project_setup_script(APPROVAL_PROJECT, _approval_spec()))
    _create_operator(namespace, fullname, APPROVAL_OPERATOR, APPROVAL_PASSWORD)
    with _server_forward(namespace, fullname) as base:
        _assert_gate_pause_then_resume(
            namespace=namespace,
            base=base,
            token=token,
            project=APPROVAL_PROJECT,
            operator=APPROVAL_OPERATOR,
            password=APPROVAL_PASSWORD,
            gate_type="shell",
        )


@pytest.mark.k8s
def test_human_gate_pauses_and_resumes_as_a_run_job():
    """The human_gate step pauses on a critical ADR diff and a human approval resumes in a new Job."""
    namespace, _, token, fullname = _app_target()
    _create_operator(namespace, fullname, HUMAN_GATE_OPERATOR, HUMAN_GATE_PASSWORD)
    _write_gitlab_token(namespace, fullname, GITLAB_TEST_TOKEN)
    with _fake_gitlab(namespace, fullname) as gitlab_url:
        _start_project(namespace, fullname, _project_setup_script(HUMAN_GATE_PROJECT, _human_gate_spec(gitlab_url)))
        with _server_forward(namespace, fullname) as base:
            _assert_gate_pause_then_resume(
                namespace=namespace,
                base=base,
                token=token,
                project=HUMAN_GATE_PROJECT,
                operator=HUMAN_GATE_OPERATOR,
                password=HUMAN_GATE_PASSWORD,
                gate_type="human_gate",
            )
