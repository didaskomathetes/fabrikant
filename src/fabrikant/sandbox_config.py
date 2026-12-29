"""Sandbox configuration, environment scrubbing/overrides and image resolution (ADR 0050, 0054).

Split from :mod:`fabrikant.sandbox`, which re-exports every name here and resolves patchable
collaborators through that facade at call time.

Container environment rules (ADR 0050, 0051): only the already scrubbed allowlist env travels as
explicit ``-e KEY`` flags; the value stays out of the argv (visible in ``ps``/``docker inspect``)
and comes from the env of the docker CLI process (:func:`fabrikant.sandbox_docker.docker_cli_env`),
which additionally gets ``DOCKER_*``/``XDG_RUNTIME_DIR`` to find the daemon (never passed into
the container). Host path variables (:data:`SANDBOX_ENV_STRIP`) are stripped: they point to host
paths that do not exist on the read-only root fs or shadow the image binaries. Container
defaults (:data:`SANDBOX_ENV_OVERRIDES`) come last and win (Docker applies the last duplicate
``-e``). ``HTTP(S)_PROXY`` (ADR 0051) is always set (default: the proxy container of
``fabrikant egress start``); without a running proxy agent HTTP calls fail closed. With the
proxy, ``NO_PROXY`` (loopback) and the
lowercase variants curl/wget read are set too; loopback deliberately bypasses the proxy and stays
container-local with no egress effect.

This module also holds the resource caps, per-project/per-step image allowlisting (operator-
configured names resolved to deployment references) and the helper-script mount list.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from decimal import Decimal
from types import ModuleType
from typing import Any

from . import config, egress
from .config import HARNESS_DIR, HARNESS_LOCAL_FILE
from .i18n import t
from .runcontext import current_spec


def _s() -> ModuleType:
    """The :mod:`fabrikant.sandbox` facade, resolved lazily (tests patch ``sandbox.*``)."""
    from . import sandbox

    return sandbox


ENABLE_VAR = "FABRIKANT_SANDBOX"
IMAGE_VAR = "FABRIKANT_SANDBOX_IMAGE"
MEMORY_VAR = "FABRIKANT_SANDBOX_MEMORY"
CPUS_VAR = "FABRIKANT_SANDBOX_CPUS"
USER_VAR = "FABRIKANT_SANDBOX_USER"
PIDS_LIMIT_VAR = "FABRIKANT_SANDBOX_PIDS_LIMIT"
NETWORK_VAR = "FABRIKANT_SANDBOX_NETWORK"
WORK_SIZE_VAR = "FABRIKANT_SANDBOX_WORK_SIZE"
TMP_SIZE_VAR = "FABRIKANT_SANDBOX_TMP_SIZE"
# Name-to-reference mapping for the per-spec `sandbox.image` (#163, ADR 0054 amendment 2026-12-09):
# the spec names an operator-configured image; the deployment maps each name to its reference
# (ideally digest-pinned) with one env var per name — `godot` → `FABRIKANT_SANDBOX_IMAGE_GODOT`.
IMAGE_NAME_ENV_PREFIX = "FABRIKANT_SANDBOX_IMAGE_"
_IMAGE_NAME_NOT_CONFIGURED = "sandbox.image_name_not_configured"
PROXY_URL_VAR = "FABRIKANT_EGRESS_PROXY_URL"
CHAT_NETWORK_VAR = "FABRIKANT_CHAT_SANDBOX_NETWORK"
CHAT_PROXY_URL_VAR = "FABRIKANT_CHAT_EGRESS_PROXY_URL"
#: Egress profiles of an execution (:meth:`SandboxConfig.for_egress`): agents and shell steps, or the chat copilot.
EGRESS_AGENT = "agent"
EGRESS_CHAT = "chat"
# Never route loopback through the proxy: tests with a local server (127.0.0.1) would otherwise get 403 from the filter.
NO_PROXY_HOSTS = "localhost,127.0.0.1,::1"

DEFAULT_IMAGE = "fabrikant/agent-sandbox:latest"
DEFAULT_MEMORY = "4g"
DEFAULT_CPUS = "2"
#: Resource requests a Kubernetes execution pod falls back to when the spec sets none
#: (kept in core so spec validation can refuse a limit below them without importing k8s).
RESOURCE_REQUESTS = {"cpu": "100m", "memory": "128Mi"}
DEFAULT_PIDS_LIMIT = 512
DEFAULT_NETWORK = "fabrikant-sandbox"  # ADR 0051: internal, no direct egress
# tmpfs for the working clone — counts against --memory (cgroup), hence < DEFAULT_MEMORY.
DEFAULT_WORK_SIZE = "2g"
# /tmp: test runners and build tools write temp files here (pytest's tmp_path, pip, …) and uv keeps its
# package cache here, outside the worktree. 256m was too small for a parallel test run — on Kubernetes the
# emptyDir sizeLimit then evicts the whole pod; 1g is too small for a dependency sync's wheels.
DEFAULT_TMP_SIZE = "2g"
_CONTAINER_PREFIX = "fabrikant-agent-"
DOCKER_TIMEOUT = 60  # s, for `docker rm -f` and `docker ps`
AGENT_LABEL = "fabrikant.agent=1"  # marker on every agent container (startup sweep)
# Unprivileged default user when fabrikant itself runs as root (root in the container = root uid
# on the host as long as no userns remap is active). `out/` is 0777 for that.
UNPRIVILEGED_USER = "10001:10001"
# Upper bounds for what the container returns (host disk/RAM): bundle before the fetch,
# patch before applying. The container is untrusted.
MAX_BUNDLE_BYTES = 512 * 1024 * 1024
MAX_PATCH_BYTES = 128 * 1024 * 1024
SMALL_TMPFS_SIZE = "256m"  # /home/agent (HOME); /tmp is sized by `SandboxConfig.tmp_size`
# File modes a result must not create: symlink (points out of the worktree) and
# gitlink/submodule.
_FORBIDDEN_MODES = frozenset({"120000", "160000"})

# Paths in the container (exchange mounts, working clone).
IN_BUNDLE = "/in/base.bundle"
OUT_DIR = "/out"
RESULT_BUNDLE_NAME = "result.bundle"
ENTRYPOINT_PID_NAME = "fabrikant-entrypoint.pid"
WORK_DIR = "/work"
# uv cache on the container's /tmp, away from the worktree: the clone and helpers walking it
# (e.g. check-adr-numbers.py) must never see or bundle the downloaded wheels.
UV_CACHE_DIR = "/tmp/uv-cache"  # NOSONAR # nosec B108 # path in the agent container (own tmpfs), not the host /tmp
# `github_identity` (#573): the host keeps a role-only token file fresh in a directory mounted read-only here;
# the `gh` wrapper first in PATH reads it per call, so runs > 1h outlive their 1h installation token.
DOCKER_GH_DIR = "/fabrikant-gh"
DOCKER_GH_TOKEN_FILE = f"{DOCKER_GH_DIR}/token"
DOCKER_GH_BIN_DIR = f"{DOCKER_GH_DIR}/bin"
DOCKER_GH_WRAPPER = f"{DOCKER_GH_BIN_DIR}/gh"
DOCKER_GH_DIR_NAME = "gh"  # under Exchange.tmpdir on the host
# Helper scripts (relative to FABRIKANT_HOME) that specs call by host path, e.g.
# `{fabrikant_home}/scripts/ci-matrix-pytest.py`; see `SandboxConfig.helper_scripts`.
HELPER_SCRIPTS_DIR = "scripts"
# Locally ignored directories that nevertheless travel into the container and back (see :mod:`fabrikant.sandbox_exchange`).
CARRY_DIRS: tuple[str, ...] = (HARNESS_DIR,)
# Exit code of the entrypoint when the git exchange in the container fails (EX_SOFTWARE).
EX_EXCHANGE = 70

_REF_PREFIX = "refs/fabrikant/sandbox/"
# Remote-tracking refs that `prepare_exchange(extra_refs=…)` adds to the bundle (e.g. `origin/main` as
# the diff base of test steps); the entrypoint fetches them into the clone when present. They travel
# shallow like the base (#148): rebuilt above the boundary at their merge-base with the state, so
# merge-based diffs work in the container without the history below that point.
_REMOTE_REFS = "refs/remotes/"
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]")
_GIT_NAME = "fabrikant-sandbox"
_GIT_EMAIL = "sandbox@fabrikant.invalid"
_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": _GIT_NAME,
    "GIT_AUTHOR_EMAIL": _GIT_EMAIL,
    "GIT_COMMITTER_NAME": _GIT_NAME,
    "GIT_COMMITTER_EMAIL": _GIT_EMAIL,
}
# No auto maintenance (gc/maintenance) during the exchange in the host repo.
_GIT_QUIET_CONFIG = ("-c", "gc.auto=0", "-c", "maintenance.auto=false")


# Staging in three steps, identical on the host (`_worktree_commit`) and in the container
# (`entrypoint_script`): everything per the repo's rules, carry directories out of the
# index again, then force-add their files filtered only by HARNESS_LOCAL_FILE.
# (Exclude pathspecs do not work: on an ignored directory `git add` ends with exit 1.)
_LIST_CARRY = ("ls-files", "-o", "-z", f"--exclude-per-directory={HARNESS_LOCAL_FILE}", "--")
_UNSTAGE_CARRY = ("rm", "-r", "-q", "--cached", "--ignore-unmatch", "--")
# `git add` prints "Nothing specified, nothing added." for an empty list (the advice flag only
# mutes the hint, not the message), so the entrypoint skips it when the listing is empty.
_FORCE_ADD = ("add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul")


# Identity of the entrypoint's own git commands. Without one, git looks up the container's host name to make
# one up for the reflog; with no network that DNS query blocks about 5 s per `fetch` and `checkout`. Passed
# per command (`-c`), so the agent's own git stays unconfigured. Every entrypoint command that writes a ref
# (`fetch`, `checkout`, `commit`) needs this prefix.
_ENTRYPOINT_GIT = f"git -c user.name={_GIT_NAME} -c user.email={_GIT_EMAIL}"


# Executed inside the sandbox by the transport on an agent timeout: signals the entrypoint shell
# (which traps TERM, stops the agent and its process tree, then exports the result bundle as after a
# normal end). The entrypoint records its PID in `/out` at start.
ENTRYPOINT_PID_PATH = f"{OUT_DIR}/{ENTRYPOINT_PID_NAME}"
STOP_AGENT_SCRIPT = f'p=$(cat {shlex.quote(ENTRYPOINT_PID_PATH)}) || exit 1; kill -TERM "$p"'
# Name of the per-run marker on the agent's environment (name=unique value). Descendants inherit it
# even after reparenting or a new session; the entrypoint itself and its helpers never carry it.
AGENT_MARKER_VAR = "FABRIKANT_SANDBOX_AGENT_ID"


# Host path variables (`HOME`, `PATH`, `XDG_*`, `TMPDIR`, …): stripped and replaced by
# SANDBOX_ENV_OVERRIDES. They point to host paths that do not exist on the read-only root FS
# (HOME=/root) or shadow the image binaries (host PATH).
SANDBOX_ENV_STRIP: tuple[str, ...] = (
    "HOME",
    "PATH",
    "TMPDIR",
    "TMP",
    "TEMP",
    "PWD",
    "HOSTNAME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    # Server-side credentials that must never enter a sandbox.
    "FABRIKANT_MEMORY_GATEWAY_TOKEN",
)

# Container defaults — set AFTER the env loop (Docker: the last -e wins).
SANDBOX_ENV_OVERRIDES: dict[str, str] = {
    "HOME": "/home/agent",
    "XDG_CONFIG_HOME": "/home/agent/.config",
    "XDG_DATA_HOME": "/home/agent/.local/share",
    "XDG_CACHE_HOME": "/home/agent/.cache",
    "XDG_STATE_HOME": "/home/agent/.local/state",
    "TMPDIR": "/tmp",  # NOSONAR # nosec B108 # path in the agent container (own tmpfs), not the host /tmp
    "UV_CACHE_DIR": UV_CACHE_DIR,
}

_TRUTHY = ("1", "true", "yes", "on")

# Resource limit formats accepted by the schema (Docker/Kubernetes quantities).
_MEMORY_LIMIT_RE = re.compile(r"^[0-9]+(?:[kmgtKMGT][bB]?|[KMGT]i)?$")
_CPU_LIMIT_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]{1,3})?|[0-9]+m)$")
_MEMORY_SIZE_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)(?:([kmgt])([ib])?)?", re.IGNORECASE)


def _memory_size_bytes(size: str) -> Decimal | None:
    """Parse a memory quantity to bytes (binary for ``*i`` and lowercase bare suffixes); None if malformed."""
    m = _MEMORY_SIZE_RE.fullmatch(size)
    if not m:
        return None
    value, suffix, marker = Decimal(m[1]), m[2], m[3]
    if suffix is None:
        return value
    power = " kmgt".index(suffix.lower())
    base = 1000 if marker is None and suffix.isupper() else 1024
    return value * base**power


class SandboxError(RuntimeError):
    """Exchange with the container failed or result rejected."""


class SandboxUnavailable(SandboxError):
    """The sandbox runtime could not deliver a result (unreachable API, vanished/evicted execution pod or
    lost exec session); retrying later may succeed."""


class SandboxResultRejected(SandboxError):
    """The execution's result failed validation (ADR 0054).

    ``retryable`` marks rejections a fresh session can plausibly heal: the worktree keeps its state, so the
    agent step restarts the session from the same base (ADR 0035). A history rewrite ("does not descend",
    e.g. the agent amended the base commit) is the typical case; tampering such as touching ``.git`` is not.
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def sandbox_enabled(env: Mapping[str, str] | None = None) -> bool:
    """`FABRIKANT_SANDBOX` is set (1/true/yes/on) → agent container mode."""
    env = os.environ if env is None else env
    return env.get(_s().ENABLE_VAR, "").strip().lower() in _s()._TRUTHY


