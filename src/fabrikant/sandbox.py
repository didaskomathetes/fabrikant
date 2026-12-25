"""Per-run agent sandbox — one-shot CLI agents in a Docker container (ADR 0054, under revision).

One-shot CLI agents (claude-code, codex, copilot, opencode) by default run as a
plain subprocess on the host. With `FABRIKANT_SANDBOX=1`,
`OneShotCliBackend.send_prompt` wraps the agent command in `docker run` with
hardening:


  - own container per run (name `fabrikant-agent-<sid>`, `--rm`, `--init`),
  - `--network fabrikant-sandbox` (ADR 0051: `internal` — no direct
    internet access, egress only via the allowlist proxy; loopback
    (`NO_PROXY`) excepted),
  - `--cap-drop ALL` + `--security-opt no-new-privileges`,
  - resource caps (`--memory`, `--cpus`, `--pids-limit`),
  - read-only root fs + tmpfs for `/tmp`, `/home/agent` (HOME) and the working clone `/work`,
  - env only as explicit `-e` flags (already scrubbed per ADR 0050);
    host path variables (HOME, PATH, XDG_*, TMPDIR, …) are STRIPPED and
    replaced by container defaults (overrides come LAST → win).

No mount of the worktree. The container does not see the host, exchange only via git (the other
host content: fabrikant's helper script directories, mounted read-only at the same path so that
`{fabrikant_scripts}/…` and `{fabrikant_home}/scripts/…` resolve in the container too, and for shell
steps the spec helpers named in their command):

  1. Host (`prepare_exchange`): state of the worktree (HEAD + uncommitted changes,
     via a temporary index — index and HEAD of the worktree stay untouched)
     as `git bundle` → read-only mount `/in/base.bundle`. The bundle is *shallow*
     (#148): the state travels above a parentless boundary commit — the merge-base
     with the refs the step needs — not the repository history, so deleted files
     and old secrets stay on the host; without such refs the state is one
     parentless commit.
  2. Container (`entrypoint_script`): own clone in `/work/repo`, the agent works there;
     afterwards `git add -A` + commit + bundle to `/out/result.bundle` (own,
     empty exchange directory — the only writable mount).
  3. Host (`apply_result`): `git fetch` from the bundle with object check, result must
     descend from the base commit (or from an anchor the caller named explicitly, #581,
     ADR 0054 amendment 2026-12-16), no path with a `.git` component, then the diff computed
     by the host via `git apply` into the worktree — result like an agent on the
     host that does not commit. The agent's own commits are squashed in the process;
     merges the result made (e.g. the PR branch merging `origin/main`) are preserved as
     `MERGE_HEAD` so the next commit keeps them as a merge (ADR 0054 amendment 2026-12-20).

Locally ignored files stay outside — with one exception: the exchange directory
`config.HARNESS_DIR` (brief, session plan, audit report) travels in both directions
(`CARRY_DIRS`). In it the repo's `.gitignore` does not apply, only
`config.HARNESS_LOCAL_FILE` (e.g. working copies that stay on their side); embedded
repos do not travel in, and on the way back the gitlink check rejects them.

This way the agent can write neither the host repo's `.git` (hooks, config) nor files
outside the worktree. `cancel()` additionally stops the container
(`docker rm -f`) — a `killpg` on the docker CLI process group does not end the image
— and discards the result. On an agent step timeout, the entrypoint instead stops only the
agent's process tree (SIGTERM to the entrypoint, trapped) and still exports its result, which
the host checks and applies before the container or pod is removed (#1077).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import config, egress, gitstage
from .config import FABRIKANT_HOME, HARNESS_DIR, HARNESS_LOCAL_FILE, HARNESS_PRIVATE_DIR
from .gitenv import hardened_git_env
from .i18n import t

if TYPE_CHECKING:  # pragma: no cover
    from .execution.port import SandboxRuntime

log = logging.getLogger(__name__)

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
# Locally ignored directories that nevertheless travel into the container and back (module docstring).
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


def entrypoint_script(
    work_dir: str = WORK_DIR, in_bundle: str = IN_BUNDLE, out_dir: str = OUT_DIR, carry: tuple[str, ...] = CARRY_DIRS
) -> str:
    """Entrypoint in the container (POSIX sh, needs git in the image): $1 = base ref in the bundle,
    followed by the agent command. git output goes to stderr — stdout belongs to the agent
    (the backend parses it). Exit: that of the agent; if only the exchange fails, EX_EXCHANGE.
    Staging works like on the host (`_worktree_commit`): everything except `carry` per the rules of the
    repo, `carry` only per `HARNESS_LOCAL_FILE`. Paths are parameters so tests can run the script
    without Docker."""
    dirs = " ".join(shlex.quote(d) for d in carry)
    unstage, listing, force_add = (shlex.join(c) for c in (_UNSTAGE_CARRY, _LIST_CARRY, _FORCE_ADD))
    return f"""\
set -u
ref="$1"; shift
if [ -x {DOCKER_GH_WRAPPER} ]; then PATH={DOCKER_GH_BIN_DIR}:$PATH; export PATH; fi
mkdir -p {work_dir}/repo && cd {work_dir}/repo || exit {EX_EXCHANGE}
{{ git init -q && {_ENTRYPOINT_GIT} fetch -q --no-tags {in_bundle} "+$ref:refs/heads/fabrikant-base" \\
  && {_ENTRYPOINT_GIT} checkout -q -b work fabrikant-base; }} >&2 || exit {EX_EXCHANGE}
refs=$(git bundle list-heads {in_bundle}) || exit {EX_EXCHANGE}
if printf '%s\n' "$refs" | grep -q ' {_REMOTE_REFS}'; then
  {_ENTRYPOINT_GIT} fetch -q --no-tags {in_bundle} "+{_REMOTE_REFS}*:{_REMOTE_REFS}*" >&2 || exit {EX_EXCHANGE}
