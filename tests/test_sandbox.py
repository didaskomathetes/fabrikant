"""Per-run agent sandbox (ADR 0054): env, docker-run rendering, git exchange, container stop."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest
from helpers import wait_until

from fabrikant import config, egress, pushpolicy, sandbox, token_refresh
from fabrikant.config import HARNESS_DIR, HARNESS_LOCAL_FILE, HARNESS_PRIVATE_DIR
from fabrikant.decisions import git_push
from fabrikant.steps.gate_fix import commit_round

_REAL_STOP_CONTAINER = sandbox.stop_container  # before the autouse mock
_EX = sandbox.Exchange(tmpdir=Path("/x/ex"), base="abc", ref="refs/fabrikant/sandbox/sid123")


@pytest.fixture(autouse=True)
def _no_real_docker(monkeypatch):
    """`finish_exchange` stops the container — in tests without real docker; calls are collected."""
    stopped: list[str] = []
    monkeypatch.setattr(sandbox, "stop_container", stopped.append)
    return stopped


def test_sandbox_enabled_parsing(monkeypatch):
    monkeypatch.delenv(sandbox.ENABLE_VAR, raising=False)
    assert sandbox.sandbox_enabled() is False
    for val in ("1", "true", "YES", " on "):
        monkeypatch.setenv(sandbox.ENABLE_VAR, val)
        assert sandbox.sandbox_enabled() is True
    monkeypatch.setenv(sandbox.ENABLE_VAR, "0")
    assert sandbox.sandbox_enabled() is False


def test_from_env_defaults_and_overrides(monkeypatch):
    for var in (
        sandbox.IMAGE_VAR,
        sandbox.MEMORY_VAR,
        sandbox.CPUS_VAR,
        sandbox.USER_VAR,
        sandbox.PIDS_LIMIT_VAR,
        sandbox.NETWORK_VAR,
        sandbox.PROXY_URL_VAR,
        sandbox.WORK_SIZE_VAR,
        sandbox.TMP_SIZE_VAR,
    ):
        monkeypatch.delenv(var, raising=False)
    cfg = sandbox.SandboxConfig.from_env()
    assert cfg.image == sandbox.DEFAULT_IMAGE
    assert cfg.memory == "4g" and cfg.cpus == "2" and cfg.pids_limit == 512
    assert cfg.network == "fabrikant-sandbox"
    assert cfg.work_size == sandbox.DEFAULT_WORK_SIZE and cfg.tmp_size == sandbox.DEFAULT_TMP_SIZE
    assert cfg.proxy_url == egress.agent_proxy_url()  # default: the proxy started by `fabrikant egress start`

    env = {
        sandbox.IMAGE_VAR: "my/img:1",
        sandbox.MEMORY_VAR: "8g",
        sandbox.CPUS_VAR: "4",
        sandbox.USER_VAR: "1000:1000",
        sandbox.PIDS_LIMIT_VAR: "128",
        sandbox.PROXY_URL_VAR: "http://fabrikant-egress-proxy:8888",
        sandbox.TMP_SIZE_VAR: "2g",
    }
    cfg = sandbox.SandboxConfig.from_env(env)
    assert cfg.image == "my/img:1" and cfg.memory == "8g" and cfg.cpus == "4"
    assert cfg.user == "1000:1000" and cfg.pids_limit == 128
    assert cfg.proxy_url == "http://fabrikant-egress-proxy:8888"
    assert cfg.tmp_size == "2g"


def test_from_env_invalid_pids_limit_raises_cleanly(monkeypatch):
    """Non-numeric PIDs limit → clean RuntimeError naming the variable
    (same error class as egress's port validation)."""
    with pytest.raises(RuntimeError, match=sandbox.PIDS_LIMIT_VAR):
        sandbox.SandboxConfig.from_env({sandbox.PIDS_LIMIT_VAR: "five hundred"})


def test_container_name_is_docker_safe():
    name = sandbox.container_name("copilot-abc123XYZ/def")
    assert name.startswith("fabrikant-agent-")
    assert "/" not in name and len(name) <= 63


def test_helper_file_is_mounted_read_only():
    shell = sandbox.ShellOptions(helper_files=("/external/scripts/check.sh",))
    cmd = sandbox.render_docker_cmd(sandbox.SandboxConfig(), "test", ["true"], _EX, {}, shell)
    assert "/external/scripts/check.sh:/external/scripts/check.sh:ro" in cmd


def test_shell_tmp_exec_does_not_change_agent_default():
    cfg = sandbox.SandboxConfig()
    agent_cmd = sandbox.render_docker_cmd(cfg, "agent", ["true"], _EX, {})
    shell_cmd = sandbox.render_docker_cmd(cfg, "shell", ["true"], _EX, {}, sandbox.ShellOptions())
    assert "/tmp:size=2g" in agent_cmd
    assert "/tmp:rw,exec,mode=1777,size=2g" in shell_cmd


def _cfg(proxy_url: str = "http://proxy:8888") -> sandbox.SandboxConfig:
    return sandbox.SandboxConfig(image="test/img:1", user="1000:1000", proxy_url=proxy_url)


def _effective_env(cmd: list[str], host_env: dict[str, str] | None = None) -> dict[str, str]:
    """The env effective in the container: `-e K=V` (fixed value) or `-e K` (value from the
    docker CLI process' env = `host_env`); the last flag wins (Docker semantics for duplicate -e)."""
    env: dict[str, str] = {}
    for i, arg in enumerate(cmd):
        if arg == "-e" and i + 1 < len(cmd):
            k, sep, v = cmd[i + 1].partition("=")
            env[k] = v if sep else (host_env or {})[k]
    return env


def test_render_docker_cmd_has_hardening_and_mounts():
    host_env = {"PATH": "/usr/bin", "TZ": "UTC", "GH_TOKEN": "ghs_SECRET"}
    cmd = sandbox.render_docker_cmd(_cfg(), "sid123", ["claude", "--print"], _EX, host_env)
    assert cmd[:2] == ["docker", "run"]
    assert "--rm" in cmd and "--init" in cmd and sandbox.container_name("sid123") in cmd
    # The prompt comes via stdin: without -i docker does not attach stdin (no -t: no TTY)
    assert "-i" in cmd and "-t" not in cmd
    assert cmd[cmd.index("--network") + 1] == "fabrikant-sandbox"
    assert cmd[cmd.index("--cap-drop") + 1] == "ALL"
    assert cmd[cmd.index("--security-opt") + 1] == "no-new-privileges"
    assert cmd[cmd.index("--memory") + 1] == "4g"
    assert cmd[cmd.index("--cpus") + 1] == "2"
    assert cmd[cmd.index("--pids-limit") + 1] == "512"
    assert cmd[cmd.index("--memory-swap") + 1] == "4g"  # = memory: no swap
    assert cmd[cmd.index("--pull") + 1] == "never"
    assert "--read-only" in cmd
    assert cmd[cmd.index("-u") + 1] == "1000:1000"
    # No worktree mount: bundle read-only in, only the exchange directory writable.
    mounts = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-v"]
    assert mounts == ["/x/ex/base.bundle:/in/base.bundle:ro", "/x/ex/out:/out"]
    # Working clone in tmpfs (exec for build tools, size bounded), read-only root fs.
    tmpfs = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--tmpfs"]
    assert tmpfs == [
        "/tmp:size=2g",  # /tmp sized by `tmp_size` (test runners write temp files and uv cache here)
        "/home/agent:rw,mode=1777,size=256m",
        "/work:rw,exec,mode=1777,size=2g",
    ]
    assert cmd[cmd.index("-w") + 1] == "/work"
    # Env as explicit -e flags (no --env-file, no os.environ).
    env = _effective_env(cmd, host_env)
    assert env["TZ"] == "UTC" and env["GH_TOKEN"] == "ghs_SECRET"
    # Secrets never in argv (`ps`, `docker inspect`): only `-e GH_TOKEN`, the value comes from the CLI env.
    assert "ghs_SECRET" not in " ".join(cmd) and "GH_TOKEN" in cmd
    assert "PATH" not in env  # The host PATH would shadow the image binaries
    assert env["HOME"] == "/home/agent"
    # Proxy env only when configured.
    assert env["HTTP_PROXY"] == "http://proxy:8888" and env["HTTPS_PROXY"] == "http://proxy:8888"
    assert env["http_proxy"] == env["https_proxy"] == "http://proxy:8888"
    # Loopback bypasses the proxy (local test servers), in both spellings.
    assert env["NO_PROXY"] == env["no_proxy"] == "localhost,127.0.0.1,::1"
    # Entrypoint script with the base ref, then the agent command.
    assert cmd[cmd.index("--entrypoint") + 1] == "sh"
    i = cmd.index("test/img:1")
    assert cmd[i + 1 :] == ["-c", sandbox.entrypoint_script(), "fabrikant-sandbox", _EX.ref, "claude", "--print"]


def test_realistic_host_env_is_stripped_and_overridden():
    """Real ADR 0050 env (HOME=/root, XDG_*, TMPDIR): in the container the host paths
    must be gone — otherwise HOME points at the read-only root fs and every run
    fails with permission denied."""
    host_env = {
        "HOME": "/root",
        "PATH": "/root/.local/bin:/usr/local/bin:/usr/bin",
        "XDG_CONFIG_HOME": "/root/.config",
        "XDG_CACHE_HOME": "/root/.cache",
        "UV_CACHE_DIR": "/root/.cache/uv",
        "TMPDIR": "/tmp/fabrikant-host",
        "TZ": "UTC",
        "USER": "dom",
    }
    cmd = sandbox.render_docker_cmd(_cfg(proxy_url=""), "s", ["codex"], _EX, host_env)
    env = _effective_env(cmd, host_env)
    assert env["HOME"] == "/home/agent"
    assert env["XDG_CONFIG_HOME"] == "/home/agent/.config"
    assert env["XDG_CACHE_HOME"] == "/home/agent/.cache"
    assert env["TMPDIR"] == "/tmp"
    assert env["UV_CACHE_DIR"] == "/tmp/uv-cache"  # outside /work (the worktree), never bundled
    assert env["TZ"] == "UTC" and env["USER"] == "dom"
    assert "PATH" not in env
    # No host path may end up in the effective env.
    assert not any(str(v).startswith("/root") for v in env.values())


def test_render_docker_cmd_without_proxy_has_no_proxy_env():
    cmd = sandbox.render_docker_cmd(_cfg(proxy_url=""), "s", ["codex"], _EX, {"PATH": "/usr/bin"})
    assert "HTTP_PROXY" not in " ".join(cmd)
    assert "NO_PROXY" not in " ".join(cmd)


def test_stop_container_calls_docker_rm_f(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(
        sandbox.subprocess, "run", lambda *a, **k: calls.append(list(a[0])) or type("R", (), {"returncode": 0})()
    )
    _REAL_STOP_CONTAINER("sid/1")
    assert calls == [["docker", "rm", "-f", sandbox.container_name("sid/1")]]


def test_stop_container_survives_hanging_docker(monkeypatch):
    def hang(*a, **k):
        raise subprocess.TimeoutExpired(a[0], k["timeout"])  # stop_container always sets a timeout

    monkeypatch.setattr(sandbox.subprocess, "run", hang)
    _REAL_STOP_CONTAINER("sid")  # no error: cancel() must not hang on it


def _fake_run(calls, ps_out="a\nb\n", rc=0):
    def run(cmd, **k):
        calls.append(list(cmd))
        return type("R", (), {"returncode": rc, "stdout": ps_out if cmd[1] == "ps" else ""})()

    return run


def test_sweep_removes_labelled_containers(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(sandbox.subprocess, "run", _fake_run(calls))
    assert sandbox.sweep_stale_containers() == 2
    assert calls[0] == ["docker", "ps", "-aq", "--filter", f"label={sandbox.AGENT_LABEL}"]
    assert calls[1] == ["docker", "rm", "-f", "a", "b"]


def test_sweep_nothing_to_remove(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(sandbox.subprocess, "run", _fake_run(calls, ps_out=""))
    assert sandbox.sweep_stale_containers() == 0
    assert len(calls) == 1


def test_sweep_ps_failure_removes_nothing(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(sandbox.subprocess, "run", _fake_run(calls, rc=1))
    assert sandbox.sweep_stale_containers() == 0
    assert len(calls) == 1


@pytest.mark.parametrize("exc", [FileNotFoundError("docker"), subprocess.TimeoutExpired("docker", 1)])
def test_sweep_is_best_effort(monkeypatch, caplog, exc):
    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(sandbox.subprocess, "run", boom)
    assert sandbox.sweep_stale_containers() == 0
    assert "Sandbox-Sweep übersprungen" in caplog.text


def test_render_docker_cmd_mounts_helper_scripts_read_only_at_host_path():
    """Commands call `{fabrikant_home}/scripts/…` by host path: the same path must exist (read-only)
    in the container, otherwise e.g. a sandboxed test step cannot run the CI matrix script."""
    cfg = sandbox.SandboxConfig(image="i", user="1:1", helper_scripts=("/opt/fabrikant/scripts",))
    cmd = sandbox.render_docker_cmd(cfg, "s", ["codex"], _EX, {"PATH": "/usr/bin"})
    mounts = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-v"]
    assert "/opt/fabrikant/scripts:/opt/fabrikant/scripts:ro" in mounts
    assert cmd[cmd.index("-w") + 1] == "/work"


def test_sandbox_config_from_env_points_helper_scripts_at_fabrikant_home(tmp_path, monkeypatch):
    (tmp_path / "scripts").mkdir()
    monkeypatch.setattr(sandbox, "FABRIKANT_HOME", tmp_path)
    expected = tuple(dict.fromkeys([*(str(p) for p in config.shipped_scripts_dirs()), str(tmp_path / "scripts")]))
    assert sandbox.SandboxConfig.from_env({}).helper_scripts == expected


def test_sandbox_config_without_helper_scripts_dir_mounts_nothing(tmp_path, monkeypatch):
    """No `scripts/` under FABRIKANT_HOME (installed wheel): no `-v`, docker would create the directory."""
    monkeypatch.setattr(sandbox, "FABRIKANT_HOME", tmp_path)
    monkeypatch.setattr(config, "SCRIPTS_DIR", tmp_path / "missing")
    monkeypatch.setattr(config, "_CHECKOUT_ROOT", tmp_path)  # installed-wheel layout: no checkout scripts/
    cfg = sandbox.SandboxConfig.from_env({})
    assert cfg.helper_scripts == ()
    cmd = sandbox.render_docker_cmd(cfg, "s", ["codex"], _EX, {"PATH": "/usr/bin"})
    assert not any(m.startswith(str(tmp_path)) for m in (cmd[i + 1] for i, a in enumerate(cmd) if a == "-v"))


def test_render_docker_cmd_labels_container():
    cmd = sandbox.render_docker_cmd(_cfg(), "s", ["codex"], _EX, {"PATH": "/usr/bin"})
    assert cmd[cmd.index("--label") + 1] == sandbox.AGENT_LABEL


def test_render_docker_cmd_mounts_helper_scripts_read_only():
    cfg = _cfg()
    cfg.helper_scripts = ("/opt/pkg/fabrikant/scripts",)
    cmd = sandbox.render_docker_cmd(cfg, "s", ["codex"], _EX, {})
    mounts = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-v"]
    assert "/opt/pkg/fabrikant/scripts:/opt/pkg/fabrikant/scripts:ro" in mounts
    assert cmd.index("--entrypoint") > cmd.index("/opt/pkg/fabrikant/scripts:/opt/pkg/fabrikant/scripts:ro")


def test_config_from_env_mounts_packaged_scripts_only_if_present(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "FABRIKANT_HOME", tmp_path)  # no FABRIKANT_HOME scripts/
    monkeypatch.setattr(config, "_CHECKOUT_ROOT", tmp_path)  # installed-wheel layout: no checkout scripts/
    assert sandbox.SandboxConfig.from_env({}).helper_scripts == (str(config.SCRIPTS_DIR),)
    monkeypatch.setattr(config, "SCRIPTS_DIR", tmp_path / "missing")
    assert sandbox.SandboxConfig.from_env({}).helper_scripts == ()


# --- git exchange (without Docker: the entrypoint script runs locally with host paths) -----------------


def _sh(cwd: Path, *cmd: str) -> str:
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Worktree with one commit: a.txt, gone.txt, bin.dat (binary)."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _sh(wt, "git", "init", "-q", "-b", "main")
    _sh(wt, "git", "config", "user.name", "t")
    _sh(wt, "git", "config", "user.email", "t@t")
    (wt / "a.txt").write_text("one\n")
    (wt / "gone.txt").write_text("gone\n")
    (wt / "bin.dat").write_bytes(bytes(range(256)))
    (wt / ".gitignore").write_text("ignored.log\n")
    _sh(wt, "git", "add", "-A")
    _sh(wt, "git", "commit", "-q", "-m", "init")
    return wt


def _run_container(ex: sandbox.Exchange, tmp_path: Path, agent: str) -> subprocess.CompletedProcess[bytes]:
    """Run the entrypoint script as in the container — `agent` is an sh snippet in the clone."""
    script = sandbox.entrypoint_script(
        work_dir=str(tmp_path / "container-work"), in_bundle=str(ex.in_bundle), out_dir=str(ex.out_dir)
    )
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    p = subprocess.run(
        ["sh", "-c", script, "fabrikant-sandbox", ex.ref, "sh", "-c", agent], env=env, capture_output=True
    )
    assert b"fabrikant-base" not in p.stdout  # git output goes to stderr, stdout belongs to the agent
    return p


@pytest.mark.parametrize("command", ["true", "mkdir -p .fabrikant-session && echo n > .fabrikant-session/note"])
def test_entrypoint_adds_no_output_of_its_own(repo, tmp_path, command):
    """Git says "Nothing specified, nothing added." for an empty list; it must not end up in a step's stderr."""
    ex = sandbox.prepare_exchange("s-quiet", str(repo))
    p = _run_container(ex, tmp_path, command)
    assert p.returncode == 0
    assert p.stderr == b""
    sandbox.discard_exchange(ex, str(repo))


def _state(wt: Path) -> tuple[str, str, str]:
    return _sh(wt, "git", "rev-parse", "HEAD"), _sh(wt, "git", "diff", "--cached"), _sh(wt, "git", "for-each-ref")


def test_roundtrip_applies_agent_changes_as_uncommitted(repo, tmp_path):
    head, staged, refs = _state(repo)
    ex = sandbox.prepare_exchange("sid-1", str(repo))
    # Clean worktree → the base is the HEAD tree, but shallow (#148): one commit without parents, no history.
    assert ex.base != head.strip()
    assert _sh(repo, "git", "rev-list", "--count", ex.base.strip()) == "1\n"
    assert _sh(repo, "git", "rev-parse", f"{ex.base.strip()}^{{tree}}") == _sh(
        repo, "git", "rev-parse", f"{head.strip()}^{{tree}}"
    )
    agent = (
        "printf 'two\\n' >> a.txt && rm gone.txt && echo new > new.txt && echo x > ignored.log && printf 'agent-out'"
    )
    assert _run_container(ex, tmp_path, agent).returncode == 0
    assert sandbox.finish_exchange(ex, str(repo)) is None
    assert (repo / "a.txt").read_text() == "one\ntwo\n"
    assert not (repo / "gone.txt").exists()
    assert (repo / "new.txt").read_text() == "new\n"
    assert not (repo / "ignored.log").exists()  # ignored files stay in the container
    assert (repo / "bin.dat").read_bytes() == bytes(range(256))
    # HEAD, index and refs unchanged; exchange directory gone.
    assert _state(repo) == (head, staged, refs)
    assert not ex.tmpdir.exists()


def _deep_repo(tmp_path: Path) -> Path:
    """A repo with long history and deleted files (#148): incompressible content per commit,
    old files (the "old secrets") are only in the history, not in the current state."""
    wt = tmp_path / "deep"
    wt.mkdir()
    _sh(wt, "git", "init", "-q", "-b", "main")
    _sh(wt, "git", "config", "user.name", "t")
    _sh(wt, "git", "config", "user.email", "t@t")
    for i in range(20):
        (wt / "current.dat").write_bytes(os.urandom(131072))  # incompressible: delta packing does not help
        (wt / f"secret-{i}.dat").write_bytes(f"secret {i}\n".encode())
        _sh(wt, "git", "add", "-A")
        _sh(wt, "git", "commit", "-q", "-m", f"c{i}")
        if i:
            (wt / f"secret-{i - 1}.dat").unlink()  # the old one is deleted, stays in the history
            _sh(wt, "git", "add", "-A")
            _sh(wt, "git", "commit", "-q", "-m", f"rm{i}")
    return wt


def test_shallow_bundle_of_a_large_repository_ships_no_history(tmp_path):
    """#148: Large repos travel shallow — the current state as one commit, the history (deleted files,
    old secrets) stays on the host. Compared with the old way's full-history bundle."""
    repo = _deep_repo(tmp_path)
    head = _sh(repo, "git", "rev-parse", "HEAD").strip()
    full = tmp_path / "full.bundle"
    _sh(repo, "git", "bundle", "create", "-q", str(full), "HEAD")
    ex = sandbox.prepare_exchange("shallow-big", str(repo))
    try:
        assert ex.in_bundle.stat().st_size * 4 < full.stat().st_size  # state alone << whole history
        clone = tmp_path / "clone"
        clone.mkdir()
        _sh(clone, "git", "init", "-q")  # the bundle content, as in the container: init + fetch of the base ref
        _sh(clone, "git", "fetch", "-q", str(ex.in_bundle), f"+{ex.ref}:refs/heads/base")
        assert _sh(clone, "git", "rev-list", "--count", "refs/heads/base").strip() == "1"  # exactly one commit
        assert (
            _sh(clone, "git", "rev-parse", "refs/heads/base^{tree}").strip()
            == _sh(repo, "git", "rev-parse", f"{head}^{{tree}}").strip()
        )  # the state itself is complete
        listing = _sh(clone, "git", "ls-tree", "-r", "--name-only", "refs/heads/base")
        assert "current.dat" in listing
        assert "secret-0.dat" not in listing  # deleted secrets do not travel along
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_roundtrip_on_a_large_repository_still_exchanges(tmp_path):
    """The shallow way leaves the exchange unchanged: the agent change comes back, refs stay clean."""
    deep = _deep_repo(tmp_path)
    ex = sandbox.prepare_exchange("shallow-rt", str(deep))
    assert _run_container(ex, tmp_path, "echo more >> current.dat && echo new > new.txt").returncode == 0
    assert sandbox.finish_exchange(ex, str(deep)) is None
    assert (deep / "current.dat").read_bytes().endswith(b"more\n")
    assert (deep / "new.txt").read_text() == "new\n"
    assert "refs/fabrikant/sandbox" not in _sh(deep, "git", "for-each-ref")  # cleaned up
    assert not ex.tmpdir.exists()


def test_grafted_exchange_keeps_only_the_history_above_the_merge_base(tmp_path):
    """#148: with origin/main the bundle carries the state plus the history above its merge-base
    with origin/main — the history below (the "old secrets") stays on the host, and
    `git merge-base` / `git diff origin/main...HEAD` work in the clone."""
    repo = _deep_repo(tmp_path)
    _sh(repo, "git", "update-ref", "refs/remotes/origin/main", "HEAD~2")
    full = tmp_path / "full.bundle"
    _sh(repo, "git", "bundle", "create", "-q", str(full), "HEAD")
    ex = sandbox.prepare_exchange("graft-deep", str(repo), ("refs/remotes/origin/main",))
    try:
        assert ex.in_bundle.stat().st_size * 4 < full.stat().st_size  # state + branch << whole history
        clone = tmp_path / "clone"
        clone.mkdir()
        _sh(clone, "git", "init", "-q")  # the bundle content, as in the container: init + fetch
        _sh(
            clone,
            "git",
            "fetch",
            "-q",
            str(ex.in_bundle),
            f"+{ex.ref}:refs/heads/base",
            "+refs/remotes/origin/main:refs/remotes/origin/main",
        )
        _sh(clone, "git", "checkout", "-q", "-b", "work", "refs/heads/base")
        assert _sh(clone, "git", "merge-base", "origin/main", "HEAD").strip()  # not "no merge base"
        assert "current.dat" in _sh(clone, "git", "diff", "--name-only", "origin/main...HEAD")
        # below the merge-base stays out: the clone carries less history than the host
        assert int(_sh(clone, "git", "rev-list", "--count", "HEAD")) < int(
            _sh(repo, "git", "rev-list", "--count", "HEAD")
        )
    finally:
        sandbox.discard_exchange(ex, str(repo))


def _raw_commit(repo: Path, tree: str, parent: str | tuple[str, ...], headers: bytes, message: bytes = b"raw\n") -> str:
    """Write a commit object with arbitrary headers (even ones Git would refuse to create itself)."""
    parents = (parent,) if isinstance(parent, str) else parent
    body = f"tree {tree}\n".encode() + b"".join(f"parent {p}\n".encode() for p in parents) + headers + b"\n" + message
    p = subprocess.run(
        ["git", "hash-object", "-t", "commit", "-w", "--stdin", "--literally"],
        cwd=repo,
        input=body,
        capture_output=True,
        check=True,
    )
    return p.stdout.decode().strip()


def test_rebuilt_commits_keep_author_committer_and_dates(tmp_path):
    """Short exchange with extra refs: rebuilt commits keep the author, committer and both dates."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _sh(wt, "git", "init", "-q", "-b", "main")
    _sh(wt, "git", "config", "user.name", "t")
    _sh(wt, "git", "config", "user.email", "t@t")
    (wt / "a.txt").write_text("a\n")
    _sh(wt, "git", "add", "-A")
    _sh(wt, "git", "commit", "-q", "-m", "base")
    base = _sh(wt, "git", "rev-parse", "HEAD").strip()
    tree = _sh(wt, "git", "rev-parse", f"{base}^{{tree}}").strip()
    extra = _raw_commit(
        wt,
        tree,
        base,
        b"author Extra Author <extra@example.com> 1700000200 +0300\n"
        b"committer Extra Committer <extra-c@example.com> 1700000201 -0400\n",
        b"extra\n",
    )
    state = _raw_commit(
        wt,
        tree,
        base,
        b"author State Author <state@example.com> 1700000000 +0200\n"
        b"committer State Committer <state-c@example.com> 1700000100 -0500\n",
        b"state\n",
    )
    _sh(wt, "git", "update-ref", "refs/remotes/origin/main", extra)
    _sh(wt, "git", "update-ref", "refs/heads/main", state)
    _sh(wt, "git", "reset", "-q", "--hard", state)
    ex = sandbox.prepare_exchange("rebuilt-identities", str(wt), ("refs/remotes/origin/main",))
    try:
        clone = tmp_path / "clone"
        clone.mkdir()
        _sh(clone, "git", "init", "-q")
        _sh(
            clone,
            "git",
            "fetch",
            "-q",
            str(ex.in_bundle),
            f"+{ex.ref}:refs/heads/base",
            "+refs/remotes/origin/main:refs/remotes/origin/main",
        )
        fmt = "--format=%an|%ae|%ad|%cn|%ce|%cd"
        for original, rebuilt in ((state, "refs/heads/base"), (extra, "refs/remotes/origin/main")):
            want = _sh(wt, "git", "show", "-s", fmt, "--date=raw", original).strip()
            got = _sh(clone, "git", "show", "-s", fmt, "--date=raw", rebuilt).strip()
            assert got == want
        assert _sh(clone, "git", "show", "-s", "--format=%an|%cn", "refs/heads/base^").strip() == (
            "fabrikant-sandbox|fabrikant-sandbox"
        )  # the boundary keeps the sandbox identity
    finally:
        sandbox.discard_exchange(ex, str(wt))


def test_rebuilt_commits_fall_back_on_bad_identities_and_keep_non_utf8_names(tmp_path):
    """Unreadable or refused identities fall back to the sandbox part by part; non-UTF-8 names stay."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _sh(wt, "git", "init", "-q", "-b", "main")
    _sh(wt, "git", "config", "user.name", "t")
    _sh(wt, "git", "config", "user.email", "t@t")
    (wt / "a.txt").write_text("a\n")
    _sh(wt, "git", "add", "-A")
    _sh(wt, "git", "commit", "-q", "-m", "base")
    base = _sh(wt, "git", "rev-parse", "HEAD").strip()
    tree = _sh(wt, "git", "rev-parse", f"{base}^{{tree}}").strip()
    commits = [
        _raw_commit(
            wt,
            tree,
            base,
            b"author Bad\xff Name <bad@example.com> 1700000001 +0200\ncommitter C1 <c1@example.com> 1700000002 -0300\n",
        ),
    ]
    for headers in (
        b"author  <still@example.com> 1700000003 +0200\ncommitter C2 <c2@example.com> 1700000004 +0100\n",
        b"author Only Name <> bad +0200\ncommitter C3 <c3@example.com> 1700000006 +0000\n",
        b"author Broken\ncommitter C4 <c4@example.com> 1700000008 +0000\n",
        b"author Name 1700000010 +0000\ncommitter C5 <c5@example.com> 1700000012 +0000\n",
        b"author A <x@y> <x@y> 1700000000 +0000\ncommitter C6 <c6@example.com> 1700000014 +0000\n",
        b"author Zero <z@example.com> 01700000000 +0000\ncommitter C7 <c7@example.com> 1700000016 +0000\n",
        b"author Negative <neg@example.com> -1 +0000\ncommitter C8 <c8@example.com> 1700000018 +0000\n",
        b"author Overflow <over@example.com> 99999999999999999999 +0000\n"
        b"committer C9 <c9@example.com> 1700000020 +0000\n",
    ):
        commits.append(_raw_commit(wt, tree, commits[-1], headers))
    _sh(wt, "git", "update-ref", "refs/remotes/origin/main", base)
    _sh(wt, "git", "update-ref", "refs/heads/main", commits[-1])
    _sh(wt, "git", "reset", "-q", "--hard", commits[-1])
    ex = sandbox.prepare_exchange("bad-identities", str(wt), ("refs/remotes/origin/main",))
    try:
        clone = tmp_path / "clone"
        clone.mkdir()
        _sh(clone, "git", "init", "-q")
        _sh(clone, "git", "fetch", "-q", str(ex.in_bundle), f"+{ex.ref}:refs/heads/base")
        shas = _sh(clone, "git", "log", "--reverse", "--format=%H", "refs/heads/base").split()
        assert len(shas) == len(commits) + 1
        rebuilt = [
            subprocess.run(
                ["git", "show", "-s", "--format=%an|%ae|%ad|%cn|%ce|%cd", "--date=raw", sha],
                cwd=clone,
                capture_output=True,
                check=True,
            ).stdout.strip()
            for sha in shas
        ]
        sandbox_ident = b"fabrikant-sandbox|sandbox@fabrikant.invalid"
        assert rebuilt[0] == sandbox_ident + b"|" + rebuilt[0].split(b"|", 2)[2]  # boundary: sandbox name/email
        assert rebuilt[1] == b"Bad\xff Name|bad@example.com|1700000001 +0200|C1|c1@example.com|1700000002 -0300"
        assert rebuilt[2] == (
            b"fabrikant-sandbox|still@example.com|1700000003 +0200|C2|c2@example.com|1700000004 +0100"
        )
        assert rebuilt[3].split(b"|")[:2] == [b"Only Name", b"sandbox@fabrikant.invalid"]
        assert re.fullmatch(rb"-?\d+ [+-]\d{4}", rebuilt[3].split(b"|")[2])
        assert rebuilt[3].split(b"|")[3:] == [b"C3", b"c3@example.com", b"1700000006 +0000"]
        assert rebuilt[4] == sandbox_ident + b"|" + rebuilt[4].split(b"|", 2)[2]
        assert rebuilt[4].split(b"|")[3:] == [b"C4", b"c4@example.com", b"1700000008 +0000"]
        assert rebuilt[5] == sandbox_ident + b"|" + rebuilt[5].split(b"|", 2)[2]
        assert rebuilt[5].split(b"|")[3:] == [b"C5", b"c5@example.com", b"1700000012 +0000"]
        assert rebuilt[6] == b"A x@y|x@y|1700000000 +0000|C6|c6@example.com|1700000014 +0000"
        valid_date = rb"(?:0|[1-9][0-9]{0,17}) [+-][0-9]{4}"
        for index, original_date in ((7, b"01700000000 +0000"), (8, b"-1 +0000"), (9, b"99999999999999999999 +0000")):
            parts = rebuilt[index].split(b"|")
            assert parts[1] != original_date
            assert re.fullmatch(valid_date, parts[2])
            assert parts[3:] == [
                f"C{index}".encode(),
                f"c{index}@example.com".encode(),
                f"{1700000016 + 2 * (index - 7)} +0000".encode(),
            ]
    finally:
        sandbox.discard_exchange(ex, str(wt))


def test_rebuilt_commit_keeps_encoding_header(tmp_path):
    """A legacy-encoded commit keeps its encoding header, so `%an` and the message render the same."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _sh(wt, "git", "init", "-q", "-b", "main")
    _sh(wt, "git", "config", "user.name", "t")
    _sh(wt, "git", "config", "user.email", "t@t")
    (wt / "a.txt").write_text("a\n")
    _sh(wt, "git", "add", "-A")
    _sh(wt, "git", "commit", "-q", "-m", "base")
    base = _sh(wt, "git", "rev-parse", "HEAD").strip()
    tree = _sh(wt, "git", "rev-parse", f"{base}^{{tree}}").strip()
    encoded = _raw_commit(
        wt,
        tree,
        base,
        b"author J\xf6rg <jorg@example.com> 1700000000 +0000\n"
        b"committer C <c@example.com> 1700000001 +0000\n"
        b"encoding ISO-8859-1\n",
        b"caf\xe9\n",
    )
    _sh(wt, "git", "update-ref", "refs/remotes/origin/main", base)
    _sh(wt, "git", "update-ref", "refs/heads/main", encoded)
    _sh(wt, "git", "reset", "-q", "--hard", encoded)
    ex = sandbox.prepare_exchange("encoding", str(wt), ("refs/remotes/origin/main",))
    try:
        clone = tmp_path / "clone"
        clone.mkdir()
        _sh(clone, "git", "init", "-q")
        _sh(clone, "git", "fetch", "-q", str(ex.in_bundle), f"+{ex.ref}:refs/heads/base")
        fmt = "--format=%an|%ae|%ad|%cn|%ce|%cd|%B"
        want = _sh(wt, "git", "show", "-s", fmt, "--date=raw", encoded)
        got = _sh(clone, "git", "show", "-s", fmt, "--date=raw", "refs/heads/base")
        assert got == want
        raw = subprocess.run(
            ["git", "cat-file", "commit", "refs/heads/base"], cwd=clone, capture_output=True, check=True
        ).stdout
        assert b"encoding ISO-8859-1\n" in raw
        assert b"author J\xf6rg <jorg@example.com>" in raw
    finally:
        sandbox.discard_exchange(ex, str(wt))


def test_rebuilt_merge_with_both_parents_at_boundary_has_one_parent(tmp_path):
    """A `--no-ff` merge whose parents both map to the boundary keeps one parent, tree and message."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _sh(wt, "git", "init", "-q", "-b", "main")
    _sh(wt, "git", "config", "user.name", "t")
    _sh(wt, "git", "config", "user.email", "t@t")
    (wt / "a.txt").write_text("a\n")
    _sh(wt, "git", "add", "-A")
    _sh(wt, "git", "commit", "-q", "-m", "base")
    _sh(wt, "git", "checkout", "-q", "-b", "feature")
    (wt / "a.txt").write_text("feature\n")
    _sh(wt, "git", "commit", "-q", "-am", "feature")
    feature = _sh(wt, "git", "rev-parse", "HEAD").strip()
    _sh(wt, "git", "checkout", "-q", "main")
    _sh(wt, "git", "merge", "-q", "--no-ff", "-m", "merge feature", "feature")
    merge = _sh(wt, "git", "rev-parse", "HEAD").strip()
    merge_tree = _sh(wt, "git", "rev-parse", f"{merge}^{{tree}}").strip()
    merge_message = _sh(wt, "git", "show", "-s", "--format=%B", merge)
    _sh(wt, "git", "update-ref", "refs/remotes/origin/main", merge)
    _sh(wt, "git", "reset", "-q", "--hard", feature)
    ex = sandbox.prepare_exchange("merge-parents", str(wt), ("refs/remotes/origin/main",))
    try:
        clone = tmp_path / "clone"
        clone.mkdir()
        _sh(clone, "git", "init", "-q")
        _sh(
            clone,
            "git",
            "fetch",
            "-q",
            str(ex.in_bundle),
            f"+{ex.ref}:refs/heads/base",
            "+refs/remotes/origin/main:refs/remotes/origin/main",
        )
        fields = _sh(clone, "git", "rev-list", "--parents", "-n", "1", "refs/remotes/origin/main").split()
        assert fields[1:] == [_sh(clone, "git", "rev-parse", "refs/heads/base").strip()]
        assert _sh(clone, "git", "rev-parse", "refs/remotes/origin/main^{tree}").strip() == merge_tree
        assert _sh(clone, "git", "show", "-s", "--format=%B", "refs/remotes/origin/main") == merge_message
    finally:
        sandbox.discard_exchange(ex, str(wt))


def test_exchange_ref_without_merge_base_travels_without_its_history(tmp_path):
    """A ref with no shared history with the state cannot be grafted: it travels as one parentless commit of
    its tree, so files deleted in its history stay on the host. The state stays shallow."""
    repo = tmp_path / "wt"
    repo.mkdir()
    _sh(repo, "git", "init", "-q")
    _sh(repo, "git", "config", "user.name", "t")
    _sh(repo, "git", "config", "user.email", "t@t")
    (repo / "a.txt").write_text("a\n")
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "c0")
    other = tmp_path / "other"
    other.mkdir()
    _sh(other, "git", "init", "-q")
    _sh(other, "git", "config", "user.name", "t")
    _sh(other, "git", "config", "user.email", "t@t")
    (other / "o.txt").write_text("o\n")
    (other / "secret.txt").write_text("s\n")
    _sh(other, "git", "add", "-A")
    _sh(other, "git", "commit", "-q", "-m", "o")
    secret = _sh(other, "git", "rev-parse", "HEAD:secret.txt").strip()
    _sh(other, "git", "rm", "-q", "secret.txt")
    _sh(other, "git", "commit", "-q", "-m", "remove the secret")
    _sh(repo, "git", "fetch", "-q", str(other), "HEAD:refs/remotes/other/main")
    ex = sandbox.prepare_exchange("unrelated", str(repo), ("refs/remotes/other/main",))
    try:
        assert _sh(repo, "git", "rev-list", "--count", ex.base).strip() == "1"  # shallow: no merge-base exists
        clone = tmp_path / "clone"
        clone.mkdir()
        _sh(clone, "git", "init", "-q")
        _sh(
            clone,
            "git",
            "fetch",
            "-q",
            str(ex.in_bundle),
            f"+{ex.ref}:refs/heads/base",
            "+refs/remotes/*:refs/remotes/*",
        )
        assert _sh(clone, "git", "rev-parse", "refs/remotes/other/main^{tree}") == _sh(
            other, "git", "rev-parse", "HEAD^{tree}"
        )  # the tree travels unchanged
        assert _sh(clone, "git", "rev-list", "--count", "refs/remotes/other/main").strip() == "1"
        assert secret not in _sh(clone, "git", "cat-file", "--batch-all-objects", "--batch-check")
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_roundtrip_carries_uncommitted_host_state_without_touching_index(repo, tmp_path):
    (repo / "a.txt").write_text("host-changed\n")
    (repo / "untracked.txt").write_text("from the previous step\n")
    head, staged, _ = _state(repo)
    ex = sandbox.prepare_exchange("sid-2", str(repo))
    assert ex.base != head.strip()  # temporary commit with the host state
    assert _sh(repo, "git", "status", "--porcelain") == " M a.txt\n?? untracked.txt\n"  # index untouched
    agent = "test \"$(cat untracked.txt)\" = 'from the previous step' && echo agent >> a.txt"
    assert _run_container(ex, tmp_path, agent).returncode == 0
    assert sandbox.finish_exchange(ex, str(repo)) is None
    assert (repo / "a.txt").read_text() == "host-changed\nagent\n"
    assert (repo / "untracked.txt").read_text() == "from the previous step\n"
    assert _state(repo)[:2] == (head, staged)


def test_agent_commits_are_collapsed_into_worktree_changes(repo, tmp_path):
    head = _state(repo)[0]
    ex = sandbox.prepare_exchange("sid-3", str(repo))
    agent = "echo c >> a.txt && git -c user.name=a -c user.email=a@a commit -qam agent && echo d > d.txt"
    assert _run_container(ex, tmp_path, agent).returncode == 0
    assert sandbox.finish_exchange(ex, str(repo)) is None
    assert _state(repo)[0] == head
    assert (repo / "a.txt").read_text() == "one\nc\n" and (repo / "d.txt").exists()


def test_failed_agent_keeps_exit_code_and_changes_are_applied(repo, tmp_path):
    ex = sandbox.prepare_exchange("sid-4", str(repo))
    assert _run_container(ex, tmp_path, "echo half >> a.txt; exit 3").returncode == 3
    assert sandbox.finish_exchange(ex, str(repo)) is None
    assert (repo / "a.txt").read_text() == "one\nhalf\n"


def _harness(repo: Path) -> Path:
    """Exchange directory like in relay: locally excluded, with a working copy and local file."""
    h = repo / HARNESS_DIR
    (repo / ".git" / "info" / "exclude").write_text(f"/{HARNESS_DIR}/\n")
    (h / "audit" / "work").mkdir(parents=True)
    (h / HARNESS_LOCAL_FILE).write_text("audit/work/\n")
    (h / "BRIEF.md").write_text("brief\n")
    (h / "audit" / "work" / "clone.txt").write_text("host scratch\n")
    return h


def test_harness_dir_travels_both_ways_but_local_paths_stay(repo, tmp_path):
    h = _harness(repo)
    head, staged, _ = _state(repo)
    assert _sh(repo, "git", "status", "--porcelain") == ""  # only locally ignored
    ex = sandbox.prepare_exchange("sid-h", str(repo))
    assert ex.base != head.strip()  # despite the clean status: the exchange directory travels along
    agent = (
        f'test "$(cat {HARNESS_DIR}/BRIEF.md)" = brief && test ! -e {HARNESS_DIR}/audit/work'
        f" && mkdir -p {HARNESS_DIR}/audit && echo report > {HARNESS_DIR}/audit/AUDIT.md"
        f" && echo evidence > {HARNESS_DIR}/audit/ignored.log"  # the repo's .gitignore does not apply here
        f" && mkdir -p {HARNESS_DIR}/audit/work && echo c > {HARNESS_DIR}/audit/work/scratch"
    )
    assert _run_container(ex, tmp_path, agent).returncode == 0
    assert sandbox.finish_exchange(ex, str(repo)) is None
    assert (h / "audit" / "AUDIT.md").read_text() == "report\n"
    assert (h / "audit" / "ignored.log").read_text() == "evidence\n"
    assert not (h / "audit" / "work" / "scratch").exists()
    assert (h / "audit" / "work" / "clone.txt").read_text() == "host scratch\n"
    assert _state(repo)[:2] == (head, staged)
    assert _sh(repo, "git", "status", "--porcelain") == ""


def test_embedded_repo_in_harness_dir_is_not_carried(repo):
    h = _harness(repo)
    nested = h / "nest"
    nested.mkdir()
    _sh(nested, "git", "init", "-q")
    (nested / "z.txt").write_text("z\n")
    ex = sandbox.prepare_exchange("sid-n", str(repo))
    carried = _sh(repo, "git", "ls-tree", "-r", "--name-only", ex.base, "--", HARNESS_DIR).split()
    assert carried == [f"{HARNESS_DIR}/{HARNESS_LOCAL_FILE}", f"{HARNESS_DIR}/BRIEF.md"]
    sandbox.discard_exchange(ex, str(repo))


def test_embedded_repo_without_commits_is_skipped_in_the_host_exchange(repo, caplog):
    """A nested `git init` without commit must not make the host snapshot fail (#66)."""
    nested = repo / "scratch"
    nested.mkdir()
    _sh(nested, "git", "init", "-q")
    (nested / "x.txt").write_text("x\n")
    with caplog.at_level(logging.WARNING):
        ex = sandbox.prepare_exchange("sid-unborn", str(repo))
    try:
        tree = _sh(repo, "git", "ls-tree", "-r", "--name-only", ex.base).splitlines()
        assert "a.txt" in tree
        assert not any(path.startswith("scratch/") for path in tree)
        assert "scratch" in caplog.text
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_embedded_repo_without_commits_is_skipped_in_the_container(repo, tmp_path):
    """The entrypoint stages everything else and reports the skipped directory (#66)."""
    ex = sandbox.prepare_exchange("sid-unborn-container", str(repo))
    agent = "mkdir -p scratch && git -C scratch init -q && echo x > scratch/x && echo new > fresh.txt"
    p = _run_container(ex, tmp_path, agent)
    assert p.returncode == 0, p.stderr
    assert b"scratch" in p.stderr and b"skipping nested git repository" in p.stderr
    assert sandbox.finish_exchange(ex, str(repo)) is None
    assert (repo / "fresh.txt").read_text() == "new\n"
    assert not (repo / "scratch").exists()


def test_embedded_repo_without_commits_in_harness_dir_is_not_carried(repo, tmp_path):
    """A commit-less nested repo in the carry directory is filtered out before the force-add (#66)."""
    h = _harness(repo)
    ex = sandbox.prepare_exchange("sid-unborn-harness", str(repo))
    try:
        agent = (
            f"mkdir -p {HARNESS_DIR}/nest && git -C {HARNESS_DIR}/nest init -q"
            f" && echo z > {HARNESS_DIR}/nest/z.txt && echo report > {HARNESS_DIR}/report.md"
        )
        p = _run_container(ex, tmp_path, agent)
        assert p.returncode == 0, p.stderr
        assert b"fabrikant-session/nest" in p.stderr
        assert sandbox.finish_exchange(ex, str(repo)) is None
        assert (h / "report.md").read_text() == "report\n"
        assert (h / "BRIEF.md").read_text() == "brief\n"
        assert not (h / "nest").exists()
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_only_embedded_repo_without_commits_in_harness_dir_yields_empty_carry(repo, tmp_path):
    """Filtering out the only carry entry leaves an empty list, which must not fail the force-add (#66)."""
    ex = sandbox.prepare_exchange("sid-unborn-only", str(repo))
    try:
        agent = f"mkdir -p {HARNESS_DIR}/nest && git -C {HARNESS_DIR}/nest init -q && echo x > fresh.txt"
        p = _run_container(ex, tmp_path, agent)
        assert p.returncode == 0, p.stderr
        assert b"fabrikant-session/nest" in p.stderr
        assert sandbox.finish_exchange(ex, str(repo)) is None
        assert (repo / "fresh.txt").read_text() == "x\n"
        assert not (repo / HARNESS_DIR).exists()
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_entrypoint_without_harness_dir_still_returns_changes(repo, tmp_path):
    # No exchange directory (non-relay step): staging the carry paths is a no-op.
    ex = sandbox.prepare_exchange("sid-e", str(repo))
    assert _run_container(ex, tmp_path, "echo new > new.txt").returncode == 0
    assert sandbox.finish_exchange(ex, str(repo)) is None
    assert (repo / "new.txt").read_text() == "new\n"
    assert not (repo / HARNESS_DIR).exists()


def test_no_result_bundle_changes_nothing(repo):
    ex = sandbox.prepare_exchange("sid-5", str(repo))
    assert sandbox.apply_result(ex, str(repo)) is False
    sandbox.discard_exchange(ex, str(repo))
    assert _sh(repo, "git", "status", "--porcelain") == ""
    assert _sh(repo, "git", "for-each-ref", "refs/fabrikant") == ""


def _forge_result_head(ex: sandbox.Exchange, repo: Path, tree_entries: str, parent: str) -> None:
    """Result bundle of a tampered container: commit with an arbitrary tree (mktree),
    bundled as `HEAD` as in the entrypoint — built in a throwaway clone."""
    tree = subprocess.run(
        ["git", "mktree"], cwd=repo, input=tree_entries, check=True, capture_output=True, text=True
    ).stdout.strip()
    commit = _sh(repo, "git", "commit-tree", tree, *(["-p", parent] if parent else []), "-m", "evil").strip()
    forge = ex.tmpdir / "forge"
    _sh(ex.tmpdir, "git", "init", "-q", str(forge))
    _sh(forge, "git", "fetch", "-q", str(repo), commit)
    _sh(forge, "git", "update-ref", "--no-deref", "HEAD", commit)  # no checkout: .GIT in the tree
    _sh(forge, "git", "bundle", "create", "-q", str(ex.result_bundle), "HEAD")


def _blob(repo: Path, text: str) -> str:
    return subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=repo, input=text, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_result_touching_dotgit_is_rejected(repo, tmp_path):
    ex = sandbox.prepare_exchange("sid-6", str(repo))
    hooks = subprocess.run(
        ["git", "mktree"], cwd=repo, input=f"100755 blob {_blob(repo, 'evil')}\tpost-checkout\n",
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip
    entries = f"040000 tree {hooks}\t.GIT\n100644 blob {_blob(repo, 'x')}\ta.txt\n"
    _forge_result_head(ex, repo, entries, ex.base)
    before = _sh(repo, "git", "status", "--porcelain")
    with pytest.raises(sandbox.SandboxError):
        sandbox.apply_result(ex, str(repo))
    assert _sh(repo, "git", "status", "--porcelain") == before
    assert not (repo / ".GIT").exists()
    sandbox.discard_exchange(ex, str(repo))


def test_result_touching_private_harness_dir_is_rejected(repo, tmp_path):
    ex = sandbox.prepare_exchange("sid-9", str(repo))
    checkin = _blob(repo, '{"status": "done"}\n')
    harness = subprocess.run(
        ["git", "mktree"], cwd=repo, input=f"100644 blob {checkin}\tcheckin.json\n",
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip
    entries = f"040000 tree {harness}\t{HARNESS_PRIVATE_DIR}\n100644 blob {_blob(repo, 'x')}\ta.txt\n"
    _forge_result_head(ex, repo, entries, ex.base)
    before = _sh(repo, "git", "status", "--porcelain")
    with pytest.raises(sandbox.SandboxError, match="harness"):
        sandbox.apply_result(ex, str(repo))
    assert _sh(repo, "git", "status", "--porcelain") == before
    assert not (repo / HARNESS_PRIVATE_DIR).exists()
    sandbox.discard_exchange(ex, str(repo))


def test_result_not_descending_from_base_is_rejected(repo):
    ex = sandbox.prepare_exchange("sid-7", str(repo))
    _forge_result_head(ex, repo, f"100644 blob {_blob(repo, 'foreign')}\tforeign.txt\n", "")
    with pytest.raises(sandbox.SandboxError, match="Basis-Commit"):
        sandbox.apply_result(ex, str(repo))
    assert not (repo / "foreign.txt").exists()
    sandbox.discard_exchange(ex, str(repo))


def test_symlinked_result_bundle_is_rejected(repo, tmp_path):
    ex = sandbox.prepare_exchange("sid-8", str(repo))
    secret = tmp_path / "host-secret"
    secret.write_text("secret")
    ex.result_bundle.symlink_to(secret)
    assert "keine reguläre Datei" in str(sandbox.finish_exchange(ex, str(repo)) or "")
    assert not ex.tmpdir.exists()


def test_descend_rejection_is_retryable(repo):
    """The 'does not descend' rejection (history rewrite, e.g. an amend of the base
    commit) is retryable: the worktree state survives untouched, so a fresh session
    can redo the work (issue #296)."""
    head = _state(repo)[0]
    ex = sandbox.prepare_exchange("sid-descend", str(repo))
    # simulate a container result that is not a descendant of the base commit:
    # amend the base commit with a tree change (the classic agent history-rewrite) —
    # the amended commit is a new root, not a descendant of the temporary base
    (repo / "a.txt").write_text("rewritten\n")
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "--amend", "--no-edit")
    _sh(repo, "git", "bundle", "create", str(ex.result_bundle), "HEAD")
    _sh(repo, "git", "reset", "-q", "--hard", head.strip())  # host worktree state back
    with pytest.raises(sandbox.SandboxResultRejected) as ei:
        sandbox.apply_result(ex, str(repo))
    assert ei.value.retryable is True
    sandbox.discard_exchange(ex, str(repo))


def _container_clone(ex: sandbox.Exchange, repo: Path, tmp_path: Path) -> Path:
    """A container-like clone (#581): the exchange base as `fabrikant-base`/`work`, plus the
    remote's real history (`origin`, as after `git fetch origin` inside the sandbox)."""
    clone = tmp_path / "container"
    _sh(tmp_path, "git", "clone", "-q", str(repo), str(clone))
    _sh(clone, "git", "config", "user.name", "agent")
    _sh(clone, "git", "config", "user.email", "agent@x")
    _sh(clone, "git", "fetch", "-q", str(repo), f"+{ex.ref}:refs/heads/fabrikant-base")
    _sh(clone, "git", "checkout", "-q", "-b", "work", "fabrikant-base")
    return clone


def _bundle_container_result(ex: sandbox.Exchange, clone: Path) -> None:
    """The entrypoint's result step: commit everything, bundle `fabrikant-base..HEAD`."""
    _sh(clone, "git", "add", "-A")
    _sh(clone, "git", "commit", "-q", "--allow-empty", "-m", "fabrikant-sandbox: result")
    _sh(clone, "git", "bundle", "create", "-q", str(ex.result_bundle), "fabrikant-base..HEAD")


_PR_REF = "refs/heads/feat/x"


def _prepare_pr_exchange(repo: Path, tmp_path: Path, sid: str, result_refs: tuple[str, ...]):
    """A PR branch `feat/x` on the host (one commit on main), the exchange from main and a
    container clone that checked out the PR branch (#581)."""
    _sh(repo, "git", "checkout", "-q", "-b", "feat/x")
    (repo / "pr.txt").write_text("pr\n")
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "pr work")
    _sh(repo, "git", "checkout", "-q", "main")
    ex = sandbox.prepare_exchange(sid, str(repo), result_refs=result_refs)
    clone = _container_clone(ex, repo, tmp_path)
    _sh(clone, "git", "checkout", "-q", "-b", "feat/x", "origin/feat/x")
    (clone / "fix.txt").write_text("fix\n")
    _sh(clone, "git", "add", "-A")
    return ex, clone


def _assert_rejected(ex: sandbox.Exchange, repo: Path) -> None:
    with pytest.raises(sandbox.SandboxResultRejected) as ei:
        sandbox.apply_result(ex, str(repo))
    assert ei.value.retryable is True
    assert not (repo / "fix.txt").exists()


def test_result_on_named_pr_branch_is_accepted(repo, tmp_path):
    """#581: the agent checks out the PR branch the step named (`result_refs`) and commits on it —
    the result descends from that anchor, not from the shallow base, and is accepted."""
    ex, clone = _prepare_pr_exchange(repo, tmp_path, "sid-pr", (_PR_REF, "refs/heads/unknown"))
    try:
        _sh(clone, "git", "commit", "-q", "-m", "fix(x): review fix")
        _bundle_container_result(ex, clone)
        assert len(ex.anchors) == 1  # the unknown ref is skipped
        assert sandbox.apply_result(ex, str(repo)) is True
        assert (repo / "fix.txt").read_text() == "fix\n"
        assert (repo / "pr.txt").read_text() == "pr\n"
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_result_on_pr_branch_without_anchor_is_rejected(repo, tmp_path):
    """Without `result_refs` ADR 0054's rule holds unchanged: only descendants of the base count."""
    ex, clone = _prepare_pr_exchange(repo, tmp_path, "sid-pr-none", ())
    try:
        _sh(clone, "git", "commit", "-q", "-m", "fix(x): review fix")
        _bundle_container_result(ex, clone)
        _assert_rejected(ex, repo)
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_amend_of_anchor_is_rejected(repo, tmp_path):
    """Rewriting the named PR head (amend) leaves its history although every other commit stays real."""
    ex, clone = _prepare_pr_exchange(repo, tmp_path, "sid-pr-amend", (_PR_REF,))
    try:
        _sh(clone, "git", "commit", "-q", "--amend", "--no-edit")
        _bundle_container_result(ex, clone)
        _assert_rejected(ex, repo)
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_result_ending_on_unnamed_main_is_rejected(repo, tmp_path):
    """A result ending on a host branch the step did not name (here main) would silently revert the
    worktree state (the uncommitted `local`) — it is rejected retryably, the worktree stays."""
    (repo / "a.txt").write_text("local\n")  # uncommitted worktree change → base tree ≠ main
    ex = sandbox.prepare_exchange("sid-main", str(repo), result_refs=(_PR_REF,))
    try:
        clone = _container_clone(ex, repo, tmp_path)
        _sh(clone, "git", "checkout", "-q", "main")
        _bundle_container_result(ex, clone)
        _assert_rejected(ex, repo)
        assert (repo / "a.txt").read_text() == "local\n"
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_amend_of_grafted_base_is_rejected(tmp_path):
    """#581: a rewrite of a grafted (non-root) base is rejected even though the rebuilt chain
    sits on the bundled real history (`origin/main`)."""
    repo = _deep_repo(tmp_path)
    _sh(repo, "git", "update-ref", "refs/remotes/origin/main", "HEAD~2")
    ex = sandbox.prepare_exchange("sid-graft-amend", str(repo), ("refs/remotes/origin/main",))
    try:
        clone = _container_clone(ex, repo, tmp_path)
        (clone / "amended.txt").write_text("x\n")
        _sh(clone, "git", "add", "-A")
        _sh(clone, "git", "commit", "-q", "--amend", "--no-edit")
        _sh(clone, "git", "bundle", "create", "-q", str(ex.result_bundle), "fabrikant-base..HEAD")
        with pytest.raises(sandbox.SandboxResultRejected) as ei:
            sandbox.apply_result(ex, str(repo))
        assert ei.value.retryable is True
        assert not (repo / "amended.txt").exists()
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_result_merging_main_records_merge_parent_for_the_host_commit(repo, tmp_path):
    """A sandbox result that merged main into the PR branch keeps the merge on the host commit: its second
    parent is main, and the push policy judges only the run's own change after the merge."""
    _sh(repo, "git", "checkout", "-q", "-b", "feat/x")
    (repo / "pr.txt").write_text("pr\n")
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "pr work")
    pr = _sh(repo, "git", "rev-parse", "HEAD").strip()
    _sh(repo, "git", "checkout", "-q", "main")
    (repo / ".github/workflows").mkdir(parents=True)
    (repo / ".github/workflows/ci.yml").write_text("on: push\n")
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "ci")
    main = _sh(repo, "git", "rev-parse", "HEAD").strip()
    _sh(repo, "git", "update-ref", "refs/remotes/origin/main", main)
    _sh(repo, "git", "update-ref", "refs/remotes/origin/feat/x", pr)
    _sh(repo, "git", "checkout", "-q", "feat/x")
    ex = sandbox.prepare_exchange("sid-merge", str(repo), result_refs=(_PR_REF,))
    try:
        clone = _container_clone(ex, repo, tmp_path)
        _sh(clone, "git", "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
        _sh(clone, "git", "checkout", "-q", "-B", "feat/x", "origin/feat/x")
        _sh(clone, "git", "merge", "-q", "--no-edit", "origin/main")
        workflow = clone / ".github/workflows/ci.yml"
        workflow.write_text(workflow.read_text() + "jobs: {}\n")
        _bundle_container_result(ex, clone)
        result_tree = _sh(clone, "git", "rev-parse", "HEAD^{tree}").strip()
        assert sandbox.apply_result(ex, str(repo)) is True
        assert _sh(repo, "git", "rev-parse", "HEAD").strip() == pr
        assert (repo / ".git" / "MERGE_HEAD").read_text() == f"{main}\n"
        _sh(repo, "git", "add", "-A")
        _sh(repo, "git", "commit", "-q", "-m", "ci: add jobs")
        head = _sh(repo, "git", "rev-parse", "HEAD").strip()
        assert _sh(repo, "git", "rev-list", "--parents", "-n", "1", head).split() == [head, pr, main]
        assert _sh(repo, "git", "rev-parse", "HEAD^{tree}").strip() == result_tree
        assert not (repo / ".git" / "MERGE_HEAD").exists()
        plan = pushpolicy.plan_push(repo, "feat/x", tracked=True)
        assert plan.merged == (main,) and plan.net == (".github/workflows/ci.yml",)
        needs = pushpolicy.PushNeedsDecision(plan, plan.net, pushpolicy.PushPolicy())
        subject, _ = git_push.subject_from_plan(needs)
        assert subject["base_sha"] == pr and subject["merged"] == [main]
        changed = [ln for ln in subject["patch"].splitlines() if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]
        assert changed == ["+jobs: {}"]
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_apply_result_merge_parent_then_gate_fix_commit_round_clears_merge_state(repo, tmp_path):
    """A gate-fix session that merged a published branch leaves MERGE_HEAD from apply_result; commit_round
    clears it before its partial `git commit -- <paths>`, which git refuses while a merge is in progress."""
    _sh(repo, "git", "checkout", "-q", "-b", "feat/x")
    (repo / "pr.txt").write_text("pr\n")
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "pr work")
    pr = _sh(repo, "git", "rev-parse", "HEAD").strip()
    _sh(repo, "git", "checkout", "-q", "main")
    (repo / "main.txt").write_text("main\n")
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "main work")
    main = _sh(repo, "git", "rev-parse", "HEAD").strip()
    _sh(repo, "git", "update-ref", "refs/remotes/origin/main", main)
    _sh(repo, "git", "update-ref", "refs/remotes/origin/feat/x", pr)
    _sh(repo, "git", "checkout", "-q", "feat/x")
    ex = sandbox.prepare_exchange("sid-merge-gate-fix", str(repo), result_refs=(_PR_REF,))
    try:
        clone = _container_clone(ex, repo, tmp_path)
        _sh(clone, "git", "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
        _sh(clone, "git", "checkout", "-q", "-B", "feat/x", "origin/feat/x")
        _sh(clone, "git", "merge", "-q", "--no-edit", "origin/main")
        (clone / "fix.txt").write_text("fix\n")
        _bundle_container_result(ex, clone)
        assert sandbox.apply_result(ex, str(repo)) is True
        assert (repo / ".git" / "MERGE_HEAD").read_text() == f"{main}\n"
        changed, committed = commit_round({"workdir": str(repo)}, {"name": "test"}, "test", 1)
        assert committed is True and {"fix.txt", "main.txt"} <= set(changed)
        assert not (repo / ".git" / "MERGE_HEAD").exists()
        head = _sh(repo, "git", "rev-parse", "HEAD").strip()
        assert _sh(repo, "git", "rev-list", "--parents", "-n", "1", head).split() == [head, pr]
        assert _sh(repo, "git", "show", "--format=", "--name-only", "HEAD").splitlines() == ["fix.txt", "main.txt"]
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_result_merge_parents_are_deduped_filtered_and_ordered(repo, tmp_path):
    tree = _sh(repo, "git", "rev-parse", "HEAD^{tree}").strip()
    head = _sh(repo, "git", "rev-parse", "HEAD").strip()
    base = _sh(repo, "git", "commit-tree", tree, "-m", "base").strip()
    anchor = _sh(repo, "git", "commit-tree", tree, "-p", head, "-m", "P").strip()
    _sh(repo, "git", "checkout", "-q", "--detach", anchor)
    m1 = _sh(repo, "git", "commit-tree", tree, "-p", anchor, "-m", "M1").strip()
    m2 = _sh(repo, "git", "commit-tree", tree, "-p", m1, "-m", "M2").strip()
    _sh(repo, "git", "update-ref", "refs/remotes/origin/m1", m1)
    _sh(repo, "git", "update-ref", "refs/remotes/origin/m2", m2)
    q1 = _sh(repo, "git", "commit-tree", tree, "-p", anchor, "-p", m1, "-p", base, "-p", anchor, "-m", "q1").strip()
    q2 = _sh(repo, "git", "commit-tree", tree, "-p", q1, "-p", m2, "-p", m1, "-m", "q2").strip()
    result = _sh(repo, "git", "commit-tree", tree, "-p", q2, "-m", "result").strip()
    ex = sandbox.Exchange(tmpdir=tmp_path, base=base, ref="refs/fabrikant/sandbox/direct", anchors=(anchor,))
    _sh(repo, "git", "update-ref", ex.result_ref, result)

    assert sandbox._result_merge_parents(ex, str(repo)) == (m1, m2)
    sandbox._record_merges(str(repo), (m1, m2))
    assert (repo / ".git" / "MERGE_HEAD").read_text() == f"{m1}\n{m2}\n"


def test_result_merge_parents_without_new_commits_or_merges_is_empty(repo, tmp_path):
    tree = _sh(repo, "git", "rev-parse", "HEAD^{tree}").strip()
    base = _sh(repo, "git", "commit-tree", tree, "-m", "base").strip()
    anchor = _sh(repo, "git", "commit-tree", tree, "-p", _sh(repo, "git", "rev-parse", "HEAD").strip(), "-m", "P")
    ex = sandbox.Exchange(tmpdir=tmp_path, base=base, ref="refs/fabrikant/sandbox/empty", anchors=(anchor.strip(),))
    _sh(repo, "git", "update-ref", ex.result_ref, anchor.strip())
    assert sandbox._result_merge_parents(ex, str(repo)) == ()  # no commits above the anchors

    root = _sh(repo, "git", "commit-tree", tree, "-m", "root").strip()
    ex_root = sandbox.Exchange(tmpdir=tmp_path, base=base, ref="refs/fabrikant/sandbox/root")
    _sh(repo, "git", "update-ref", ex_root.result_ref, root)
    assert sandbox._result_merge_parents(ex_root, str(repo)) == ()  # parentless result: nothing to merge


def test_result_merge_with_unpublished_parent_is_flattened_and_still_policy_checked(repo, tmp_path):
    """A merge parent not published on the remote must not become ``MERGE_HEAD``: its changes stay the run's
    own change, so protected-path checks still refuse them instead of publishing its ancestry."""
    _sh(repo, "git", "checkout", "-q", "-b", "feat/x")
    (repo / "pr.txt").write_text("pr\n")
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "pr work")
    pr = _sh(repo, "git", "rev-parse", "HEAD").strip()
    _sh(repo, "git", "update-ref", "refs/remotes/origin/feat/x", pr)
    ex = sandbox.prepare_exchange("sid-unpublished-merge", str(repo), result_refs=(_PR_REF,))
    try:
        clone = _container_clone(ex, repo, tmp_path)
        _sh(clone, "git", "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
        _sh(clone, "git", "checkout", "-q", "-B", "side", "fabrikant-base")
        (clone / ".github/workflows").mkdir(parents=True)
        (clone / ".github/workflows/ci.yml").write_text("on: push\n")
        _sh(clone, "git", "add", "-A")
        _sh(clone, "git", "commit", "-q", "-m", "unpublished side commit")
        _sh(clone, "git", "checkout", "-q", "-B", "feat/x", "origin/feat/x")
        _sh(clone, "git", "merge", "-q", "--no-edit", "--allow-unrelated-histories", "side")
        _bundle_container_result(ex, clone)

        assert sandbox.apply_result(ex, str(repo)) is True
        assert not (repo / ".git" / "MERGE_HEAD").exists()
        _sh(repo, "git", "add", "-A")
        _sh(repo, "git", "commit", "-q", "-m", "ci: add workflow")
        head = _sh(repo, "git", "rev-parse", "HEAD").strip()
        assert _sh(repo, "git", "rev-list", "--parents", "-n", "1", head).split() == [head, pr]
        plan = pushpolicy.plan_push(repo, "feat/x", tracked=True)
        assert plan.merged == () and plan.net == (".github/workflows/ci.yml",)
        policy = pushpolicy.PushPolicy.from_spec(
            {"protected_paths": [{"paths": [".github/workflows/"], "action": "block"}]}
        )
        with pytest.raises(pushpolicy.PushBlocked):
            pushpolicy.evaluate(
                pushpolicy.PushContext(policy, {}, None),
                pushpolicy.PushSubject("feat/x", frozenset(plan.net), frozenset(plan.history)),
            )
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_result_merge_parents_do_not_walk_outside_accepted_ancestry(repo, tmp_path):
    """When the result's first parent is outside the base/anchor ancestry, the walk stops there instead of
    recording historical merge parents of that branch (e.g. main's past merges)."""
    tree = _sh(repo, "git", "rev-parse", "HEAD^{tree}").strip()
    head = _sh(repo, "git", "rev-parse", "HEAD").strip()
    base = _sh(repo, "git", "commit-tree", tree, "-m", "base").strip()
    anchor = _sh(repo, "git", "commit-tree", tree, "-p", head, "-m", "anchor").strip()
    side = _sh(repo, "git", "commit-tree", tree, "-p", head, "-m", "side").strip()
    main = _sh(repo, "git", "commit-tree", tree, "-p", head, "-p", side, "-m", "historical main merge").strip()
    result = _sh(repo, "git", "commit-tree", tree, "-p", main, "-p", anchor, "-m", "result").strip()
    _sh(repo, "git", "update-ref", "refs/remotes/origin/side", side)
    _sh(repo, "git", "update-ref", "refs/remotes/origin/main", main)
    ex = sandbox.Exchange(tmpdir=tmp_path, base=base, ref="refs/fabrikant/sandbox/outside", anchors=(anchor,))
    _sh(repo, "git", "update-ref", ex.result_ref, result)

    assert sandbox._result_merge_parents(ex, str(repo)) == ()


def test_result_merge_parents_stop_at_published_result_head(repo, tmp_path):
    """A fast-forward onto published main records nothing: main's historical merge parents are not the result's."""
    tree = _sh(repo, "git", "rev-parse", "HEAD^{tree}").strip()
    head = _sh(repo, "git", "rev-parse", "HEAD").strip()
    side = _sh(repo, "git", "commit-tree", tree, "-p", head, "-m", "side").strip()
    main = _sh(repo, "git", "commit-tree", tree, "-p", head, "-p", side, "-m", "historical main merge").strip()
    _sh(repo, "git", "update-ref", "refs/remotes/origin/side", side)
    _sh(repo, "git", "update-ref", "refs/remotes/origin/main", main)
    ex = sandbox.Exchange(tmpdir=tmp_path, base=head, ref="refs/fabrikant/sandbox/main-ff")
    _sh(repo, "git", "update-ref", ex.result_ref, main)

    assert sandbox._result_merge_parents(ex, str(repo)) == ()


def test_apply_result_clears_stale_merge_state(repo, tmp_path):
    """A result that does not make a merge consumes/clears any stale merge state from an earlier result."""
    ex = sandbox.prepare_exchange("sid-stale-merge", str(repo))
    try:
        for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
            (repo / ".git" / name).write_text("stale\n", encoding="ascii")
        assert sandbox.apply_result(ex, str(repo)) is False
        assert not any((repo / ".git" / name).exists() for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"))

        assert _run_container(ex, tmp_path, "echo new > new.txt").returncode == 0
        for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
            (repo / ".git" / name).write_text("stale\n", encoding="ascii")
        assert sandbox.apply_result(ex, str(repo)) is True
        assert not any((repo / ".git" / name).exists() for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"))
        assert (repo / "new.txt").read_text() == "new\n"
    finally:
        sandbox.discard_exchange(ex, str(repo))


@pytest.mark.parametrize("path", [".git/config", "sub/.GIT/hooks/x", ".Git"])
def test_reject_unsafe_paths(path):
    with pytest.raises(sandbox.SandboxError):
        sandbox._reject_unsafe_paths(["ok.txt", path])


def test_reject_unsafe_paths_allows_lookalikes():
    sandbox._reject_unsafe_paths(
        [
            ".gitignore",
            ".github/workflows/ci.yml",
            "a/.gitkeep",
            f"{HARNESS_PRIVATE_DIR}-evil/x",
            f"sub/{HARNESS_PRIVATE_DIR}",
        ]
    )


def test_effective_user_defaults(monkeypatch):
    """Explicit > host uid:gid > (as root) unprivileged user."""
    assert sandbox.SandboxConfig(user="7:8").effective_user == "7:8"
    monkeypatch.setattr(sandbox.os, "getuid", lambda: 1234)
    monkeypatch.setattr(sandbox.os, "getgid", lambda: 4321)
    assert sandbox.SandboxConfig().effective_user == "1234:4321"
    monkeypatch.setattr(sandbox.os, "getuid", lambda: 0)
    assert sandbox.SandboxConfig().effective_user == sandbox.UNPRIVILEGED_USER


def test_docker_cli_env_adds_daemon_vars_but_not_to_container():
    host = {"DOCKER_HOST": "unix:///run/user/1000/docker.sock", "XDG_RUNTIME_DIR": "/run/user/1000", "SECRET": "x"}
    cli_env = sandbox.docker_cli_env({"TZ": "UTC"}, host)
    assert cli_env == {"TZ": "UTC", "DOCKER_HOST": host["DOCKER_HOST"], "XDG_RUNTIME_DIR": "/run/user/1000"}
    # ... and do not land in the container: `render_docker_cmd` only gets the scrubbed env.
    cmd = sandbox.render_docker_cmd(_cfg(), "s", ["a"], _EX, {"TZ": "UTC"})
    assert "DOCKER_HOST" not in " ".join(cmd)


def test_prepare_exchange_requires_worktree_root(repo):
    sub = repo / "sub"
    sub.mkdir()
    with pytest.raises(sandbox.SandboxError, match="Worktree-Wurzel"):
        sandbox.prepare_exchange("sid-sub", str(sub))
    assert _sh(repo, "git", "for-each-ref", "refs/fabrikant") == ""


def test_finish_exchange_stops_container_before_reading(repo, _no_real_docker):
    ex = sandbox.prepare_exchange("sid-stop", str(repo))
    assert sandbox.finish_exchange(ex, str(repo)) is None
    assert _no_real_docker == ["sid-stop"]


def test_finish_exchange_reports_oserror_instead_of_raising(repo, monkeypatch):
    ex = sandbox.prepare_exchange("sid-os", str(repo))
    (ex.out_dir / sandbox.RESULT_BUNDLE_NAME).write_bytes(b"x")

    def boom(*a, **k):
        raise PermissionError("nope")

    monkeypatch.setattr(sandbox, "apply_result", boom)
    assert "nope" in str(sandbox.finish_exchange(ex, str(repo)) or "")
    assert not ex.tmpdir.exists()


def test_stop_exchange_without_session_and_stop_errors(repo, tmp_path):
    no_session = sandbox.Exchange(tmpdir=tmp_path / "no-session", base="", ref="refs/x")
    assert sandbox.stop_exchange(no_session) is None
    ex = sandbox.Exchange(tmpdir=tmp_path / "stop-err", base="", ref="refs/y", session_id="sid")
    error = sandbox.stop_exchange(ex, lambda sid: (_ for _ in ()).throw(OSError("down")))
    assert isinstance(error, sandbox.SandboxError) and "down" in str(error)
    rejected = sandbox.stop_exchange(ex, lambda sid: (_ for _ in ()).throw(sandbox.SandboxError("refused")))
    assert isinstance(rejected, sandbox.SandboxError) and "refused" in str(rejected)


def test_finish_exchange_unexpected_stop_error_still_discards(repo):
    ex = sandbox.prepare_exchange("sid-stop-boom", str(repo))
    with pytest.raises(RuntimeError, match="boom"):
        sandbox.finish_exchange(ex, str(repo), stop=lambda sid: (_ for _ in ()).throw(RuntimeError("boom")))
    assert not ex.tmpdir.exists()


def test_apply_result_apply_failure_leaves_worktree_and_merge_state_unchanged(repo, tmp_path):
    """A host apply that fails (conflict with a local change) rolls back the pending merge state and
    leaves the worktree exactly as before the takeover; the exchange is dropped by finish_host."""
    ex = sandbox.prepare_exchange("sid-apply-fail", str(repo))
    clone = _container_clone(ex, repo, tmp_path)
    (clone / "a.txt").write_text("agent\n")
    _bundle_container_result(ex, clone)
    for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
        (repo / ".git" / name).write_text("stale\n", encoding="ascii")
    (repo / "a.txt").write_text("local\n")  # conflicts with the result patch (base: one)
    before = _sh(repo, "git", "status", "--porcelain")
    error = sandbox.finish_host(ex, str(repo))
    assert isinstance(error, sandbox.SandboxError)
    assert (repo / "a.txt").read_text() == "local\n"
    assert _sh(repo, "git", "status", "--porcelain") == before
    for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
        assert (repo / ".git" / name).read_text(encoding="ascii") == "stale\n"
    assert not ex.tmpdir.exists()
    assert _sh(repo, "git", "for-each-ref", "refs/fabrikant") == ""


def test_result_with_symlink_is_rejected(repo):
    ex = sandbox.prepare_exchange("sid-link", str(repo))
    _forge_result_head(ex, repo, f"120000 blob {_blob(repo, '/root/.config/fabrikant/fabrikant.env')}\tlink\n", ex.base)
    with pytest.raises(sandbox.SandboxError, match="Symlink"):
        sandbox.apply_result(ex, str(repo))
    assert not (repo / "link").exists() and not (repo / "link").is_symlink()
    sandbox.discard_exchange(ex, str(repo))


def test_result_with_gitlink_is_rejected(repo):
    ex = sandbox.prepare_exchange("sid-sub2", str(repo))
    _forge_result_head(ex, repo, f"160000 commit {ex.base}\tsubmod\n", ex.base)
    with pytest.raises(sandbox.SandboxError, match="Submodule"):
        sandbox.apply_result(ex, str(repo))
    sandbox.discard_exchange(ex, str(repo))


def test_oversized_bundle_and_patch_are_rejected(repo, monkeypatch):
    ex = sandbox.prepare_exchange("sid-big", str(repo))
    _forge_result_head(ex, repo, f"100644 blob {_blob(repo, 'x' * 100)}\ta.txt\n", ex.base)
    monkeypatch.setattr(sandbox, "MAX_BUNDLE_BYTES", 10)
    with pytest.raises(sandbox.SandboxError, match="Bundle|bundle"):
        sandbox.apply_result(ex, str(repo))
    monkeypatch.setattr(sandbox, "MAX_BUNDLE_BYTES", 10**9)
    monkeypatch.setattr(sandbox, "MAX_PATCH_BYTES", 10)
    with pytest.raises(sandbox.SandboxError, match="Patch zu groß"):
        sandbox.apply_result(ex, str(repo))
    assert (repo / "a.txt").read_text() == "one\n"  # nothing applied
    sandbox.discard_exchange(ex, str(repo))


def test_parse_raw_diff():
    raw = ":100644 120000 aaa bbb M\0a.txt\0:000000 100755 000 ccc A\0sub/run.sh\0"
    assert sandbox._parse_raw_diff(raw) == [("120000", "a.txt"), ("100755", "sub/run.sh")]


# ── Shell steps in the sandbox (run_shell) ──
def _local_container(monkeypatch, tmp_path: Path) -> None:
    """Replace `docker run` with the entrypoint script on the host (same argv tail)."""

    def render(cfg, session_id, agent_cmd, ex, env, shell=None):
        script = sandbox.entrypoint_script(
            work_dir=str(tmp_path / "container-work"), in_bundle=str(ex.in_bundle), out_dir=str(ex.out_dir)
        )
        return ["sh", "-c", script, "fabrikant-sandbox", ex.ref, *agent_cmd]

    monkeypatch.setattr(sandbox, "render_docker_cmd", render)
    monkeypatch.setattr(sandbox, "docker_cli_env", lambda env: {**os.environ, **env, "GIT_CONFIG_NOSYSTEM": "1"})


def test_entrypoint_restores_sigint_and_sigquit_for_the_agent(repo, tmp_path):
    """A background command in a non-interactive shell inherits SIG_IGN for INT/QUIT; the agent must
    see the default handlers instead so Ctrl+C-style signals and `kill -INT` work inside the sandbox."""
    ex = sandbox.prepare_exchange("sid-signals", str(repo))
    agent = (
        "python3 -c 'import signal; "
        "print(signal.getsignal(signal.SIGINT) is signal.default_int_handler, "
        "signal.getsignal(signal.SIGQUIT) is signal.SIG_DFL)'"
    )
    try:
        p = _run_container(ex, tmp_path, agent)
        assert p.returncode == 0, p.stderr
        assert p.stdout.strip() == b"True True"
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_entrypoint_starts_agent_without_default_signal_when_env_lacks_it(repo, tmp_path):
    """Images with an older env (no --default-signal) still run the command and keep its exit code."""
    real_env = shutil.which("env")
    assert real_env is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_env = bin_dir / "env"
    fake_env.write_text(
        f'#!/bin/sh\ncase "$1" in --default-signal=*) exit 125 ;; esac\nexec {shlex.quote(real_env)} "$@"\n'
    )
    fake_env.chmod(0o755)
    ex = sandbox.prepare_exchange("sid-old-env", str(repo))
    script = sandbox.entrypoint_script(
        work_dir=str(tmp_path / "container-work"), in_bundle=str(ex.in_bundle), out_dir=str(ex.out_dir)
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    try:
        p = subprocess.run(
            ["sh", "-c", script, "fabrikant-sandbox", ex.ref, "sh", "-c", "printf 'ran'; exit 7"],
            env=env,
            capture_output=True,
        )
        assert p.returncode == 7, p.stderr
        assert p.stdout == b"ran"
    finally:
        sandbox.discard_exchange(ex, str(repo))


def test_entrypoint_ref_writing_commands_carry_an_identity():
    """Without one, git blocks about 5 s per ref update in a sandbox without network. Only the rendered text
    can show it: on a host whose name resolves, a missing identity goes unnoticed."""
    script = sandbox.entrypoint_script()
    writes = re.findall(r"\bgit\b((?:\s+-c\s+\S+|\s+\\\n)*)\s+(fetch|checkout|commit)\b", script)
    assert sorted(command for _, command in writes) == ["checkout", "commit", "fetch", "fetch"]
    assert all("user.name=" in options and "user.email=" in options for options, _ in writes)


def test_run_shell_runs_in_subdir_with_origin_main_and_returns_changes(repo, tmp_path, monkeypatch):
    (repo / "pkg").mkdir()
    (repo / "pkg" / "m.py").write_text("x = 1\n")
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "pkg")
    _sh(repo, "git", "update-ref", "refs/remotes/origin/main", "HEAD~1")
    _local_container(monkeypatch, tmp_path)
    cmd = (
        'git rev-parse -q --verify origin/main >/dev/null && echo "base ok" && basename "$PWD" && echo fmt > fixed.txt'
    )
    p = sandbox.run_shell("shell-t1", cmd, str(repo / "pkg"), {}, timeout=60)
    assert p.returncode == 0, p.stderr
    assert p.stdout.splitlines() == ["base ok", "pkg"]  # origin/main in the clone, cwd = subdirectory
    assert (repo / "pkg" / "fixed.txt").read_text() == "fmt\n"  # the change came back
    assert "refs/fabrikant/sandbox" not in _sh(repo, "git", "for-each-ref")  # cleaned up


def test_run_shell_diffs_against_origin_main_in_the_clone(repo, tmp_path, monkeypatch):
    """#148: the shallow base stays connected to the real history down to the merge-base with
    origin/main — a diff-based script's `git merge-base` and `git diff origin/main...HEAD` work in
    the clone (a parentless base failed both with "no merge base")."""
    (repo / "feature.txt").write_text("x\n")
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-q", "-m", "feature")
    _sh(repo, "git", "update-ref", "refs/remotes/origin/main", "HEAD~1")
    _local_container(monkeypatch, tmp_path)
    cmd = "git merge-base origin/main HEAD > /dev/null && git diff --name-only origin/main...HEAD"
    p = sandbox.run_shell("shell-diff", cmd, str(repo), {}, timeout=60)
    assert p.returncode == 0, p.stderr
    assert p.stdout.splitlines() == ["feature.txt"]
    assert "refs/fabrikant/sandbox" not in _sh(repo, "git", "for-each-ref")  # cleaned up


def test_remote_ref_fetch_failure_is_reported(repo, tmp_path, monkeypatch):
    _sh(repo, "git", "update-ref", "refs/remotes/origin/main", "HEAD")
    real_git = shutil.which("git")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    wrapper = bindir / "git"
    wrapper.write_text(
        '#!/bin/sh\ncase "$*" in *refs/remotes/\\** ) echo "remote fetch failed" >&2; exit 42;; esac\n'
        f'exec "{real_git}" "$@"\n'
    )
    wrapper.chmod(0o755)
    _local_container(monkeypatch, tmp_path)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(sandbox.SandboxError):
        sandbox.run_shell("shell-fetch-fail", "touch should-not-run", str(repo), {}, timeout=60)
    assert not (repo / "should-not-run").exists()


def test_run_shell_propagates_exit_code_and_keeps_git_metadata_out(repo, tmp_path, monkeypatch):
    _local_container(monkeypatch, tmp_path)
    assert sandbox.run_shell("shell-t2", "exit 3", str(repo), {}, timeout=60).returncode == 3
    # A smuggled `.git` never reaches the host (the host-side rejection is covered by the apply_result
    # tests). Fresh container work dir: the previous run's clone would fail the setup.
    _local_container(monkeypatch, tmp_path / "fresh")
    sandbox.run_shell("shell-t3", "mkdir -p sub/.git && echo x > sub/.git/config", str(repo), {}, timeout=60)
    assert not (repo / "sub" / ".git").exists()


def test_run_shell_failed_export_after_failing_command_is_sandbox_error(repo, tmp_path, monkeypatch):
    """The entrypoint keeps the command's exit code (here 1, a "red test") when the export fails too:
    without a result bundle that must not reach the step's `failure_kind` classification."""
    _local_container(monkeypatch, tmp_path)
    cmd = "rm -rf .git; exit 1"  # the export (git add/commit/bundle) in the clone fails
    with pytest.raises(sandbox.SandboxError, match=r"Exit 1\)"):
        sandbox.run_shell("shell-t7", cmd, str(repo), {}, timeout=60)


def test_run_shell_command_exit_70_with_result_is_the_command_outcome(repo, tmp_path, monkeypatch):
    """A command that itself exits 70 (= EX_EXCHANGE) is no exchange failure: the bundle came back."""
    _local_container(monkeypatch, tmp_path)
    p = sandbox.run_shell("shell-t8", f"echo out > r.txt; exit {sandbox.EX_EXCHANGE}", str(repo), {}, timeout=60)
    assert p.returncode == sandbox.EX_EXCHANGE
    assert (repo / "r.txt").read_text() == "out\n"


def test_run_shell_failed_clone_setup_is_sandbox_error(repo, tmp_path, monkeypatch):
    """The entrypoint fails before the command (EX_EXCHANGE, here: the work dir already holds a clone)."""
    _local_container(monkeypatch, tmp_path)
    sandbox.run_shell("shell-t10", "true", str(repo), {}, timeout=60)
    with pytest.raises(sandbox.SandboxError, match=rf"Exit {sandbox.EX_EXCHANGE}\)"):
        sandbox.run_shell("shell-t11", "true", str(repo), {}, timeout=60)
    assert "refs/fabrikant/sandbox" not in _sh(repo, "git", "for-each-ref")


def test_run_shell_without_container_start_is_sandbox_error(repo, tmp_path, monkeypatch):
    """`docker run` fails before the entrypoint (e.g. image missing, exit 125): no bundle → SandboxError."""
    monkeypatch.setattr(
        sandbox, "render_docker_cmd", lambda cfg, sid, cmd, ex, env, shell=None: ["sh", "-c", "exit 125"]
    )
    monkeypatch.setattr(sandbox, "docker_cli_env", lambda env: dict(os.environ))
    with pytest.raises(sandbox.SandboxError, match=r"Exit 125\)"):
        sandbox.run_shell("shell-t9", "true", str(repo), {}, timeout=60)
    assert "refs/fabrikant/sandbox" not in _sh(repo, "git", "for-each-ref")


def test_run_shell_timeout_stops_container_and_discards_exchange(repo, tmp_path, monkeypatch, _no_real_docker):
    _local_container(monkeypatch, tmp_path)
    with pytest.raises(subprocess.TimeoutExpired):
        sandbox.run_shell("shell-t4", "sleep 5", str(repo), {}, timeout=0.5)
    assert _no_real_docker == ["shell-t4"]
    assert "refs/fabrikant/sandbox" not in _sh(repo, "git", "for-each-ref")


def test_run_shell_rejected_result_raises_sandbox_error(repo, tmp_path, monkeypatch):
    _local_container(monkeypatch, tmp_path)
    monkeypatch.setattr(
        sandbox, "finish_exchange", lambda ex, top, stop=None: sandbox.SandboxError("result rejected: test")
    )
    with pytest.raises(sandbox.SandboxError, match="result rejected"):
        sandbox.run_shell("shell-t5", "true", str(repo), {}, timeout=60)


def test_run_shell_config_error_leaves_no_exchange(repo, monkeypatch):
    monkeypatch.setenv(sandbox.PIDS_LIMIT_VAR, "many")
    with pytest.raises(RuntimeError):
        sandbox.run_shell("shell-t6", "true", str(repo), {}, timeout=60)
    assert "refs/fabrikant/sandbox" not in _sh(repo, "git", "for-each-ref")


def test_default_branch_refs(repo):
    assert sandbox.default_branch_refs(str(repo)) == ()
    _sh(repo, "git", "update-ref", "refs/remotes/origin/master", "HEAD")
    assert sandbox.default_branch_refs(str(repo)) == ("refs/remotes/origin/master",)
    _sh(repo, "git", "update-ref", "refs/remotes/origin/dev", "HEAD")
    _sh(repo, "git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/dev")
    assert sandbox.default_branch_refs(str(repo)) == ("refs/remotes/origin/dev",)  # target of origin/HEAD


# ── Symlinked workdirs ──────────────────────────────────────────────────────


@pytest.fixture
def other_repo(tmp_path: Path) -> Path:
    """A second repository on the host that the exchange must never reach."""
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    (other / "private.txt").write_text("private")
    return other


@pytest.mark.parametrize("below", ["", "/deeper"])
def test_workdir_link_out_of_the_worktree_is_rejected(repo: Path, other_repo: Path, below: str, monkeypatch):
    (other_repo / "deeper").mkdir()
    (repo / "sub").symlink_to(other_repo)
    workdir = f"{repo}/sub{below}"
    monkeypatch.setattr("fabrikant.procs.run_group", lambda *a, **k: pytest.fail("container started"))
    with pytest.raises(sandbox.SandboxError, match="symlink|Symlink"):
        sandbox.prepare_exchange("s1", workdir)
    with pytest.raises(sandbox.SandboxError, match="symlink|Symlink"):
        sandbox.run_shell("s2", "true", workdir, {}, 5)


def test_workdir_link_chain_and_relative_target_are_rejected(repo: Path, other_repo: Path):
    (repo / "hop").symlink_to("../other")
    (repo / "sub").symlink_to("hop")
    with pytest.raises(sandbox.SandboxError):
        sandbox.reject_escaping_symlinks(f"{repo}/sub")


def test_workdir_links_that_stay_inside_or_lie_outside_a_worktree_pass(repo: Path, tmp_path: Path):
    (repo / "pkg").mkdir()
    (repo / "alias").symlink_to("pkg")
    (tmp_path / "shortcut").symlink_to(repo)  # the operator's link, not part of any repository
    for workdir in (f"{repo}/alias", f"{tmp_path}/shortcut", f"{tmp_path}/shortcut/alias", f"{repo}/pkg/.."):
        sandbox.reject_escaping_symlinks(workdir)


# ---------------------------------------------------------------- egress profiles (ADR 0078, "Chat copilot")
def test_for_egress_agent_keeps_the_configuration():
    cfg = sandbox.SandboxConfig(network="n", proxy_url="http://p:1")
    assert cfg.for_egress(sandbox.EGRESS_AGENT) is cfg
    assert cfg.for_egress("") is cfg


def test_for_egress_chat_uses_the_chat_network_and_proxy(monkeypatch):
    monkeypatch.delenv(sandbox.CHAT_NETWORK_VAR, raising=False)
    monkeypatch.delenv(sandbox.CHAT_PROXY_URL_VAR, raising=False)
    cfg = sandbox.SandboxConfig(network="fabrikant-sandbox", proxy_url="http://agents:8888", memory="1g")
    chat = cfg.for_egress(sandbox.EGRESS_CHAT)
    assert chat.network == egress.CHAT_SANDBOX_NET
    assert chat.proxy_url == egress.proxy_url(egress.CHAT_PROFILE)
    assert chat.memory == "1g"
    monkeypatch.setenv(sandbox.CHAT_NETWORK_VAR, "none")
    assert cfg.for_egress(sandbox.EGRESS_CHAT).network == "none"


def test_for_egress_unknown_profile_fails():
    with pytest.raises(sandbox.SandboxError):
        sandbox.SandboxConfig().for_egress("everything")


def test_kubernetes_runtime_needs_the_chat_proxy_for_chat():
    from fabrikant.execution.port import ExecutionRequest
    from fabrikant.k8s.runtime import KubernetesRuntime
    from fabrikant.k8s.settings import K8sSettings

    runtime = KubernetesRuntime(K8sSettings(namespace="ns", proxy_url="http://10.0.0.1:8888", gate_image="g"))
    with pytest.raises(sandbox.SandboxError, match="FABRIKANT_K8S_CHAT_PROXY_URL"):
        runtime.start(ExecutionRequest(session_id="s", cmd=("claude",), workdir="/tmp", egress=sandbox.EGRESS_CHAT))
    with pytest.raises(sandbox.SandboxError, match="everything"):
        runtime.start(ExecutionRequest(session_id="s", cmd=("claude",), workdir="/tmp", egress="everything"))


# ---------------------------------------------------------------- github_identity token refresh in Docker (#573)
def test_render_docker_cmd_mounts_the_identity_token_dir_read_only(tmp_path):
    from fabrikant import gitops

    ex = sandbox.Exchange(tmpdir=tmp_path, base="b", ref="r", session_id="s")
    cmd = sandbox.render_docker_cmd(
        _cfg(proxy_url=""), "s", ["true"], ex, {"PATH": "/usr/bin", gitops.GH_IDENTITY_VAR: "dev"}
    )
    mounts = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-v"]
    assert f"{tmp_path / sandbox.DOCKER_GH_DIR_NAME}:{sandbox.DOCKER_GH_DIR}:ro" in mounts


def test_docker_gh_wrapper_reads_the_rotated_token_per_call(tmp_path):
    """Two-phase run: the same long-running process sees the rotated token on its second `gh` call."""
    real = tmp_path / "real"
    real.mkdir()
    (real / "gh").write_text('#!/bin/sh\necho "$GH_TOKEN $GITHUB_TOKEN $PATH"\n')
    (real / "gh").chmod(0o755)
    gh_dir = tmp_path / "gh"
    bin_dir = gh_dir / "bin"
    bin_dir.mkdir(parents=True)
    wrapper = bin_dir / "gh"
    script = token_refresh.gh_wrapper_script(sandbox.DOCKER_GH_TOKEN_FILE, sandbox.DOCKER_GH_BIN_DIR)
    wrapper.write_text(script.replace(sandbox.DOCKER_GH_DIR, str(gh_dir)))
    wrapper.chmod(0o755)
    env = {"PATH": f"{bin_dir}:{real}:{os.environ['PATH']}", "GH_TOKEN": "static", "GITHUB_TOKEN": "static"}

    def call() -> list[str]:
        return subprocess.run(["gh"], env=env, check=True, capture_output=True, text=True).stdout.split()

    assert call()[:2] == ["static", "static"]  # no token file yet: the process env applies
    token = gh_dir / "token"
    token.write_text("tok-1")
    first = call()
    token.write_text("tok-2")
    assert first[:2] == ["tok-1", "tok-1"] and call()[:2] == ["tok-2", "tok-2"]
    assert not first[2].startswith(str(bin_dir))  # the real gh runs, never the wrapper again


def test_docker_runtime_refreshes_the_mounted_token_and_cleans_up(tmp_path, monkeypatch):
    from fabrikant import gitops
    from fabrikant.execution import docker

    stopped: list[str] = []
    monkeypatch.setattr(sandbox, "stop_container", stopped.append)
    source = tmp_path / "fabrikant.env"
    source.write_text(f"{gitops.GH_TOKEN_ENV['dev']}=tok-1\nGITHUB_REVIEWER_TOKEN=rev\n")
    env = {
        "GH_TOKEN": "tok-1",
        "GITHUB_TOKEN": "tok-1",
        gitops.GH_IDENTITY_VAR: "dev",
        gitops.PROJECT_ENV_FILE_VAR: str(source),
    }
    ex = sandbox.Exchange(tmpdir=tmp_path / "ex", base="b", ref="r", session_id="sid")
    ex.tmpdir.mkdir()
    runtime = docker.DockerRuntime(refresh_interval=0.01)
    argv = runtime.command(_cfg(proxy_url=""), "sid", ["gh", "api", "user"], ex, env)
    gh_dir = ex.tmpdir / sandbox.DOCKER_GH_DIR_NAME
    assert (gh_dir / "token").read_text() == "tok-1"
    assert (gh_dir / "bin" / "gh").read_text() == token_refresh.gh_wrapper_script(
        sandbox.DOCKER_GH_TOKEN_FILE, sandbox.DOCKER_GH_BIN_DIR
    )
    assert f"{gh_dir}:{sandbox.DOCKER_GH_DIR}:ro" in argv
    assert "rev" not in (gh_dir / "token").read_text()
    source.write_text(f"{gitops.GH_TOKEN_ENV['dev']}=tok-2\nGITHUB_REVIEWER_TOKEN=rev\n")
    deadline = time.monotonic() + 5.0
    while (gh_dir / "token").read_text() != "tok-2" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (gh_dir / "token").read_text() == "tok-2"
    runtime.stop("sid")
    assert stopped == ["sid"] and not gh_dir.exists()


def test_docker_runtime_refreshes_own_identity_not_step_env_override(tmp_path, monkeypatch):
    from fabrikant import gitops
    from fabrikant.execution import docker
    from fabrikant.steps import shell as shell_step

    own = tmp_path / "own.env"
    own.write_text(f"{gitops.GH_TOKEN_ENV['dev']}=tok-own\n")
    other = tmp_path / "other.env"
    other.write_text(f"{gitops.GH_TOKEN_ENV['dev']}=tok-other\nGITHUB_REVIEWER_TOKEN=rev\n")
    monkeypatch.setenv(gitops.ENV_FILE_VAR, str(own))
    monkeypatch.delenv(gitops.PROJECT_ENV_FILE_VAR, raising=False)
    identity = {"GH_TOKEN": "tok-own", "GITHUB_TOKEN": "tok-own", gitops.GH_IDENTITY_VAR: "dev"}
    forged = {
        gitops.GH_IDENTITY_VAR: "reviewer",
        gitops.ENV_FILE_VAR: str(other),
        gitops.PROJECT_ENV_FILE_VAR: str(other),
    }
    env = shell_step.container_env(identity, forged)
    ex = sandbox.Exchange(tmpdir=tmp_path / "ex", base="b", ref="r", session_id="sid")
    ex.tmpdir.mkdir()
    runtime = docker.DockerRuntime(refresh_interval=0.01)
    try:
        runtime.command(_cfg(proxy_url=""), "sid", ["gh", "api", "user"], ex, env)
        gh_dir = ex.tmpdir / sandbox.DOCKER_GH_DIR_NAME
        assert (gh_dir / "token").read_text() == "tok-own"
    finally:
        runtime.stop("sid")


def test_docker_runtime_without_identity_gets_no_token_from_step_env(tmp_path, monkeypatch):
    from fabrikant import gitops
    from fabrikant.steps import shell as shell_step

    other = tmp_path / "other.env"
    other.write_text(f"{gitops.GH_TOKEN_ENV['dev']}=tok-other\nGITHUB_REVIEWER_TOKEN=rev\n")
    forged = {
        gitops.GH_IDENTITY_VAR: "reviewer",
        gitops.ENV_FILE_VAR: str(other),
        gitops.PROJECT_ENV_FILE_VAR: str(other),
    }
    env = shell_step.container_env(None, forged)
    assert gitops.token_source(env) == ("", "")


@pytest.mark.parametrize("host", ["github", "gitlab"])
def test_docker_identity_delivery_matches_host(tmp_path, monkeypatch, host):
    """A GitLab project mounts no GitHub token dir into Docker; GitHub keeps the token refresher."""
    from fabrikant import gitops
    from fabrikant.execution import docker
    from fabrikant.hosting import spec_context
    from fabrikant.steps import shell as shell_step

    tokens = {
        "GH_TOKEN": "ambient-gh-token-1234",
        "GITHUB_TOKEN": "ambient-github-dev-token-1234",
        "GITHUB_REVIEWER_TOKEN": "ambient-github-reviewer-token-1234",
        "FABRIKANT_GITLAB_TOKEN": "ambient-gitlab-general-token-1234",
        "FABRIKANT_GITLAB_BUILDER_TOKEN": "ambient-gitlab-builder-token-1234",
        "FABRIKANT_GITLAB_REVIEWER_TOKEN": "ambient-gitlab-reviewer-token-1234",
    }
    for name, value in tokens.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(gitops.ENV_FILE_VAR, raising=False)
    monkeypatch.delenv(gitops.PROJECT_ENV_FILE_VAR, raising=False)
    monkeypatch.setattr(gitops, "_gh_wrapper_dir", lambda role, path: None)
    project_dev = "project-github-dev-token-1234"
    source = tmp_path / "fabrikant.env"
    source.write_text(f"GITHUB_TOKEN={project_dev}\nGITHUB_REVIEWER_TOKEN=project-github-reviewer-token-1234\n")
    spec = {"hosting": host, "github_env_file": str(source)}
    ex = sandbox.Exchange(tmpdir=tmp_path / "ex", base="b", ref="r", session_id="sid")
    ex.tmpdir.mkdir()
    runtime = docker.DockerRuntime(refresh_interval=60.0)
    with spec_context(spec), gitops.project_github(spec):
        env = shell_step.container_env(gitops.identity_env("dev"), {})
        token_file, token_key = gitops.token_source(env)
        try:
            argv = runtime.command(_cfg(proxy_url=""), "sid", ["true"], ex, env)
            gh_dir = ex.tmpdir / sandbox.DOCKER_GH_DIR_NAME
            mount = f"{gh_dir}:{sandbox.DOCKER_GH_DIR}:ro"
            if host == "gitlab":
                assert (token_file, token_key) == ("", "")
                assert mount not in argv
                assert not gh_dir.exists()
            else:
                assert (token_file, token_key) == (str(source), gitops.GH_TOKEN_ENV["dev"])
                assert mount in argv
                wrapped = (gh_dir / "bin" / "gh").read_text() == token_refresh.gh_wrapper_script(
                    sandbox.DOCKER_GH_TOKEN_FILE, sandbox.DOCKER_GH_BIN_DIR
                )
                assert wrapped is True
                token_matches_project = (gh_dir / "token").read_text() == project_dev
                assert token_matches_project is True
        finally:
            runtime.stop("sid")


def test_docker_refresher_survives_an_invalid_utf8_token_file_and_recovers(tmp_path, caplog):
    """A non-UTF-8 token file must neither abort start() nor kill the refresh thread."""
    from fabrikant import gitops
    from fabrikant.execution import docker

    source = tmp_path / "fabrikant.env"
    source.write_bytes(b"GITHUB_TOKEN=\xff\xfe\n")
    gh_dir = tmp_path / "gh"
    gh_dir.mkdir()
    ref = docker.TokenRefresher(gh_dir, source, gitops.GH_TOKEN_ENV["dev"], interval=0.01)
    with caplog.at_level(logging.WARNING):
        ref.start()
        try:
            assert not (gh_dir / "token").exists()
            assert "UnicodeDecodeError" in caplog.text
            source.write_text(f"{gitops.GH_TOKEN_ENV['dev']}=tok-1\n")
            deadline = time.monotonic() + 5.0
            while not (gh_dir / "token").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert (gh_dir / "token").read_text() == "tok-1"
        finally:
            ref.stop()


# --- agent timeout: stop only the agent, keep its work (issue #1077) -------------------------------


def _start_container(ex: sandbox.Exchange, tmp_path: Path, agent: str) -> tuple[subprocess.Popen[bytes], Path]:
    script = sandbox.entrypoint_script(
        work_dir=str(tmp_path / "container-work"), in_bundle=str(ex.in_bundle), out_dir=str(ex.out_dir)
    )
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    p = subprocess.Popen(
        ["sh", "-c", script, "fabrikant-sandbox", ex.ref, "sh", "-c", agent],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    pidfile = ex.out_dir / sandbox.ENTRYPOINT_PID_NAME
    deadline = time.monotonic() + 10
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert pidfile.exists()
    return p, pidfile


#: Guard against a hanging stop, not its expected time: the stop scans /proc, which is slow on a loaded machine.
STOP_GUARD_S = 60
#: Lifetime of the processes a stop must kill: longer than the guard, so they never end on their own in time.
AGENT_SLEEP_S = 300


def _process_runs(pid: int) -> bool:
    """Whether the process exists and is no zombie (nobody may have reaped a killed orphan yet)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rpartition(")")[2].split()[0] not in {"Z", "X"}


def _kill_leftovers(*pidfiles: Path) -> None:
    """Kill the agent processes that a broken stop left running."""
    for pidfile in pidfiles:
        if pidfile.exists() and _process_runs(pid := int(pidfile.read_text())):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def test_timeout_stop_keeps_commits_and_uncommitted_changes_and_kills_children(repo, tmp_path):
    """A timeout signals only the agent: its process tree stops, the entrypoint still exports the
    result bundle (own commits + uncommitted changes) and the host applies it."""
    ex = sandbox.prepare_exchange("sid-stop", str(repo))
    child_pidfile, ready = tmp_path / "child.pid", tmp_path / "agent-ready"
    agent = (
        "echo committed > committed.txt && git add committed.txt && "
        "git -c user.name=a -c user.email=a@a commit -q -m agent; "
        f"sh -c 'echo $$ > {child_pidfile}.tmp; mv {child_pidfile}.tmp {child_pidfile}; exec sleep {AGENT_SLEEP_S}' & "
        f"printf '\\nuncommitted\\n' >> a.txt; : > {ready}; sleep {AGENT_SLEEP_S}"
    )
    p, pidfile = _start_container(ex, tmp_path, agent)
    try:
        assert wait_until(lambda: ready.exists() and child_pidfile.exists(), timeout=30), "the agent did not start"
        os.kill(int(pidfile.read_text()), signal.SIGTERM)
        p.communicate(timeout=STOP_GUARD_S)
        assert p.returncode != 0
        assert wait_until(lambda: not _process_runs(int(child_pidfile.read_text()))), "a child outlived the stop"
        assert (ex.out_dir / sandbox.RESULT_BUNDLE_NAME).is_file()
        assert sandbox.finish_exchange(ex, str(repo)) is None
        assert (repo / "committed.txt").read_text() == "committed\n"
        assert "uncommitted" in (repo / "a.txt").read_text()
    finally:
        _kill_leftovers(child_pidfile)
        if p.poll() is None:
            p.kill()
            p.wait()


def test_result_falls_back_to_latest_commit_when_uncommitted_cannot_be_committed(repo, tmp_path):
    """A leftover git lock makes the result commit fail on a normal end: the bundle still carries the
    agent's commits, but the failed export is an exchange failure (EX_EXCHANGE)."""
    ex = sandbox.prepare_exchange("sid-lock", str(repo))
    agent = (
        "echo committed > committed.txt && git add committed.txt && "
        "git -c user.name=a -c user.email=a@a commit -q -m agent && "
        ": > .git/index.lock && echo uncommitted > b.txt"
    )
    p = _run_container(ex, tmp_path, agent)
    assert p.returncode == sandbox.EX_EXCHANGE, p.stderr
    assert (ex.out_dir / sandbox.RESULT_BUNDLE_NAME).is_file()
    assert sandbox.finish_exchange(ex, str(repo)) is None
    assert (repo / "committed.txt").read_text() == "committed\n"
    assert not (repo / "b.txt").exists()


def test_timeout_stop_result_falls_back_to_latest_commit_when_uncommitted_cannot_be_committed(repo, tmp_path):
    """For a stopped agent a failed result commit is not an exchange error: the bundle still carries
    its commits and the host applies them."""
    ex = sandbox.prepare_exchange("sid-lock-stop", str(repo))
    started = tmp_path / "lock-started"
    agent = (
        "echo committed > committed.txt && git add committed.txt && "
        "git -c user.name=a -c user.email=a@a commit -q -m agent && "
        f": > .git/index.lock && echo uncommitted > b.txt && : > {started} && sleep 30"
    )
    p, pidfile = _start_container(ex, tmp_path, agent)
    try:
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started.exists()
        os.kill(int(pidfile.read_text()), signal.SIGTERM)
        p.communicate(timeout=10)
        assert p.returncode != 0
        assert (ex.out_dir / sandbox.RESULT_BUNDLE_NAME).is_file()
        assert sandbox.finish_exchange(ex, str(repo)) is None
        assert (repo / "committed.txt").read_text() == "committed\n"
        assert not (repo / "b.txt").exists()
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()


def test_timeout_stop_kills_the_agent_pid_when_no_process_carries_the_marker(repo, tmp_path):
    """Between fork and exec the agent has no marker yet: the running agent pid itself still stops."""
    ex = sandbox.prepare_exchange("sid-no-marker", str(repo))
    started = tmp_path / "no-marker-started"
    agent_pidfile = tmp_path / "no-marker.pid"
    agent = (
        f"exec env -u {sandbox.AGENT_MARKER_VAR} sh -c "
        f"'echo $$ > {shlex.quote(str(agent_pidfile))}; : > {shlex.quote(str(started))}; exec sleep 30'"
    )
    p, pidfile = _start_container(ex, tmp_path, agent)
    try:
        deadline = time.monotonic() + 10
        while not (started.exists() and agent_pidfile.exists()) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started.exists() and agent_pidfile.exists()
        agent_pid = int(agent_pidfile.read_text())
        os.kill(int(pidfile.read_text()), signal.SIGTERM)
        p.communicate(timeout=10)
        assert p.returncode != 0
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.kill(agent_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        else:
            pytest.fail(f"agent process {agent_pid} is still alive after the stop")
        assert (ex.out_dir / sandbox.RESULT_BUNDLE_NAME).is_file()
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()


def test_timeout_stop_kills_reparented_and_term_ignoring_processes(repo, tmp_path):
    """The stop finds agent processes by their inherited run marker, including processes whose parent
    already exited, and escalates to KILL for a process that ignores TERM."""
    ex = sandbox.prepare_exchange("sid-orphan", str(repo))
    started = tmp_path / "stop-started"
    orphan_pidfile = tmp_path / "orphan.pid"
    stubborn_pidfile = tmp_path / "stubborn.pid"
    agent = (
        f"( sh -c 'echo $$ > {orphan_pidfile}.tmp; mv {orphan_pidfile}.tmp {orphan_pidfile}; exec sleep {AGENT_SLEEP_S}' & )\n"
        f'( sh -c \'trap "" TERM; echo $$ > {stubborn_pidfile}.tmp; mv {stubborn_pidfile}.tmp {stubborn_pidfile}; '
        f"exec sleep {AGENT_SLEEP_S}' & )\n"
        f": > {started}\n"
        f"sleep {AGENT_SLEEP_S}"
    )
    p, pidfile = _start_container(ex, tmp_path, agent)
    try:
        assert wait_until(
            lambda: started.exists() and orphan_pidfile.exists() and stubborn_pidfile.exists(), timeout=30
        ), "the agent did not start"
        os.kill(int(pidfile.read_text()), signal.SIGTERM)
        p.communicate(timeout=STOP_GUARD_S)
        assert p.returncode != 0
        for agent_pidfile in (orphan_pidfile, stubborn_pidfile):
            pid = int(agent_pidfile.read_text())
            assert wait_until(lambda pid=pid: not _process_runs(pid)), f"agent process {pid} outlived the stop"
        assert (ex.out_dir / sandbox.RESULT_BUNDLE_NAME).is_file()
    finally:
        _kill_leftovers(orphan_pidfile, stubborn_pidfile)
        if p.poll() is None:
            p.kill()
            p.wait()