@dataclass(frozen=True, slots=True)
class SandboxEnvironment:
    """The sandbox/runtime configuration a process executes with (on/off, runtime, effective images).

    Recorded on run records and in golden baselines so eval/replay can refuse to compare a
    sandboxed baseline with an execution on a different environment (e.g. the host).
    ``image`` is the resolved base image (process env plus the spec's ``sandbox.image``);
    ``step_images`` holds each loop step's resolved effective image (step ``image:`` over the base),
    aligned by index with the loop's steps. Older records omit ``step_images``."""

    enabled: bool
    runtime: str
    image: str
    step_images: tuple[str, ...] = ()

    @classmethod
    def current(cls, env: Mapping[str, str] | None = None) -> SandboxEnvironment:
        """The configuration of the current process environment (without a spec/step override)."""
        from .execution.registry import configured_runtime  # local: registry imports sandbox

        env = os.environ if env is None else env
        return cls(
            enabled=_s().sandbox_enabled(env),
            runtime=configured_runtime(env),
            image=(env.get(_s().IMAGE_VAR, "") or "").strip() or _s().DEFAULT_IMAGE,
        )

    @classmethod
    def for_loop_or_none(
        cls,
        spec: Mapping[str, object] | None,
        loop: Mapping[str, object] | None,
        env: Mapping[str, str] | None = None,
    ) -> SandboxEnvironment | None:
        """The effective configuration of ``loop``, or ``None`` when an image name cannot be resolved (unknown)."""
        try:
            return cls.for_loop(spec, loop, env)
        except ValueError:
            return None

    @classmethod
    def _resolve_image(cls, name: str, fallback: str, enabled: bool, env: Mapping[str, str]) -> str:
        """Resolve image ``name``; unconfigured names fail closed when sandboxed, else keep ``fallback``."""
        resolved = _s().image_reference_for(name, env)
        if resolved:
            return resolved
        if enabled:
            raise ValueError(
                t(_s()._IMAGE_NAME_NOT_CONFIGURED, name=name, env_var=_s().image_name_env_var(name)),
            )
        return fallback

    @classmethod
    def for_loop(
        cls,
        spec: Mapping[str, object] | None,
        loop: Mapping[str, object] | None,
        env: Mapping[str, str] | None = None,
    ) -> SandboxEnvironment:
        """Effective configuration of ``loop``'s executions: process env + spec ``sandbox:`` + per-step ``image:``.

        Mirrors :meth:`SandboxConfig.for_run` image precedence (step ``image:`` over spec ``sandbox.image`` over
        ``FABRIKANT_SANDBOX_IMAGE``/default). Image names are resolved through the deployment mapping; an
        unconfigured name fails closed when the sandbox is enabled and keeps the base image when disabled
        (where no image is used)."""
        env = os.environ if env is None else env
        base = cls.current(env)
        spec_image = _s().SandboxOverrides.from_spec(spec).image
        base_image = cls._resolve_image(spec_image, base.image, base.enabled, env) if spec_image else base.image
        step_images: list[str] = []
        raw_steps = (loop or {}).get("steps")
        for raw_step in raw_steps if isinstance(raw_steps, (list, tuple)) else []:
            name = _s().step_image_name(raw_step) if isinstance(raw_step, Mapping) else ""
            step_images.append(cls._resolve_image(name, base_image, base.enabled, env) if name else base_image)
        return replace(base, image=base_image, step_images=tuple(step_images))

    @classmethod
    def from_dict(cls, d: Any) -> SandboxEnvironment | None:
        """Parse a recorded configuration; ``None`` when absent or malformed (unknown/old record)."""
        if not isinstance(d, dict):
            return None
        enabled, runtime, image = d.get("enabled"), d.get("runtime"), d.get("image")
        if not isinstance(enabled, bool) or not isinstance(runtime, str) or not isinstance(image, str):
            return None
        raw_steps = d.get("step_images", [])
        if raw_steps is None:
            raw_steps = []
        if not isinstance(raw_steps, list) or not all(isinstance(s, str) for s in raw_steps):
            return None
        return cls(enabled, runtime, image, tuple(raw_steps))

    def to_dict(self) -> dict[str, object]:
        """Serialize to the recorded shape (``step_images`` only when recorded)."""
        out: dict[str, object] = {"enabled": self.enabled, "runtime": self.runtime, "image": self.image}
        if self.step_images:
            out["step_images"] = list(self.step_images)
        return out

    def matches(self, other: SandboxEnvironment) -> bool:
        """Whether two configurations execute a loop like-for-like (runtime/images matter only when enabled).

        A legacy record without ``step_images`` compares the base image/runtime only."""
        if self.enabled != other.enabled:
            return False
        if not self.enabled:
            return True
        if self.runtime != other.runtime or self.image != other.image:
            return False
        return not self.step_images or self.step_images == other.step_images

    def describe(self) -> str:
        """Human-readable description naming the configuration."""
        if not self.enabled:
            return t("sandbox.environment_off")
        if self.step_images:
            return t(
                "sandbox.environment_on_steps",
                runtime=self.runtime,
                image=self.image,
                steps=", ".join(self.step_images),
            )
        return t("sandbox.environment_on", runtime=self.runtime, image=self.image)