fi
stage_all() {{
  spec=$(mktemp) || return 1
  git status --porcelain -z --untracked-files=all | tr '\\0' '\\n' | while IFS= read -r entry; do
    case "$entry" in
      '?? '*/)
        dir=${{entry#?? }}
        dir=${{dir%/}}
        if ! git -C "$dir" rev-parse -q --verify 'HEAD^{{commit}}' >/dev/null 2>&1; then
          printf 'fabrikant-sandbox: skipping nested git repository without commits: %s (its files are not carried over)\\n' "$dir" >&2
          [ -s "$spec" ] || printf ':(top)\\0' > "$spec"
          printf ':(top,exclude,literal)%s\\0' "$dir" >> "$spec"
        fi
        ;;
    esac
  done
  if [ -s "$spec" ]; then
    GIT_LITERAL_PATHSPECS=0 git add -A --pathspec-from-file="$spec" --pathspec-file-nul
  else
    git add -A
  fi
  status=$?
  rm -f "$spec"
  return $status
}}
stage_carry() {{
  raw=$(mktemp) || return 1
  git {listing} {dirs} >"$raw" || {{ rm -f "$raw"; return 1; }}
  tr '\\0' '\\n' <"$raw" | {{ grep -v '/$' || true; }} | tr '\\n' '\\0' >"$carried"
  status=$?
  rm -f "$raw"
  return $status
}}
agent_pid=""
stop_requested=0
nonce=$(od -An -N8 -tx1 /dev/urandom 2>/dev/null | tr -d ' \\n')
[ -n "$nonce" ] || nonce="$$-$(date +%s)"
agent_marker="{AGENT_MARKER_VAR}=$nonce"
agent_pid_running() {{
  [ -n "$agent_pid" ] || return 1
  [ -r "/proc/$agent_pid/status" ] || return 1
  while read -r key state rest; do
    [ "$key" = "State:" ] || continue
    case "$state" in
      Z|X) return 1 ;;
      *) return 0 ;;
    esac
  done <"/proc/$agent_pid/status" 2>/dev/null
  return 1
}}
agent_pids() {{
  # Between fork and exec the agent child does not yet carry the marker in its environ.
  agent_pid_running && printf '%s\\n' "$agent_pid"
  for proc in /proc/[0-9]*; do
    [ -r "$proc/environ" ] || continue
    if tr '\\0' '\\n' <"$proc/environ" 2>/dev/null | grep -Fqx "$agent_marker"; then
      printf '%s\\n' "${{proc#/proc/}}"
    fi
  done
}}
stop_agent() {{
  stop_requested=1
  pids=$(agent_pids)
  [ -n "$pids" ] || return 0
  kill -TERM $pids 2>/dev/null || true
  i=0
  while [ "$i" -lt 10 ]; do
    sleep 0.1
    pids=$(agent_pids)
    [ -z "$pids" ] && return 0
    i=$((i+1))
  done
  while [ "$i" -lt 30 ]; do
    pids=$(agent_pids)
    [ -z "$pids" ] && return 0
    kill -KILL $pids 2>/dev/null || true
    sleep 0.1
    i=$((i+1))
  done
}}
trap 'stop_agent' TERM INT
printf '%s\n' "$$" > {out_dir}/{ENTRYPOINT_PID_NAME} || true
exec 3<&0
# A non-interactive shell starts background commands with SIGINT/SIGQUIT ignored. GNU env can restore
# both before replacing itself with the command (same PID); custom images without the option start it raw.
if env --default-signal=INT,QUIT true 2>/dev/null; then
  {AGENT_MARKER_VAR}="$nonce" env --default-signal=INT,QUIT "$@" <&3 &
else
  {AGENT_MARKER_VAR}="$nonce" "$@" <&3 &
fi
agent_pid=$!
if [ "$stop_requested" = 1 ]; then stop_agent; fi
exec 3<&-
wait "$agent_pid"; rc=$?
if [ "$stop_requested" = 1 ]; then
  wait "$agent_pid" 2>/dev/null || true
