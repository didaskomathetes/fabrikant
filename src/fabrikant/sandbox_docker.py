"""Docker command rendering, container lifecycle and shell execution through the runtime port.

Split from :mod:`fabrikant.sandbox`, which re-exports every name here and resolves patchable
collaborators through that facade at call time.

Container hardening (ADR 0054): one container per run (``fabrikant-agent-<sid>``, ``--rm``,
``--init``), on the internal network (ADR 0051, no direct internet), with ``--cap-drop ALL``,
``--security-opt no-new-privileges`` and ``--pull never``. The execution user is host uid:gid;
if fabrikant runs as root, an unprivileged user (10001:10001) is used — without userns-remap
root in the container is root uid on the host. Resource caps: ``--memory`` equals
``--memory-swap`` (no swap), ``--cpus``, ``--pids-limit`` and size-limited tmpfs mounts for
``/tmp``, ``HOME`` and the working clone. The root filesystem is read-only; the host worktree is
not mounted, and the only writable mount is the empty exchange ``/out`` (helpers and identity
files are mounted read-only). Environment rules live in :mod:`fabrikant.sandbox_config`, the
exchange in :mod:`fabrikant.sandbox_exchange`.

Cancel and timeout: cancelling kills the client process group and runs ``docker rm -f`` — a
``killpg`` on the docker CLI does not stop the running image — and discards the result. On an
agent timeout the transport signals the entrypoint (``STOP_AGENT_SCRIPT``): it stops the agent
and its process tree, still exports the result bundle, and the container is stopped before the
host reads it (ADR 0082, #1077). A shell-step timeout discards the execution.

Shell steps run through the configured sandbox runtime port with the same exchange; a missing
result bundle means the exchange failed, whatever the command's exit code.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

from .i18n import t
from .quantities import cpu_cores
from .sandbox_config import (
    DOCKER_GH_DIR,
    IN_BUNDLE,
    OUT_DIR,
)

if TYPE_CHECKING:  # pragma: no cover
    from .execution.port import SandboxRuntime
    from .sandbox_config import SandboxConfig, ShellOptions
    from .sandbox_exchange import Exchange


def _s() -> ModuleType:
    """The :mod:`fabrikant.sandbox` facade, resolved lazily (tests patch ``sandbox.*``)."""
    from . import sandbox

    return sandbox


def container_name(session_id: str) -> str:
    """Docker-safe name: `fabrikant-agent-<sid>` (only `[a-zA-Z0-9_-]`, ≤ 63 chars)."""
    return (_s()._CONTAINER_PREFIX + _s()._SLUG_RE.sub("-", session_id))[:63]


def _runtime() -> SandboxRuntime:
    """The configured isolated sandbox runtime (chosen by ``execution.registry``, default Docker).

    Raises:
        SandboxError: unknown or unavailable runtime."""
    from .execution.registry import create_runtime  # local: the registry's adapters import this module

    return create_runtime()


def _docker_cpus(cpus: str) -> str:
    """Docker ``--cpus`` value: ``500m`` is Kubernetes syntax and rejected by Docker, so convert it to cores."""
    cores = cpu_cores(cpus) if cpus.endswith("m") else None
    return cpus if cores is None else f"{cores:f}"


def render_docker_cmd(
    cfg: SandboxConfig,
    session_id: str,
    agent_cmd: list[str],
    exchange: Exchange,
    env: dict[str, str],
    shell: ShellOptions | None = None,
) -> list[str]:
    """`docker run` argv for an agent run or, with ``shell``, a shell step (hardening flags, exchange, see module docstring).

    Secrets are NOT in the argv (visible in `ps`/`docker inspect`): `-e KEY` without a value lets
    docker read the value from the env of the CLI process — the caller starts it with `env`
    (+ `docker_cli_env()`). Only the fixed container defaults appear as `KEY=VALUE` in the argv.

    Env rule: host path variables (`SANDBOX_ENV_STRIP`) are taken out —
    they point to host paths that do not exist on the read-only root FS
    (HOME=/root) or shadow the image binaries (host PATH). Afterwards
    the container defaults (`SANDBOX_ENV_OVERRIDES`) come LAST — with a
    duplicate `-e` Docker applies the last one, so that one wins."""
    mounts = ["-v", f"{exchange.in_bundle}:{IN_BUNDLE}:ro", "-v", f"{exchange.out_dir}:{OUT_DIR}"]
    helpers = shell.helper_files if shell else ()
    for path in dict.fromkeys(cfg.helper_scripts + helpers):
        mounts += ["-v", f"{path}:{path}:ro"]
    from .gitops import GH_IDENTITY_VAR  # local: keeps sandbox importable without gitops at module load

    if env.get(GH_IDENTITY_VAR):
        gh_dir = Path(exchange.tmpdir) / _s().DOCKER_GH_DIR_NAME
        mounts += ["-v", f"{gh_dir}:{DOCKER_GH_DIR}:ro"]
    cmd: list[str] = [
        "docker",
        "run",
        "--rm",
        "--init",
        "-i",  # append stdin: the prompt comes via stdin (_oneshot.send_prompt)
        "--name",
        _s().container_name(session_id),
        "--label",
        _s().AGENT_LABEL,
        "--network",
        cfg.network,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory",
        cfg.memory,
        "--memory-swap",
        cfg.memory,  # = memory: no swap
        "--pull",
        "never",  # the image is a deployment artifact; no silent pulling at runtime
        "--cpus",
        _docker_cpus(cfg.cpus),
        "--pids-limit",
        str(cfg.pids_limit),
        "--read-only",
        "--tmpfs",
        # Shell steps: test runners and build tools may put executables in /tmp; agents keep the default (noexec).
        f"/tmp:rw,exec,mode=1777,size={cfg.tmp_size}" if shell else f"/tmp:size={cfg.tmp_size}",  # NOSONAR # nosec B108 # container-private tmpfs, not the host /tmp
        # HOME of the agent CLIs (config, caches). Own tmpfs options → mode explicit,
        # otherwise root:755 and not writable for the agent user.
        "--tmpfs",
        f"{_s().SANDBOX_ENV_OVERRIDES['HOME']}:rw,mode=1777,size={_s().SMALL_TMPFS_SIZE}",  # NOSONAR # container-private tmpfs in its own mount namespace
        # Working clone: exec (the agent's build/test tools), size limited.
        "--tmpfs",
        f"{_s().WORK_DIR}:rw,exec,mode=1777,size={cfg.work_size}",  # NOSONAR # container-private tmpfs in its own mount namespace
        "-u",
        cfg.effective_user,
        *mounts,
        "-w",
        _s().WORK_DIR,
    ]
    for key in sorted(env):
        if key in _s().SANDBOX_ENV_STRIP:
            continue
        cmd += ["-e", key]
    for key, value in _s().SANDBOX_ENV_OVERRIDES.items():
        cmd += ["-e", f"{key}={value}"]
    if cfg.proxy_url:
        # Upper and lower case: curl/wget read only `http_proxy`, others only the uppercase ones.
        for name, value in (
            ("HTTP_PROXY", cfg.proxy_url),
            ("HTTPS_PROXY", cfg.proxy_url),
            ("NO_PROXY", _s().NO_PROXY_HOSTS),
        ):
            cmd += ["-e", f"{name}={value}", "-e", f"{name.lower()}={value}"]
    cmd += ["--entrypoint", "sh", cfg.image, "-c", _s().entrypoint_script(), "fabrikant-sandbox", exchange.ref]
    cmd.extend(agent_cmd)
    return cmd


_DOCKER_CLI_ENV_PREFIXES = ("DOCKER_",)
_DOCKER_CLI_ENV_NAMES = ("XDG_RUNTIME_DIR",)  # rootless Docker socket


def docker_cli_env(base: Mapping[str, str], host: Mapping[str, str] | None = None) -> dict[str, str]:
    """Env for the `docker` CLI process: the scrubbed agent env (`base`, from which docker reads the
    `-e KEY` values) plus the variables the CLI itself needs to find the daemon
    (`DOCKER_HOST`/`DOCKER_CONFIG`/`DOCKER_CONTEXT`, `XDG_RUNTIME_DIR`). These do NOT get into
    the container (there are only explicit `-e` flags for that)."""
    host = os.environ if host is None else host
    extra = {
        k: v for k, v in host.items() if k.startswith(_s()._DOCKER_CLI_ENV_PREFIXES) or k in _s()._DOCKER_CLI_ENV_NAMES
    }
    return {**base, **extra}


def stop_container(session_id: str) -> None:
    """Best-effort `docker rm -f` — idempotent (no-op if the container is gone)."""
    # Docker daemon hangs: cancel() should not hang with it.
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):  # OSError: docker not installed
        subprocess.run(
            ["docker", "rm", "-f", _s().container_name(session_id)],
            capture_output=True,
            text=True,
            timeout=_s().DOCKER_TIMEOUT,
        )


def sweep_stale_containers() -> int:
    """Removes orphaned agent containers (crash/host reboot); returns the number removed.

    Call ONLY at server start before the first run — otherwise active runs would be hit.
    Best effort: no docker/timeout/error → warning, never an abort of the start."""
    try:
        ls = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"label={_s().AGENT_LABEL}"],
            capture_output=True,
            text=True,
            timeout=_s().DOCKER_TIMEOUT,
        )
        ids = ls.stdout.split() if ls.returncode == 0 else []
        if ids:
            subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, text=True, timeout=_s().DOCKER_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as e:
        _s().log.warning(t("sandbox.sandbox_sweep_skipped_s"), e)
        return 0
    return len(ids)


# ── Shell steps in the sandbox (`sandboxed: true`, ADR 0054: repo code does not run on the host) ──


def run_shell(
    session_id: str,
    cmd: str,
    workdir: str,
    env: dict[str, str],
    timeout: float,
    helper_files: tuple[str, ...] = (),
    cancel=None,
    progress=None,
    output=None,
) -> subprocess.CompletedProcess[str]:
    """Run a shell step's command in an isolated execution (the configured sandbox runtime).

    Same exchange as for agents: the worktree state (plus the remote default branch) goes in as a
    bundle, changes come back through `finish_exchange`. `workdir` may be a subdirectory of the
    worktree; the command runs in the same subdirectory of the clone. `env` is the (scrubbed)
    container env. Returns the `CompletedProcess`; a timeout propagates like in `procs.run_group`.

    The entrypoint always writes a result bundle (an empty commit when nothing changed) and keeps a
    failing command's exit code even when the export fails. So the exit code alone cannot tell "the
    command failed" from "the exchange failed": a missing bundle is the signal, checked before the
    caller classifies the exit code (a red test must not hide an infrastructure failure).

    Raises:
        SandboxError: the exchange failed before or after the run (no result bundle, result rejected)."""
    from .execution.port import ExecutionRequest  # local: the execution package imports this module
    from .execution.runner import run

    _s().reject_escaping_symlinks(workdir)  # before git follows the path to a worktree
    runtime = _s()._runtime()
    request = ExecutionRequest(
        session_id=session_id,
        cmd=("sh", "-c", cmd),
        workdir=workdir,
        env=env,
        helper_files=helper_files,
        shell_step=True,
        extra_refs=_s().default_branch_refs(workdir),
    )
    options = {"progress": progress} if progress is not None else {}
    if output is not None:
        options["output"] = output
    return run(runtime, request, timeout, stdin=subprocess.DEVNULL, cancel=cancel, **options)