def _helper_script_dirs() -> tuple[str, ...]:
    """The helper script directories to mount: every shipped scripts directory (`{fabrikant_scripts}`)
    and `FABRIKANT_HOME/scripts` (`{fabrikant_home}/scripts/…` in a checkout).

    Only existing directories: `docker run -v` would create a missing source directory on the host
    (root-owned with a rootful daemon), e.g. under the `~/.local/share/fabrikant` home of an installed
    wheel, which has no `scripts/`."""
    candidates = (*config.shipped_scripts_dirs(), _s().FABRIKANT_HOME / _s().HELPER_SCRIPTS_DIR)
    return tuple(dict.fromkeys(str(path) for path in candidates if path.is_dir()))


@dataclass
class SandboxConfig:
    """Container hardening (env overrides in `from_env`)."""

    image: str = DEFAULT_IMAGE
    memory: str = DEFAULT_MEMORY
    cpus: str = DEFAULT_CPUS
    # Kubernetes requests (spec `sandbox.cpu_request`/`memory_request`); empty: the manifest default.
    cpu_request: str = ""
    memory_request: str = ""
    user: str = ""  # empty → host uid:gid; as root: UNPRIVILEGED_USER (see `effective_user`)
    pids_limit: int = DEFAULT_PIDS_LIMIT
    network: str = DEFAULT_NETWORK
    work_size: str = DEFAULT_WORK_SIZE
    tmp_size: str = DEFAULT_TMP_SIZE
    # ADR 0051: egress proxy in the sandbox network. Default = the proxy container started by
    # `fabrikant egress start`; without a running proxy agent HTTP calls fail (fail-closed).
    proxy_url: str = ""
    # Host directories with fabrikant's helper scripts, mounted read-only at the SAME path (see `_helper_script_dirs`).
    helper_scripts: tuple[str, ...] = ()
    # Egress profile (`EGRESS_AGENT`/`EGRESS_CHAT`, `for_egress`): runtimes without a network name (Kubernetes) read it.
    egress: str = "agent"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SandboxConfig:
        env = os.environ if env is None else env
        pids_raw = env.get(_s().PIDS_LIMIT_VAR, "") or str(_s().DEFAULT_PIDS_LIMIT)
        try:
            pids_limit = int(pids_raw)
        except ValueError:
            raise RuntimeError(t("sandbox.must_be_an_integer_is", v1=_s().PIDS_LIMIT_VAR, pids_raw=pids_raw)) from None
        return cls(
            image=env.get(_s().IMAGE_VAR, "") or _s().DEFAULT_IMAGE,
            memory=env.get(_s().MEMORY_VAR, "") or _s().DEFAULT_MEMORY,
            cpus=env.get(_s().CPUS_VAR, "") or _s().DEFAULT_CPUS,
            user=env.get(_s().USER_VAR, ""),
            pids_limit=pids_limit,
            network=env.get(_s().NETWORK_VAR, "") or _s().DEFAULT_NETWORK,
            work_size=env.get(_s().WORK_SIZE_VAR, "") or _s().DEFAULT_WORK_SIZE,
            tmp_size=env.get(_s().TMP_SIZE_VAR, "") or _s().DEFAULT_TMP_SIZE,
            proxy_url=env.get(_s().PROXY_URL_VAR, "") or egress.agent_proxy_url(),
            helper_scripts=_s()._helper_script_dirs(),
        )

    def for_egress(self, profile: str) -> SandboxConfig:
        """This configuration for an execution of egress ``profile`` (:data:`EGRESS_AGENT` or :data:`EGRESS_CHAT`).

        A chat container (ADR 0078, "Chat copilot") runs on the chat network behind the chat proxy, whose allowlist
        holds only the chat CLIs' API hosts and the MCP endpoint; everything else stays as configured."""
        if profile in ("", _s().EGRESS_AGENT):
            return self
        if profile != _s().EGRESS_CHAT:
            raise _s().SandboxError(t("sandbox.unknown_egress_profile", profile=profile))
        return replace(
            self,
            egress=_s().EGRESS_CHAT,
            network=os.environ.get(_s().CHAT_NETWORK_VAR, "") or egress.CHAT_SANDBOX_NET,
            proxy_url=os.environ.get(_s().CHAT_PROXY_URL_VAR, "") or egress.proxy_url(egress.CHAT_PROFILE),
        )

    @classmethod
    def for_run(cls, env: Mapping[str, str] | None = None) -> SandboxConfig:
        """The env configuration plus the active run spec's `sandbox:` overrides (image and resources).

        The engine binds the run spec for the whole run (``runcontext.spec_context``); outside a run there is no
        spec, so this equals :meth:`from_env`."""
        overrides = _s().SandboxOverrides.from_spec(current_spec())
        if step_image := _s()._step_image.get():
            overrides = replace(overrides, image=step_image)
        return overrides.apply(cls.from_env(env), env)

    @property
    def effective_user(self) -> str:
        """Execution user in the container: explicitly set, otherwise host uid:gid — unless fabrikant
        runs as root, then an unprivileged user."""
        if self.user:
            return self.user
        uid = os.getuid()
        return _s().UNPRIVILEGED_USER if uid == 0 else f"{uid}:{os.getgid()}"