fi
commit_failed=0
export_result() {{
  {{ stage_all && git {unstage} {dirs} \\
    && carried=$(mktemp) && stage_carry \\
    && {{ [ ! -s "$carried" ] || GIT_LITERAL_PATHSPECS=1 git {force_add} <"$carried"; }} && rm -f "$carried" \\
    && {_ENTRYPOINT_GIT} \\
      commit -q --no-verify --allow-empty -m "fabrikant-sandbox: result"; }} >&2 || commit_failed=1
  git bundle create -q {out_dir}/{RESULT_BUNDLE_NAME} fabrikant-base..HEAD
}}
export_result >&2 || {{ [ "$rc" -ne 0 ] || rc={EX_EXCHANGE}; }}
[ "$commit_failed" = 0 ] || [ "$rc" -ne 0 ] || rc={EX_EXCHANGE}
exit "$rc"
"""


# Host path variables that would LIE in the container (HOME=/root is on the
# read-only root FS; the host PATH does not find the image binaries). They are
# stripped and replaced by SANDBOX_ENV_OVERRIDES.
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
    return env.get(ENABLE_VAR, "").strip().lower() in _TRUTHY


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
            enabled=sandbox_enabled(env),
            runtime=configured_runtime(env),
            image=(env.get(IMAGE_VAR, "") or "").strip() or DEFAULT_IMAGE,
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
        resolved = image_reference_for(name, env)
        if resolved:
            return resolved
        if enabled:
            raise ValueError(
                t(_IMAGE_NAME_NOT_CONFIGURED, name=name, env_var=image_name_env_var(name)),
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
        spec_image = SandboxOverrides.from_spec(spec).image
        base_image = cls._resolve_image(spec_image, base.image, base.enabled, env) if spec_image else base.image
        step_images: list[str] = []
        raw_steps = (loop or {}).get("steps")
        for raw_step in raw_steps if isinstance(raw_steps, (list, tuple)) else []:
            name = step_image_name(raw_step) if isinstance(raw_step, Mapping) else ""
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
    candidates = (*config.shipped_scripts_dirs(), FABRIKANT_HOME / HELPER_SCRIPTS_DIR)
    return tuple(dict.fromkeys(str(path) for path in candidates if path.is_dir()))


@dataclass
class SandboxConfig:
    """Container hardening (env overrides in `from_env`)."""

    image: str = DEFAULT_IMAGE
    memory: str = DEFAULT_MEMORY
    cpus: str = DEFAULT_CPUS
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
        pids_raw = env.get(PIDS_LIMIT_VAR, "") or str(DEFAULT_PIDS_LIMIT)
        try:
            pids_limit = int(pids_raw)
        except ValueError:
            raise RuntimeError(t("sandbox.must_be_an_integer_is", v1=PIDS_LIMIT_VAR, pids_raw=pids_raw)) from None
        return cls(
            image=env.get(IMAGE_VAR, "") or DEFAULT_IMAGE,
            memory=env.get(MEMORY_VAR, "") or DEFAULT_MEMORY,
            cpus=env.get(CPUS_VAR, "") or DEFAULT_CPUS,
            user=env.get(USER_VAR, ""),
            pids_limit=pids_limit,
            network=env.get(NETWORK_VAR, "") or DEFAULT_NETWORK,
            work_size=env.get(WORK_SIZE_VAR, "") or DEFAULT_WORK_SIZE,
            tmp_size=env.get(TMP_SIZE_VAR, "") or DEFAULT_TMP_SIZE,
            proxy_url=env.get(PROXY_URL_VAR, "") or egress.agent_proxy_url(),
            helper_scripts=_helper_script_dirs(),
        )

    def for_egress(self, profile: str) -> SandboxConfig:
        """This configuration for an execution of egress ``profile`` (:data:`EGRESS_AGENT` or :data:`EGRESS_CHAT`).

        A chat container (ADR 0078, "Chat copilot") runs on the chat network behind the chat proxy, whose allowlist
        holds only the chat CLIs' API hosts and the MCP endpoint; everything else stays as configured."""
        if profile in ("", EGRESS_AGENT):
            return self
        if profile != EGRESS_CHAT:
            raise SandboxError(t("sandbox.unknown_egress_profile", profile=profile))
        return replace(
            self,
            egress=EGRESS_CHAT,
            network=os.environ.get(CHAT_NETWORK_VAR, "") or egress.CHAT_SANDBOX_NET,
            proxy_url=os.environ.get(CHAT_PROXY_URL_VAR, "") or egress.proxy_url(egress.CHAT_PROFILE),
        )

    @classmethod
    def for_run(cls, env: Mapping[str, str] | None = None) -> SandboxConfig:
        """The env configuration plus the active run spec's `sandbox:` overrides (image and resources).

        The engine binds the run spec for the whole run (``hosting.spec_context``); outside a run there is no
        spec, so this equals :meth:`from_env`. The hosting import is local: hosting does not import sandbox,
        so there is no import cycle."""
        from .hosting import current_spec  # local: keeps sandbox importable without hosting at module load

        overrides = SandboxOverrides.from_spec(current_spec())
        if step_image := _step_image.get():
            overrides = replace(overrides, image=step_image)
        return overrides.apply(cls.from_env(env), env)

    @property
    def effective_user(self) -> str:
        """Execution user in the container: explicitly set, otherwise host uid:gid — unless fabrikant
        runs as root, then an unprivileged user."""
        if self.user:
            return self.user
        uid = os.getuid()
        return UNPRIVILEGED_USER if uid == 0 else f"{uid}:{os.getgid()}"


# Per-project execution overrides (image and resources) live under this top-level spec key; the engine binds the
# run spec and `SandboxConfig.for_run` reads it. Empty fields keep the deployment defaults (`FABRIKANT_SANDBOX_*`).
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
    raw = step.get(STEP_IMAGE_KEY)
    return raw.strip() if isinstance(raw, str) else ""


@contextlib.contextmanager
def step_image_context(step: Mapping[str, object]) -> Iterator[None]:
    """Bind ``step``'s image name for :meth:`SandboxConfig.for_run` while the step executes.

    Per thread like the run spec (``hosting.spec_context``); a step without ``image`` binds "" so the spec's
    ``sandbox.image`` or the default applies."""
    token = _step_image.set(step_image_name(step))
    try:
        yield
    finally:
        _step_image.reset(token)


def image_name_env_var(name: str) -> str:
    """The deployment env var that configures the reference for sandbox image ``name``.

    Names are operator configuration (#163, ADR 0054 amendment 2026-12-09): specs name images, never
    references — a spec can come from a target repository (ADR 0047), and a reference from there would
    let that repository choose the code running with the installation's pull credentials. Mapping:
    uppercased, ``-``/``.`` → ``_`` (`godot` → ``FABRIKANT_SANDBOX_IMAGE_GODOT``); spec names cannot
    contain ``_``, so the mapping is injective."""
    return IMAGE_NAME_ENV_PREFIX + name.strip().upper().replace("-", "_").replace(".", "_")


def image_reference_for(name: str, env: Mapping[str, str] | None = None) -> str:
    """The deployment reference configured for sandbox image ``name``; "" when the name is unconfigured."""
    env = os.environ if env is None else env
    return (env.get(image_name_env_var(name)) or "").strip()


@dataclass(frozen=True)
class SandboxOverrides:
    """The active run spec's `sandbox:` block, typed; empty fields mean "keep the deployment default".

    ``image`` is an operator-configured image NAME, never a reference (#163, ADR 0047); :meth:`apply`
    resolves it against the deployment configuration."""

    image: str = ""
    memory: str = ""
    cpus: str = ""

    @classmethod
    def from_spec(cls, spec: Mapping[str, object] | None) -> SandboxOverrides:
        """Parse ``spec[SANDBOX_SPEC_KEY]``; a missing or non-mapping block yields all-empty defaults."""
        raw = (spec or {}).get(SANDBOX_SPEC_KEY)
        if not isinstance(raw, Mapping):
            return cls()
        return cls(
            image=str(raw.get("image") or "").strip(),
            memory=str(raw.get("memory") or "").strip(),
            cpus=str(raw.get("cpus") or "").strip(),
        )

    def apply(self, cfg: SandboxConfig, env: Mapping[str, str] | None = None) -> SandboxConfig:
        """``cfg`` with the non-empty override fields; the rest stays as configured.

        The image name is resolved here — nothing from the spec reaches a runtime unresolved. A name
        the deployment does not configure is an error: spec validation rejects unknown names earlier,
        this catches an env change between validation and run (fail-closed, never a silent fallback
        to the default image)."""
        image = self.image
        if image:
            image = image_reference_for(image, env)
            if not image:
                raise ValueError(t(_IMAGE_NAME_NOT_CONFIGURED, name=self.image, env_var=image_name_env_var(self.image)))
        return replace(
            cfg,
            image=image or cfg.image,
            memory=self.memory or cfg.memory,
            cpus=self.cpus or cfg.cpus,
        )


