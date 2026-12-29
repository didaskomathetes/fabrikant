"""Code-host identity delivery across shell and agent steps, hosts and sandbox modes.

Runs the real identity resolution and the real step env builders so the matrix covers ADR 0062
amendment 2026-12-24 decisions 4-6: no mixing of hosts, role tokens on GitLab, and no token in a
sandboxed step or agent without an identity. Assertions compare names and booleans only, so a
failure never prints a token value.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any, cast

import pytest

from fabrikant import gitops, sandbox
from fabrikant.backends._oneshot import OneShotCliBackend
from fabrikant.hosting import spec_context
from fabrikant.steps import agent_session
from fabrikant.steps import shell as shell_step
from fabrikant.steps.shell import RUN_ID_ENV

TOKEN_VARS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITHUB_REVIEWER_TOKEN",
    "FABRIKANT_GITLAB_TOKEN",
    "FABRIKANT_GITLAB_BUILDER_TOKEN",
    "FABRIKANT_GITLAB_REVIEWER_TOKEN",
)
TOKENS = {
    "GH_TOKEN": "ambient-gh-token-1234",
    "GITHUB_TOKEN": "ambient-github-dev-token-1234",
    "GITHUB_REVIEWER_TOKEN": "ambient-github-reviewer-token-1234",
    "FABRIKANT_GITLAB_TOKEN": "ambient-gitlab-general-token-1234",
    "FABRIKANT_GITLAB_BUILDER_TOKEN": "ambient-gitlab-builder-token-1234",
    "FABRIKANT_GITLAB_REVIEWER_TOKEN": "ambient-gitlab-reviewer-token-1234",
}
ROLE_TOKENS = {
    ("github", "dev"): TOKENS["GITHUB_TOKEN"],
    ("github", "reviewer"): TOKENS["GITHUB_REVIEWER_TOKEN"],
    ("gitlab", "dev"): TOKENS["FABRIKANT_GITLAB_BUILDER_TOKEN"],
    ("gitlab", "reviewer"): TOKENS["FABRIKANT_GITLAB_REVIEWER_TOKEN"],
}


@pytest.fixture(autouse=True)
def _egress_proxy_running(monkeypatch):
    """Step tests mock the sandbox runtime; the egress preflight is covered in test_egress_ensure.py."""
    monkeypatch.setattr("fabrikant.egress.ensure_running", lambda *a, **k: "running")


@pytest.fixture(autouse=True)
def _controlled_token_env(monkeypatch):
    """Every token set to a distinct value; no inherited token file, provider, expiry or wrapper."""
    for name, value in TOKENS.items():
        monkeypatch.setenv(name, value)
    for name in list(os.environ):
        if name.endswith("_EXPIRES_AT"):
            monkeypatch.delenv(name, raising=False)
    for name in (
        "FABRIKANT_ENV_FILE",
        "FABRIKANT_PROJECT_ENV_FILE",
        "FABRIKANT_AGENT_ENV_EXTRA",
        "FABRIKANT_HOSTING",
        "FABRIKANT_GITLAB_HOST",
        "FABRIKANT_GITLAB_BASE_URL",
        "FABRIKANT_GITLAB_TOKEN_FILE",
        "FABRIKANT_COMMIT_VIA",
        "FABRIKANT_PROTECTED_PATHS",
        gitops.GH_IDENTITY_VAR,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(gitops, "_gh_wrapper_dir", lambda role, path: None)


def _nonempty(env: dict[str, str]) -> set[str]:
    """Names of non-empty code-host token variables (never values)."""
    return {name for name in TOKEN_VARS if env.get(name)}


def _project_spec(host: str, source: str) -> dict[str, str]:
    """The spec form selecting the project host: explicit, or only via the ``github`` URL field."""
    if source == "hosting":
        return {"hosting": host} | ({"gitlab_host": "gitlab.example.org"} if host == "gitlab" else {})
    url = "https://github.com/o/r" if host == "github" else "https://gitlab.example.org/o/r"
    return {"github": url}


class _ShellCapture:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.calls: list[dict[str, str]] = []

    def run(self, host: str, step: dict, sandboxed: bool, source: str = "hosting") -> dict[str, str]:
        def fake_execute(cmd, workdir, env, *args, **kwargs):
            self.calls.append(dict(env))
            return subprocess.CompletedProcess("sh", 0, "ok\n", "")

        self.monkeypatch.setattr(shell_step, "_execute", fake_execute)
        self.monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: sandboxed)
        spec = _project_spec(host, source)
        with spec_context(spec), gitops.project_github(spec):
            res = shell_step._step_shell(
                {"workdir": str(self.tmp_path)},
                {"type": "shell", "cmd": "true", **({"sandboxed": True} if sandboxed else {}), **step},
                lambda _m: None,
            )
        assert res["ok"] is True
        return self.calls[-1]


class _DeliveryBackend(OneShotCliBackend):
    name = "delivery"

    def _cli(self) -> str:
        return "sh"

    def _build_cmd(self) -> list[str]:
        return [sys.executable, "-c", "pass"]

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        return {"status": "done", "text": "ok", "tokens": {}, "cost": 0.0, "tools": []}


class _CaptureExecution:
    def __init__(self, workdir: str):
        self.argv = [sys.executable, "-c", "pass"]
        self.env = {"PATH": os.environ.get("PATH", "")}
        self.cwd = workdir

    def finish(self) -> bool:
        return True

    def discard(self) -> None:
        pass


class _CaptureRuntime:
    name = "capture"

    def __init__(self, isolated: bool, captured: list[dict[str, str]]):
        self.isolated = isolated
        self._captured = captured

    def start(self, request):
        self._captured.append(dict(request.env))
        return _CaptureExecution(request.workdir)


class _AgentCapture:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.captured: list[dict[str, str]] = []

    def run(self, host: str, step: dict, sandboxed: bool, source: str = "hosting") -> dict[str, str]:
        runtime = _CaptureRuntime(sandboxed, self.captured)
        self.monkeypatch.setattr("fabrikant.backends._oneshot.runtime_for", lambda isolated: runtime)
        self.monkeypatch.setattr(sandbox, "sandbox_enabled", lambda env=None: sandboxed)
        spec = _project_spec(host, source)
        with spec_context(spec), gitops.project_github(spec):
            be = _DeliveryBackend()
            assert agent_session._apply_github_identity(cast(Any, be), step) is None
            sid = be.create_task(str(self.tmp_path), "identity delivery")
            be.send_prompt(sid, "hello", str(self.tmp_path))
            be._sessions[sid]["proc"].wait(timeout=5)
            assert be.poll(sid, str(self.tmp_path))["status"] == "done"
        return self.captured[-1]


def _expected_nonempty(host: str, kind: str, role: str) -> set[str]:
    if kind == "host_shell":
        if host == "gitlab":
            return {"FABRIKANT_GITLAB_TOKEN"}
        return {"GH_TOKEN", "GITHUB_TOKEN", "GITHUB_REVIEWER_TOKEN", "FABRIKANT_GITLAB_TOKEN"}
    if not role:
        return set()
    return {"FABRIKANT_GITLAB_TOKEN"} if host == "gitlab" else {"GH_TOKEN", "GITHUB_TOKEN"}


def _role_env(role: str) -> dict[str, str]:
    return {"github_identity": role} if role else {}


def _matches(env: dict[str, str], name: str, expected: str) -> bool:
    """Whether the env has ``expected`` under ``name`` (kept out of assert expressions so failures hide values)."""
    return env.get(name) == expected


def _check_role_token(env: dict[str, str], host: str, kind: str, role: str) -> None:
    if not role:
        if host == "gitlab" and kind == "host_shell":
            matched = _matches(env, "FABRIKANT_GITLAB_TOKEN", TOKENS["FABRIKANT_GITLAB_TOKEN"])
            assert matched is True, "GitLab host shell without identity must keep the general token"
        return
    if host == "gitlab":
        matched = _matches(env, "FABRIKANT_GITLAB_TOKEN", ROLE_TOKENS[(host, role)])
        assert matched is True, "GitLab identity must set FABRIKANT_GITLAB_TOKEN to the role token"
        return
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        matched = _matches(env, name, ROLE_TOKENS[(host, role)])
        assert matched is True, f"GitHub identity must set {name} to the role token"


@pytest.mark.parametrize("kind", ["host_shell", "sandbox_shell", "host_agent", "sandbox_agent"])
@pytest.mark.parametrize("host", ["github", "gitlab"])
@pytest.mark.parametrize("source", ["hosting", "github_url"])
@pytest.mark.parametrize("role", ["", "dev", "reviewer"])
def test_identity_delivery_matrix(tmp_path, monkeypatch, kind, host, source, role):
    """Each step kind gets exactly the code-host tokens of its provider and identity (no mixing)."""
    step = _role_env(role)
    sandboxed = kind.startswith("sandbox_")
    capture = _ShellCapture(tmp_path, monkeypatch) if kind.endswith("_shell") else _AgentCapture(tmp_path, monkeypatch)
    env = capture.run(host, step, sandboxed, source)
    expected_marker = host if host == "gitlab" or source == "hosting" else None
    assert env.get("FABRIKANT_HOSTING") == expected_marker
    if host == "gitlab":
        assert env.get("FABRIKANT_GITLAB_HOST") == "gitlab.example.org"
    assert _nonempty(env) == _expected_nonempty(host, kind, role)
    _check_role_token(env, host, kind, role)


@pytest.mark.parametrize("host", ["github", "gitlab"])
def test_sandbox_shell_without_identity_ignores_extra_tokens_but_step_env_wins(tmp_path, monkeypatch, host):
    """An allowlisted token variable does not reach the container; an explicit step token still does."""
    monkeypatch.setenv("FABRIKANT_AGENT_ENV_EXTRA", ",".join(TOKEN_VARS))
    capture = _ShellCapture(tmp_path, monkeypatch)
    env = capture.run(host, {}, True)
    assert _nonempty(env) == set()

    chosen = "FABRIKANT_GITLAB_TOKEN" if host == "gitlab" else "GH_TOKEN"
    explicit = "explicit-step-token-1234"
    env = capture.run(host, {"env": {chosen: explicit}}, True)
    assert _nonempty(env) == {chosen}
    matched = _matches(env, chosen, explicit)
    assert matched is True, "explicit step env token must reach the container"


@pytest.mark.parametrize("kind", ["host_shell", "sandbox_shell", "host_agent", "sandbox_agent"])
@pytest.mark.parametrize("role", ["dev", "reviewer"])
def test_github_identity_never_gets_allowlisted_gitlab_role_tokens(tmp_path, monkeypatch, kind, role):
    """`FABRIKANT_AGENT_ENV_EXTRA` naming GitLab role tokens must not leak them into a GitHub identity step."""
    monkeypatch.setenv("FABRIKANT_AGENT_ENV_EXTRA", ",".join(TOKEN_VARS))
    sandboxed = kind.startswith("sandbox_")
    capture = _ShellCapture(tmp_path, monkeypatch) if kind.endswith("_shell") else _AgentCapture(tmp_path, monkeypatch)
    env = capture.run("github", _role_env(role), sandboxed, "hosting")
    assert not env.get("FABRIKANT_GITLAB_BUILDER_TOKEN")
    assert not env.get("FABRIKANT_GITLAB_REVIEWER_TOKEN")
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        matched = _matches(env, name, ROLE_TOKENS[("github", role)])
        assert matched is True, f"GitHub identity must set {name} to the role token"


@pytest.mark.parametrize(
    ("host", "sandboxed", "expected"),
    [
        ("github", False, {"GH_TOKEN", "GITHUB_TOKEN", "GITHUB_REVIEWER_TOKEN", "FABRIKANT_GITLAB_TOKEN"}),
        ("github", True, set()),
        ("gitlab", False, set()),
        ("gitlab", True, set()),
    ],
)
def test_agent_without_identity_never_gets_gitlab_role_tokens(tmp_path, monkeypatch, host, sandboxed, expected):
    """Allowlisted ambient tokens reach a host GitHub agent as before, but never GitLab role tokens;
    GitLab projects and sandboxes stay token-free without an identity."""
    monkeypatch.setenv("FABRIKANT_AGENT_ENV_EXTRA", ",".join(TOKEN_VARS))
    env = _AgentCapture(tmp_path, monkeypatch).run(host, {}, sandboxed)
    assert _nonempty(env) == expected
    assert not env.get("FABRIKANT_GITLAB_BUILDER_TOKEN")
    assert not env.get("FABRIKANT_GITLAB_REVIEWER_TOKEN")


@pytest.mark.parametrize("host", ["github", "gitlab"])
@pytest.mark.parametrize("role", ["dev", "reviewer"])
def test_refresh_identity_env_keeps_host_and_run_id_and_updates_role_token(tmp_path, monkeypatch, host, role):
    """A retry re-reads the selected role token over the old env without losing host marker or run id."""
    spec = {"hosting": host}
    with spec_context(spec), gitops.project_github(spec):
        be = _DeliveryBackend()
        assert agent_session._apply_github_identity(cast(Any, be), _role_env(role)) is None
        assert agent_session._apply_run_id(cast(Any, be), {"run_id": "run-identity-refresh"}) == ""
        token_var = "FABRIKANT_GITLAB_TOKEN" if host == "gitlab" else "GITHUB_TOKEN"
        matched = _matches(be.extra_env, token_var, ROLE_TOKENS[(host, role)])
        assert matched is True, "initial identity env must carry the role token"

        if host == "gitlab":
            source_var = "FABRIKANT_GITLAB_BUILDER_TOKEN" if role == "dev" else "FABRIKANT_GITLAB_REVIEWER_TOKEN"
        else:
            source_var = "GITHUB_TOKEN" if role == "dev" else "GITHUB_REVIEWER_TOKEN"
        fresh = f"rotated-{host}-{role}-token-1234"
        monkeypatch.setenv(source_var, fresh)
        assert agent_session._refresh_identity_env(cast(Any, be), role) is None

        assert be.extra_env["FABRIKANT_HOSTING"] == host
        assert be.extra_env[RUN_ID_ENV] == "run-identity-refresh"
        matched = _matches(be.extra_env, token_var, fresh)
        assert matched is True, "refresh must replace the role token"
        old_matched = _matches(be.extra_env, token_var, ROLE_TOKENS[(host, role)])
        assert old_matched is False, "refresh must not keep the old role token"
        if host == "github":
            matched = _matches(be.extra_env, "GH_TOKEN", fresh)
            assert matched is True, "refresh must update GH_TOKEN too"