# Per-project execution overrides (image and resources) live under this top-level spec key; the engine binds the
# active run spec for the whole run (`runcontext.spec_context`), and `SandboxOverrides.from_spec` reads it.
SANDBOX_SPEC_KEY = "sandbox"


# Per-step image NAME (`image:` on a shell/agent step, #163): same allowlist as `sandbox.image`, takes precedence
# over it for the step's executions. Bound by the engine per step (:func:`step_image_context`).
STEP_IMAGE_KEY = "image"
_step_image: ContextVar[str] = ContextVar("fabrikant_step_image", default="")

# Agent-step key naming branches an isolated result may descend from besides the base (#581, `Exchange.anchors`).
RESULT_BRANCHES_KEY = "result_branches"
# Agent-step opt-in (#1016): also restart after a sandbox that stopped midway with a GitHub identity.
RESTART_ON_LOST_SANDBOX_KEY = "restart_on_lost_sandbox"


def step_image_name(step: Mapping[str, object]) -> str:
    """The step's ``image`` name (stripped), or "" when the step names none (or a non-string, which validation rejects)."""
    raw = step.get(_s().STEP_IMAGE_KEY)
    return raw.strip() if isinstance(raw, str) else ""


@contextlib.contextmanager
def step_image_context(step: Mapping[str, object]) -> Iterator[None]:
    """Bind ``step``'s image name for :meth:`SandboxConfig.for_run` while the step executes.

    Per thread like the run spec (``runcontext.spec_context``); a step without ``image`` binds "" so the spec's
    ``sandbox.image`` or the default applies."""
    token = _s()._step_image.set(_s().step_image_name(step))
    try:
        yield
    finally:
        _s()._step_image.reset(token)