@dataclass(frozen=True)
class ShellOptions:
    """What a shell step's container needs beyond the hardening config (per call, never from the env)."""

    helper_files: tuple[str, ...] = ()  # spec helpers, mounted read-only at their host path


@dataclass(frozen=True)
class Exchange:
    """Exchange of an agent run: temporary directory (bundles), base commit, host refs."""

    tmpdir: Path
    base: str  # Commit the container gets as its base — the worktree state above the shallow boundary (#148)
    ref: str  # Host ref to `base` (bundle ref, in the container the base ref)
    session_id: str = ""  # to stop the execution (runtime `stop`) before reading in the result
    anchors: tuple[str, ...] = ()  # further commits the result may descend from (#581, `_result_history_is_sound`)

    @property
    def in_bundle(self) -> Path:
        return self.tmpdir / "base.bundle"

    @property
    def out_dir(self) -> Path:
        return self.tmpdir / "out"

    @property
    def result_bundle(self) -> Path:
        return self.out_dir / RESULT_BUNDLE_NAME

    @property
    def result_ref(self) -> str:
        return f"{self.ref}-result"


def container_name(session_id: str) -> str:
    """Docker-safe name: `fabrikant-agent-<sid>` (only `[a-zA-Z0-9_-]`, ≤ 63 chars)."""
    return (_CONTAINER_PREFIX + _SLUG_RE.sub("-", session_id))[:63]


def _run_git(
    workdir: str, *args: str, env: Mapping[str, str] | None = None, stdin: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    """git in the host worktree, unchecked; repository hooks off (:func:`~fabrikant.gitenv.hardened_git_env`)."""
    return subprocess.run(
        ["git", *_GIT_QUIET_CONFIG, *args],
        cwd=workdir,
        env=hardened_git_env({**os.environ, **(env or {})}),
        input=stdin,
        capture_output=True,
        check=False,
    )


def _git(
    workdir: str, *args: str, env: Mapping[str, str] | None = None, stdin: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    """git in the host worktree; error → SandboxError with stderr."""
    p = _run_git(workdir, *args, env=env, stdin=stdin)
    if p.returncode != 0:
        err = p.stderr.decode(errors="replace").strip()
        raise SandboxError(f"git {args[0]} failed (exit {p.returncode}): {err}")
    return p


def init_scratch_repo(path: str) -> None:
    """Make the empty directory ``path`` a git worktree with one empty commit: the least the exchange
    needs, for a call that carries no repository content (CLI LLM calls).

    Raises:
        SandboxError: git failed."""
    _git(path, "init", "-q")
    commit = ("commit", "-q", "--no-verify", "--allow-empty", "--no-gpg-sign", "-m", "fabrikant-sandbox: scratch")
    _git(path, *commit, env=_GIT_IDENTITY)


def _enclosing_worktree(directory: str) -> str | None:
    """Root of the git worktree containing `directory` (a resolved path); None outside any."""
    while True:
        if os.path.lexists(os.path.join(directory, ".git")):
            return directory
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent


def reject_escaping_symlinks(workdir: str) -> None:
    """A symlink inside a git worktree must not lead the exchange out of it.

    Repository content (committed or created by an agent) decides where such a link points, so
    following it would bundle another host repository and apply the result there. Links outside
    any worktree are the operator's own layout. The path is walked as the kernel resolves it.

    Raises:
        SandboxError: a component of `workdir` is a link that leaves its worktree."""
    current = os.path.sep
    for part in os.path.join(os.getcwd(), workdir).split(os.path.sep):
        if part in ("", "."):
            continue
        if part == "..":
            current = os.path.dirname(current)
            continue
        step = os.path.join(current, part)
        if not os.path.islink(step):
            current = step
            continue
        target = os.path.realpath(step)
        top = _enclosing_worktree(current)
        if top is not None and os.path.commonpath((top, target)) != top:
            raise SandboxError(t("sandbox.workdir_symlink_leaves_worktree", link=step, top=top))
        current = target


def worktree_root(workdir: str) -> str:
    """Root of the git worktree that contains ``workdir``.

    Raises:
        SandboxError: ``workdir`` is not inside a git worktree."""
    return _git(workdir, "rev-parse", "--show-toplevel").stdout.decode().strip()


def _require_worktree_root(workdir: str) -> None:
    """`workdir` must be the root of a git worktree. In a subdirectory the
    bundle would contain the whole repo and the root-relative patch would be applied in the wrong place."""
    top = worktree_root(workdir)
    if os.path.realpath(top) != os.path.realpath(workdir):
        raise SandboxError(t("sandbox.sandbox_needs_the_worktree_root", top=top, workdir=workdir))


def _carry_files(workdir: str, carry: tuple[str, ...], env: Mapping[str, str] | None = None) -> list[str]:
    """Untracked files in `carry`, filtered only by `HARNESS_LOCAL_FILE` (not by the
    repo's ignore rules); embedded repos (`path/`) stay outside."""
    out = _git(workdir, *_LIST_CARRY, *carry, env=env)
    return [p for p in out.stdout.decode(errors="surrogateescape").split("\0") if p and not p.endswith("/")]


def _worktree_commit(workdir: str, tmpdir: Path, carry: tuple[str, ...] = CARRY_DIRS) -> str:
    """Commit of the current worktree state (HEAD + changes + untracked, without ignored —
    except the files in `carry`, see module docstring).

    Clean worktree → HEAD itself. Otherwise a temporary commit via its own index
    (`GIT_INDEX_FILE`): index, HEAD and files of the worktree stay unchanged."""
    head = _git(workdir, "rev-parse", "HEAD").stdout.decode().strip()
    carried = _carry_files(workdir, carry)
    if not carried and not _git(workdir, "status", "--porcelain", "--untracked-files=all").stdout.strip():
        return head
    index_env = {"GIT_INDEX_FILE": str(tmpdir / "index"), **_GIT_IDENTITY}
    _git(workdir, "read-tree", "HEAD", env=index_env)
    plan = gitstage.add_all_plan(workdir)
    for path in plan.skipped:
        log.warning(t("gitstage.nested_repo_skipped", path=path))
    _git(workdir, *plan.args, env={**index_env, **plan.env})
    _git(workdir, *_UNSTAGE_CARRY, *carry, env=index_env)
    if carried := _carry_files(workdir, carry, env=index_env):
        listing = "\0".join(carried).encode(errors="surrogateescape")
        _git(workdir, *_FORCE_ADD, env={**index_env, "GIT_LITERAL_PATHSPECS": "1"}, stdin=listing)
    tree = _git(workdir, "write-tree", env=index_env).stdout.decode().strip()
    msg = "fabrikant-sandbox: worktree state before the agent step"
    return _git(workdir, "commit-tree", tree, "-p", head, "-m", msg, env=index_env).stdout.decode().strip()


def _shallow_base(workdir: str, state: str) -> str:
    """The worktree state as one parentless commit (#148): the bundle carries the state's tree —
    not the repository history behind it, so deleted files and old secrets stay on the host. The
    exchange checks still hold: the container's result descends from this commit, and the host
    has the commit (its tree equals the state's, so the applied diff is the step's change)."""
    tree = _git(workdir, "rev-parse", "-q", "--verify", f"{state}^{{tree}}").stdout.decode().strip()
    msg = "fabrikant-sandbox: worktree state before the agent step (shallow base)"
    return _git(workdir, "commit-tree", tree, "-m", msg, env=_GIT_IDENTITY).stdout.decode().strip()


def _boundary_commit(workdir: str, merge_base: str) -> str:
    """The graft boundary of a shallow exchange (#148): the merge-base tree as one parentless
    commit. The history below it stays on the host; the grafted history above meets it in the
    container, so merge-base and three-dot diffs against the extra refs keep working there."""
    tree = _git(workdir, "rev-parse", "-q", "--verify", f"{merge_base}^{{tree}}").stdout.decode().strip()
    msg = "fabrikant-sandbox: shallow exchange boundary (merge-base tree)"
    return _git(workdir, "commit-tree", tree, "-m", msg, env=_GIT_IDENTITY).stdout.decode().strip()


def _rebuild_chain(workdir: str, commits: str, boundary: str) -> str:
    """Rebuild `commits` (a `git rev-list --reverse --topo-order` list) onto `boundary` (#148).

    Every commit keeps its tree, message and author/committer; a parent inside the rebuilt set
    becomes its rebuilt commit, a parent below the cut becomes `boundary`. Returns the rebuilt tip
    (the last listed commit) — or `boundary` itself when the list is empty."""
    rebuilt: dict[str, str] = {}
    tip = boundary
    for commit in commits.split():
        raw = _git(workdir, "cat-file", "commit", commit).stdout.decode(errors="surrogateescape")
        headers, _, message = raw.partition("\n\n")
        tree, parents = "", []
        identities: dict[str, str] = {}
        for line in headers.split("\n"):
            key, _, value = line.partition(" ")
            if key == "tree":
                tree = value
            elif key == "parent":
                parents.append(value)
            elif key in ("author", "committer"):
                identities[key] = value
            # gpgsig lines and their indented continuations are dropped: a rebuilt commit cannot
            # keep a valid signature.
        env = dict(_GIT_IDENTITY)
        for prefix, value in identities.items():
            try:  # "Name <email> <epoch> <tz>" — kept so `git log`/`git blame` stay meaningful
                who, date, tz = value.rsplit(" ", 2)
                name, sep, email = who.rpartition(" <")
                if sep:
                    env[f"{prefix}_NAME"], env[f"{prefix}_EMAIL"] = name, email.removesuffix(">")
                env[f"{prefix}_DATE"] = f"{date} {tz}"
            except ValueError:
                pass  # unparseable identity: the sandbox identity stays
        args = ["commit-tree", tree]
        for parent in parents:
            args += ["-p", rebuilt.get(parent, boundary)]
        rebuilt[commit] = tip = (
            _git(workdir, *args, env=env, stdin=message.encode(errors="surrogateescape")).stdout.decode().strip()
        )
    return tip


def _graft(workdir: str, state: str, extra_refs: tuple[str, ...]) -> tuple[str, list[tuple[str, str]]]:
    """The base commit and the rebuilt extra refs of a shallow exchange (#148).

    With extra refs (the diff base of the step's scripts) the state stays connected to the real
    history down to its merge-base with them: base and refs are rebuilt (tree, message, author
    kept) above one parentless boundary commit — the merge-base tree — so `git merge-base <ref>
    HEAD` and `git diff <ref>...HEAD` work in the container while the history below the boundary
    stays on the host. A ref that shares no history with the state cannot be grafted; it is not
    rebuilt (it travels as it is).

    Returns: (base commit, [(ref name, rebuilt tip), ...] for the rebuilt refs)."""
    if not extra_refs:
        return _shallow_base(workdir, state), []
    merge_bases: dict[str, str] = {}
    for ref in extra_refs:
        p = _run_git(workdir, "merge-base", ref, state)
        if p.returncode == 0 and (sha := p.stdout.decode().split()):
            merge_bases[ref] = sha[0]
    if not merge_bases:
        return _shallow_base(workdir, state), []
    boundary_mb = next(iter(merge_bases.values()))
    boundary = _boundary_commit(workdir, boundary_mb)

    def chain(exclude: str, tip: str) -> str:
        return _git(workdir, "rev-list", "--reverse", "--topo-order", f"{exclude}..{tip}").stdout.decode()

    base = _rebuild_chain(workdir, chain(boundary_mb, state), boundary)
    grafted = [(ref, _rebuild_chain(workdir, chain(mb, ref), boundary)) for ref, mb in merge_bases.items()]
    return base, grafted


def _bundle_exchange(
    workdir: str, tmpdir: Path, ref: str, extra_refs: tuple[str, ...], grafted: list[tuple[str, str]]
) -> None:
    """The exchange's input bundle: the base ref plus the extra refs under their own names.

    The rebuilt refs cannot take their name in the worktree (its real refs stay untouched), so a
    temporary repo assembles the bundle: it fetches the rebuilt tips — reachable from them is only
    the grafted history — and bundles them under the names the entrypoint fetches. Refs that were
    not rebuilt travel from the worktree as they are."""
    path = str(tmpdir / "base.bundle")
    if not grafted:
        _git(workdir, "bundle", "create", "-q", path, ref, *extra_refs)
        return
    grafted_refs = dict(grafted)
    as_is = [name for name in extra_refs if name not in grafted_refs]
    stage = tmpdir / "stage"
    stage.mkdir()
    _git(str(stage), "init", "-q")
    specs = [f"+{ref}:{ref}", *(f"+{tip}:{name}" for name, tip in grafted), *(f"+{name}:{name}" for name in as_is)]
    _git(str(stage), "fetch", "-q", workdir, *specs)
    _git(str(stage), "bundle", "create", "-q", path, ref, *grafted_refs, *as_is)


def prepare_exchange(
    session_id: str, workdir: str, extra_refs: tuple[str, ...] = (), result_refs: tuple[str, ...] = ()
) -> Exchange:
    """Provide the worktree state as a bundle for the container (before `docker run`).

    Shallow (#148): the state goes in above a parentless boundary instead of the full repository
    history — every file of the state travels, the history below the boundary (deleted files, old
    secrets) stays on the host. With `extra_refs` (the diff base of the step's scripts) the state
    stays connected to the real history down to its merge-base with them, so merge-base and
    three-dot diffs against those refs work in the container; without them the state is one
    parentless commit.

    `extra_refs`: additional `refs/remotes/...` to bundle (the container gets them under the same name).
    `result_refs`: host refs whose current commit the result may descend from instead of the base
    (#581: a step that checks out the PR branch in the container); refs unknown on the host are skipped."""
    tmpdir = Path(tempfile.mkdtemp(prefix="fabrikant-sandbox-"))  # 0700: no other host user
    ref = _REF_PREFIX + _SLUG_RE.sub("-", session_id)
    try:
        reject_escaping_symlinks(workdir)
        _require_worktree_root(workdir)
        state = _worktree_commit(workdir, tmpdir)
        base, grafted = _graft(workdir, state, extra_refs)
        _git(workdir, "update-ref", ref, base)
        _bundle_exchange(workdir, tmpdir, ref, extra_refs, grafted)
        out = tmpdir / "out"
        out.mkdir()
        out.chmod(0o777)  # NOSONAR # parent tmpdir is 0700; container user may differ from the host user
    except Exception:
        discard_exchange(Exchange(tmpdir, "", ref), workdir)
        raise
    anchors = _resolve_anchors(workdir, result_refs)
    return Exchange(tmpdir=tmpdir, base=base, ref=ref, session_id=session_id, anchors=anchors)


def _reject_unsafe_paths(paths: list[str]) -> None:
    """No path with a `.git` component (case-insensitive): git metadata is written only by the host.
    No path under the private harness directory: the agent must not forge state there."""
    for path in paths:
        if any(part.lower() == ".git" for part in path.split("/")):
            raise SandboxResultRejected(t("sandbox.result_rejected_path_touches_git", path=path))
        if path.split("/", 1)[0] == HARNESS_PRIVATE_DIR:
            raise SandboxResultRejected(f"result rejected: path {path!r} is in the private harness directory")


def _parse_raw_diff(raw: str) -> list[tuple[str, str]]:
    """`git diff --raw -z` → [(new mode, path)]. Format per entry: `:<old> <new> <sha> <sha> <status>\0<path>\0`."""
    tokens = raw.split("\0")
    entries: list[tuple[str, str]] = []
    for meta, path in zip(tokens[0::2], tokens[1::2], strict=False):
        fields = meta.lstrip(":").split()
        if len(fields) >= 2:
            entries.append((fields[1], path))
    return entries


def _reject_unsafe_entries(entries: list[tuple[str, str]]) -> None:
    """Check paths (`.git`) and modes: symlinks point out of the worktree (later host steps
    would read host files), gitlinks are submodules — an agent result creates neither."""
    _reject_unsafe_paths([path for _, path in entries])
    for mode, path in entries:
        if mode in _FORBIDDEN_MODES:
            kind = "Symlink" if mode == "120000" else "Submodule"
            raise SandboxResultRejected(f"result rejected: {kind} {path!r} (mode {mode})")


def _resolve_anchors(workdir: str, refs: tuple[str, ...]) -> tuple[str, ...]:
    """Commits of the host refs a result may also descend from (#581), pinned at exchange start.
    Refs the host does not know are skipped: the host can only vouch for history it has."""
    anchors = []
    for ref in refs:
        proc = _run_git(workdir, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if proc.returncode == 0:
            anchors.append(proc.stdout.decode().strip())
        else:
            log.warning("sandbox: result anchor %r unknown on the host — ignored", ref)
    return tuple(anchors)


def _result_history_is_sound(ex: Exchange, workdir: str) -> bool:
    """Whether the fetched result descends from the base commit or (#581) from one of the
    exchange's explicitly named anchors (e.g. the PR head the step checks out in the container).

    Without anchors only the base counts. An anchor is the ref's commit at exchange start, so a
    result that rewrites it (amend, rebase) or ends on any other branch is rejected."""
    return any(
        _run_git(workdir, "merge-base", "--is-ancestor", commit, ex.result_ref).returncode == 0
        for commit in (ex.base, *ex.anchors)
    )


def _is_ancestor(workdir: str, ancestor: str, descendant: str) -> bool:
    return _run_git(workdir, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def _is_published(workdir: str, commit: str) -> bool:
    """Whether ``commit`` is reachable from a remote-tracking ref (published history)."""
    return not _run_git(workdir, "rev-list", "-n", "1", commit, "--not", "--remotes").stdout.strip()


def _result_merge_parents(ex: Exchange, workdir: str) -> tuple[str, ...]:
    """Published commits the result merged in that the next host commit must keep as merge parents (oldest first).

    Walks the result's first-parent chain through the new commits above the exchange base and its anchors,
    collecting every published non-first parent of the merges along it. The walk stops at an ancestor of the
    base/anchors, when the chain leaves their ancestry (a checked-out branch outside it), or at a published
    commit (already on the remote). The synthetic base, unpublished parents, parents already contained in the
    host ``HEAD`` (including ``HEAD`` itself) and duplicates are dropped."""
    accepted = (ex.base, *ex.anchors)
    head_proc = _run_git(workdir, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    head = head_proc.stdout.decode().strip() if head_proc.returncode == 0 else ""
    current = _git(workdir, "rev-parse", "--verify", f"{ex.result_ref}^{{commit}}").stdout.decode().strip()
    found: list[str] = []
    seen: set[str] = set()
    while not any(_is_ancestor(workdir, current, commit) for commit in accepted):
        if not any(_is_ancestor(workdir, commit, current) for commit in accepted) or _is_published(workdir, current):
            break
        fields = _git(workdir, "rev-list", "--parents", "-n", "1", current).stdout.decode().split()
        parents = fields[1:]
        for parent in parents[1:]:
            if parent == ex.base or parent in seen or not _is_published(workdir, parent):
                continue
            if head and _is_ancestor(workdir, parent, head):
                continue
            seen.add(parent)
            found.append(parent)
        if not parents:
            break
        current = parents[0]
    found.reverse()
    return tuple(found)


_MERGE_STATE_FILES = ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE")


def clear_merge_state(workdir: str | Path) -> None:
    """Remove pending merge state left by a result (``MERGE_HEAD``, ``MERGE_MSG``, ``MERGE_MODE``)."""
    git_dir = Path(_git(str(workdir), "rev-parse", "--absolute-git-dir").stdout.decode().strip())
    for name in _MERGE_STATE_FILES:
        (git_dir / name).unlink(missing_ok=True)


def _record_merges(workdir: str, parents: tuple[str, ...]) -> None:
    """Rewrite the host repository's merge state: ``parents`` in ``MERGE_HEAD`` (empty = clear it), no stale
    ``MERGE_MSG``/``MERGE_MODE`` so the next ``git commit`` either creates a merge of exactly these parents or an
    ordinary commit."""
    clear_merge_state(workdir)
    if parents:
        git_dir = Path(_git(workdir, "rev-parse", "--absolute-git-dir").stdout.decode().strip())
        (git_dir / "MERGE_HEAD").write_text("\n".join(parents) + "\n", encoding="ascii")


def _snapshot_merge_state(workdir: str) -> tuple[Path, dict[str, bytes | None]]:
    """The host's pending merge-state files before a result is taken over, for rollback."""
    git_dir = Path(_git(workdir, "rev-parse", "--absolute-git-dir").stdout.decode().strip())
    return git_dir, {
        name: (git_dir / name).read_bytes() if (git_dir / name).exists() else None for name in _MERGE_STATE_FILES
    }


def _restore_merge_state(git_dir: Path, state: dict[str, bytes | None]) -> None:
    """Put pending merge state back after a failed result takeover."""
    for name, content in state.items():
        path = git_dir / name
        if content is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(content)


def apply_result(ex: Exchange, workdir: str) -> bool:
    """Take over the container's result bundle into the worktree. False = no result.

    A merge in the result is kept as merge state (``MERGE_HEAD``), so the next git commit records
    the merge parents instead of squashing the merged-in commits into the run's own changes. A
    failed takeover restores the pending merge state it found (and ``git apply`` applies all or
    nothing), so the worktree stays as it was before the takeover.

    Raises:
        SandboxError: bundle invalid/not a regular file, unsafe path or the diff cannot be applied.
        SandboxResultRejected: the result failed validation (a permanent rejection when ``retryable``
            is false; a history rewrite is ``retryable``)."""
    git_dir, merge_state = _snapshot_merge_state(workdir)
    try:
        _record_merges(workdir, ())  # no stale merge state from a result whose merge was not committed
        bundle = ex.result_bundle
        if not os.path.lexists(bundle):
            return False
        st = os.lstat(bundle)
        if not stat.S_ISREG(st.st_mode):  # no symlink to host files
            raise SandboxResultRejected(t("sandbox.result_rejected_result_bundle_is"))
        if st.st_size > MAX_BUNDLE_BYTES:
            raise SandboxResultRejected(
                t("sandbox.result_rejected_result_bundle_too", v1=st.st_size, v2=MAX_BUNDLE_BYTES)
            )
        _git(
            workdir,
            "-c",
            "fetch.fsckObjects=true",
            "-c",
            "transfer.fsckObjects=true",
            "fetch",
            "-q",
            "--no-tags",
            "--no-write-fetch-head",
            str(bundle),
            f"+HEAD:{ex.result_ref}",
        )
        if not _result_history_is_sound(ex, workdir):
            raise SandboxResultRejected(t("sandbox.result_rejected_does_not_descend"), retryable=True)
        diff_args = ("--no-renames", "--no-ext-diff", "--no-textconv", ex.base, ex.result_ref)
        raw = _git(workdir, "diff", "--raw", "-z", *diff_args).stdout.decode(errors="surrogateescape")
        _reject_unsafe_entries(_parse_raw_diff(raw))
        patch = _git(workdir, "diff", "--binary", *diff_args).stdout
        if len(patch) > MAX_PATCH_BYTES:
            raise SandboxResultRejected(t("sandbox.result_rejected_patch_too_large", v1=len(patch), v2=MAX_PATCH_BYTES))
        if patch:
            _git(workdir, "apply", "--binary", "--whitespace=nowarn", "-", stdin=patch)
        _record_merges(workdir, _result_merge_parents(ex, workdir))
        return True
    except BaseException:
        _restore_merge_state(git_dir, merge_state)
        raise


def discard_exchange(ex: Exchange, workdir: str) -> None:
    """Remove refs and temporary directory (best effort, idempotent)."""
    for ref in (ex.ref, ex.result_ref):
        _run_git(workdir, "update-ref", "-d", ref)
    shutil.rmtree(ex.tmpdir, ignore_errors=True)


def stop_exchange(ex: Exchange, stop: Callable[[str], None] | None = None) -> SandboxError | None:
    """Stop the execution's runtime once its result bundle is written/copied out; the error or None.

    The sandbox side of finishing: after a timeout/kill of the client process it may keep running
    and still write to `/out` while we read. ``stop`` is the stop of the execution's own runtime;
    without it, the configured runtime's (``execution.registry``)."""
    if not ex.session_id:
        return None
    try:
        (stop or _runtime().stop)(ex.session_id)
        return None
    except SandboxError as e:
        return e
    except OSError as e:
        return SandboxError(str(e))


def finish_host(ex: Exchange, workdir: str) -> SandboxError | None:
    """Check and apply the result bundle on the host, then drop the exchange; the error or None.

    Host side of finishing, not time-limited: once the result is being checked/applied it is not
    abandoned halfway. A failed takeover leaves the worktree as it was (:func:`apply_result`)."""
    try:
        apply_result(ex, workdir)
        return None
    except SandboxError as e:
        return e
    except OSError as e:
        return SandboxError(str(e))
    finally:
        discard_exchange(ex, workdir)


def finish_exchange(ex: Exchange, workdir: str, stop: Callable[[str], None] | None = None) -> SandboxError | None:
    """After process end: stop the execution, take over the result and clean up.

    The error (typed, see ``SandboxResultRejected``) or None. The runtime is stopped before the
    host checks and applies the result; a result rejected is discarded."""
    try:
        error = stop_exchange(ex, stop)
    except BaseException:
        discard_exchange(ex, workdir)
        raise
    if error is not None:
        discard_exchange(ex, workdir)
        return error
    return finish_host(ex, workdir)


def _runtime() -> SandboxRuntime:
    """The configured isolated sandbox runtime (chosen by ``execution.registry``, default Docker).

    Raises:
        SandboxError: unknown or unavailable runtime."""
    from .execution.registry import create_runtime  # local: the registry's adapters import this module

    return create_runtime()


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
        gh_dir = Path(exchange.tmpdir) / DOCKER_GH_DIR_NAME
        mounts += ["-v", f"{gh_dir}:{DOCKER_GH_DIR}:ro"]
    cmd: list[str] = [
        "docker",
        "run",
        "--rm",
        "--init",
        "-i",  # append stdin: the prompt comes via stdin (_oneshot.send_prompt)
        "--name",
        container_name(session_id),
        "--label",
        AGENT_LABEL,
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
        cfg.cpus,
        "--pids-limit",
        str(cfg.pids_limit),
        "--read-only",
        "--tmpfs",
        # Shell steps: test runners and build tools may put executables in /tmp; agents keep the default (noexec).
        f"/tmp:rw,exec,mode=1777,size={cfg.tmp_size}" if shell else f"/tmp:size={cfg.tmp_size}",  # NOSONAR # nosec B108 # container-private tmpfs, not the host /tmp
        # HOME of the agent CLIs (config, caches). Own tmpfs options → mode explicit,
        # otherwise root:755 and not writable for the agent user.
        "--tmpfs",
        f"{SANDBOX_ENV_OVERRIDES['HOME']}:rw,mode=1777,size={SMALL_TMPFS_SIZE}",  # NOSONAR # container-private tmpfs in its own mount namespace
        # Working clone: exec (the agent's build/test tools), size limited.
        "--tmpfs",
        f"{WORK_DIR}:rw,exec,mode=1777,size={cfg.work_size}",  # NOSONAR # container-private tmpfs in its own mount namespace
        "-u",
        cfg.effective_user,
        *mounts,
        "-w",
        WORK_DIR,
    ]
    for key in sorted(env):
        if key in SANDBOX_ENV_STRIP:
            continue
        cmd += ["-e", key]
    for key, value in SANDBOX_ENV_OVERRIDES.items():
        cmd += ["-e", f"{key}={value}"]
    if cfg.proxy_url:
        # Upper and lower case: curl/wget read only `http_proxy`, others only the uppercase ones.
        for name, value in (
            ("HTTP_PROXY", cfg.proxy_url),
            ("HTTPS_PROXY", cfg.proxy_url),
            ("NO_PROXY", NO_PROXY_HOSTS),
        ):
            cmd += ["-e", f"{name}={value}", "-e", f"{name.lower()}={value}"]
    cmd += ["--entrypoint", "sh", cfg.image, "-c", entrypoint_script(), "fabrikant-sandbox", exchange.ref]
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
    extra = {k: v for k, v in host.items() if k.startswith(_DOCKER_CLI_ENV_PREFIXES) or k in _DOCKER_CLI_ENV_NAMES}
    return {**base, **extra}


def stop_container(session_id: str) -> None:
    """Best-effort `docker rm -f` — idempotent (no-op if the container is gone)."""
    # Docker daemon hangs: cancel() should not hang with it.
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):  # OSError: docker not installed
        subprocess.run(
            ["docker", "rm", "-f", container_name(session_id)],
            capture_output=True,
            text=True,
            timeout=DOCKER_TIMEOUT,
        )


def sweep_stale_containers() -> int:
    """Removes orphaned agent containers (crash/host reboot); returns the number removed.

    Call ONLY at server start before the first run — otherwise active runs would be hit.
    Best effort: no docker/timeout/error → warning, never an abort of the start."""
    try:
        ls = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"label={AGENT_LABEL}"],
            capture_output=True,
            text=True,
            timeout=DOCKER_TIMEOUT,
        )
        ids = ls.stdout.split() if ls.returncode == 0 else []
        if ids:
            subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, text=True, timeout=DOCKER_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning(t("sandbox.sandbox_sweep_skipped_s"), e)
        return 0
    return len(ids)


# ── Shell steps in the sandbox (`sandboxed: true`, ADR 0054: repo code does not run on the host) ──


def origin_branch_ref(branch: str) -> str:
    """The host's remote-tracking ref of `branch` on `origin` (e.g. a result anchor, #581)."""
    return f"{_REMOTE_REFS}origin/{branch}"


def default_branch_refs(workdir: str) -> tuple[str, ...]:
    """The worktree's remote default branch as a ref (`origin/HEAD`, else `origin/main|master`) — the
    usual diff base of lint/test scripts (`--base origin/main`). Empty when there is none."""
    head = _run_git(workdir, "symbolic-ref", "-q", f"{_REMOTE_REFS}origin/HEAD").stdout.decode().strip()
    candidates = (head, f"{_REMOTE_REFS}origin/main", f"{_REMOTE_REFS}origin/master")
    refs: list[str] = []
    for ref in filter(None, candidates):
        if _run_git(workdir, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}").returncode == 0:
            refs.append(ref)
            break
    return tuple(refs)


def run_shell(
    session_id: str,
    cmd: str,
    workdir: str,
    env: dict[str, str],
    timeout: float,
    helper_files: tuple[str, ...] = (),
    cancel=None,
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

    reject_escaping_symlinks(workdir)  # before git follows the path to a worktree
    runtime = _runtime()
    request = ExecutionRequest(
        session_id=session_id,
        cmd=("sh", "-c", cmd),
        workdir=workdir,
        env=env,
        helper_files=helper_files,
        shell_step=True,
        extra_refs=default_branch_refs(workdir),
    )
    return run(runtime, request, timeout, stdin=subprocess.DEVNULL, cancel=cancel)