def image_name_env_var(name: str) -> str:
    """The deployment env var that configures the reference for sandbox image ``name``.

    Names are operator configuration (#163, ADR 0054 amendment 2026-12-09): specs name images, never
    references — a spec can come from a target repository (ADR 0047), and a reference from there would
    let that repository choose the code running with the installation's pull credentials. Mapping:
    uppercased, ``-``/``.`` → ``_`` (`godot` → ``FABRIKANT_SANDBOX_IMAGE_GODOT``); spec names cannot
    contain ``_``, so the mapping is injective."""
    return _s().IMAGE_NAME_ENV_PREFIX + name.strip().upper().replace("-", "_").replace(".", "_")


def image_reference_for(name: str, env: Mapping[str, str] | None = None) -> str:
    """The deployment reference configured for sandbox image ``name``; "" when the name is unconfigured."""
    env = os.environ if env is None else env
    return (env.get(_s().image_name_env_var(name)) or "").strip()


@dataclass(frozen=True)
class SandboxOverrides:
    """The active run spec's `sandbox:` block, typed; empty fields mean "keep the deployment default".

    ``image`` is an operator-configured image NAME, never a reference (#163, ADR 0047); :meth:`apply`
    resolves it against the deployment configuration."""

    image: str = ""
    memory: str = ""
    cpus: str = ""
    cpu_request: str = ""
    memory_request: str = ""

    @classmethod
    def from_spec(cls, spec: Mapping[str, object] | None) -> SandboxOverrides:
        """Parse ``spec[SANDBOX_SPEC_KEY]``; a missing or non-mapping block yields all-empty defaults."""
        raw = (spec or {}).get(_s().SANDBOX_SPEC_KEY)
        if not isinstance(raw, Mapping):
            return cls()
        memory = str(raw.get("memory") or "").strip()
        cpus = str(raw.get("cpus") or "").strip()
        if memory and not _MEMORY_LIMIT_RE.fullmatch(memory):
            raise ValueError(t("sandbox.invalid_resource_limit", key="memory", value=memory))
        if cpus and not _CPU_LIMIT_RE.fullmatch(cpus):
            raise ValueError(t("sandbox.invalid_resource_limit", key="cpus", value=cpus))
        return cls(
            image=str(raw.get("image") or "").strip(),
            memory=memory,
            cpus=cpus,
            cpu_request=str(raw.get("cpu_request") or "").strip(),
            memory_request=str(raw.get("memory_request") or "").strip(),
        )

    def apply(self, cfg: SandboxConfig, env: Mapping[str, str] | None = None) -> SandboxConfig:
        """``cfg`` with the non-empty override fields; the rest stays as configured.

        The image name is resolved here — nothing from the spec reaches a runtime unresolved. A name
        the deployment does not configure is an error: spec validation rejects unknown names earlier,
        this catches an env change between validation and run (fail-closed, never a silent fallback
        to the default image)."""
        image = self.image
        if image:
            image = _s().image_reference_for(image, env)
            if not image:
                raise ValueError(
                    t(_s()._IMAGE_NAME_NOT_CONFIGURED, name=self.image, env_var=_s().image_name_env_var(self.image))
                )
        memory = self.memory or cfg.memory
        if self.memory:
            limit_bytes, work_bytes = _memory_size_bytes(self.memory), _memory_size_bytes(cfg.work_size)
            if limit_bytes is not None and work_bytes is not None and limit_bytes < work_bytes:
                raise ValueError(
                    t("sandbox.memory_below_work_size", memory=self.memory, work_size=cfg.work_size),
                )
        return replace(
            cfg,
            image=image or cfg.image,
            memory=memory,
            cpus=self.cpus or cfg.cpus,
            # A resource override without an explicit request reserves the override on Kubernetes (#414);
            # the default requests (100m/128Mi) stay for fields the spec does not override.
            cpu_request=self.cpu_request or self.cpus or cfg.cpu_request,
            memory_request=self.memory_request or self.memory or cfg.memory_request,
        )


@dataclass(frozen=True)
class ShellOptions:
    """What a shell step's container needs beyond the hardening config (per call, never from the env)."""

    helper_files: tuple[str, ...] = ()  # spec helpers, mounted read-only at their host path
