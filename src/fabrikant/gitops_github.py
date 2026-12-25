"""GitHub identity, token and environment resolution, including the ``gh`` wrapper (extracted from ``gitops``).

Implements the dual-identity token resolution (ADR 0010), project token-file overrides,
token-expiry preflight (#534) and the per-call ``gh`` wrapper. Patchable collaborators
are resolved through the :mod:`fabrikant.gitops` facade at call time.
"""

from __future__ import annotations

import logging
import math
import os
import re
import shlex
import shutil
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

from . import config
from .failures import SetupError
from .i18n import t


def _g() -> ModuleType:
    """The :mod:`fabrikant.gitops` facade, resolved lazily (tests patch ``gitops.*``)."""
    from . import gitops

    return gitops


DEFAULT_ENV_FILE = config.DEFAULT_ENV_FILE
GH_TOKEN_ENV = {"dev": "GITHUB_TOKEN", "reviewer": "GITHUB_REVIEWER_TOKEN"}
GITHUB_API = "https://api.github.com"
GH_CLI_TOKEN_VAR = "GH_TOKEN"  # `gh` prefers GH_TOKEN over GITHUB_TOKEN  # nosec B105 # env var name, not a secret
GITHUB_TOKEN_VARS = (GH_CLI_TOKEN_VAR, *GH_TOKEN_ENV.values())
ENV_FILE_VAR = "FABRIKANT_ENV_FILE"
# Set by `github_env`: the identity of the agent env, so an isolated runtime can keep the token fresh (#573).
GH_IDENTITY_VAR = "FABRIKANT_GH_IDENTITY"
# Project token file for subprocesses: marks FABRIKANT_ENV_FILE as a project override so that
# fabrikant code in the subprocess (`fabrikant.push`, relay CLI) ignores inherited global token env values.
PROJECT_ENV_FILE_VAR = "FABRIKANT_PROJECT_ENV_FILE"
COMMIT_VIA_VAR = "FABRIKANT_COMMIT_VIA"
# Identity/control keys a step's `env:` must not set: fabrikant derives them from `github_identity` (#594).
IDENTITY_ENV_VARS = (GH_IDENTITY_VAR, ENV_FILE_VAR, PROJECT_ENV_FILE_VAR)
# GitHub-specific spec fields (project level): token file only for this project (other
# installation/org, PAT as reviewer) and commit path (`api` = commits signed by GitHub, see
# `apicommit`). Implementation detail of the GitHub integration: belongs with the provider ports
# (PR #437) in the GitHub adapter's config.
SPEC_ENV_FILE_KEY = "github_env_file"
SPEC_COMMIT_VIA_KEY = "commit_via"
COMMIT_VIA_GIT = "git"
COMMIT_VIA_API = "api"
COMMIT_VIA_MODES = (COMMIT_VIA_GIT, COMMIT_VIA_API)

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProjectGitHub:
    """GitHub-specific settings of a project that apply to all steps of a run."""

    env_file: Path | None = None
    commit_via: str | None = None

    @classmethod
    def from_spec(cls, spec: dict | None) -> ProjectGitHub:
        spec = spec or {}
        raw = spec.get(SPEC_ENV_FILE_KEY)
        env_file = Path(os.path.expandvars(str(raw))).expanduser() if raw else None
        return cls(env_file=env_file, commit_via=spec.get(SPEC_COMMIT_VIA_KEY) or None)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> ProjectGitHub:
        """Counterpart to :meth:`env`: settings a run has handed down to its subprocess."""
        environ = os.environ if environ is None else environ
        raw = environ.get(PROJECT_ENV_FILE_VAR, "").strip()
        return cls(env_file=Path(raw) if raw else None, commit_via=environ.get(COMMIT_VIA_VAR, "").strip() or None)

    def env(self) -> dict[str, str]:
        """Env addition for subprocesses (shell steps, agent, relay CLI)."""
        env = {ENV_FILE_VAR: str(self.env_file), PROJECT_ENV_FILE_VAR: str(self.env_file)} if self.env_file else {}
        if self.commit_via:
            env[COMMIT_VIA_VAR] = self.commit_via
        return env


_project: ContextVar[ProjectGitHub | None] = ContextVar("fabrikant_project_github", default=None)


def _current() -> ProjectGitHub:
    """Active context (`project_github`), otherwise the env inherited from the run (subprocess)."""
    return _g()._project.get() or ProjectGitHub.from_env()


@contextmanager
def project_github(spec: dict | None) -> Iterator[None]:
    """Activate the spec's GitHub settings (`github_env_file`, `commit_via`) within the block.

    Applies per thread/context: runs, trigger polls and subprocesses started from them
    (`subprocess_env`) of a project see only its identities and commit path."""
    g = _g()
    token = g._project.set(ProjectGitHub.from_spec(spec))
    try:
        yield
    finally:
        g._project.reset(token)


def token_env_file() -> Path:
    """Current token file: project override → FABRIKANT_ENV_FILE → default."""
    return _g()._current().env_file or Path(os.environ.get(ENV_FILE_VAR, DEFAULT_ENV_FILE))


def commit_via() -> str:
    """Commit path: project (`commit_via`) → env FABRIKANT_COMMIT_VIA (subprocesses) → `git`."""
    return _g()._current().commit_via or os.environ.get(COMMIT_VIA_VAR, "").strip() or COMMIT_VIA_GIT


def subprocess_env() -> dict[str, str]:
    """Env addition for subprocesses so they use the same token file and the same commit path."""
    return _g()._current().env()


def cleared_tokens() -> dict[str, str]:
    """All hosting token variables empty — subprocess without identity (`gh` ignores empty values).

    Covers GitHub and GitLab (single + role tokens), so a token-less sandbox step
    carries no code-host credential regardless of the project host."""
    from .hosting.gitlab import GITLAB_ROLE_TOKEN_ENV
    from .hosting.gitlab import TOKEN_ENV as GITLAB_TOKEN_ENV

    return dict.fromkeys((*GITHUB_TOKEN_VARS, GITLAB_TOKEN_ENV, *GITLAB_ROLE_TOKEN_ENV.values()), "")


def token_overrides() -> dict[str, str]:
    """GitHub token overrides a subprocess with a project token file gets (empty value: remove/clear).

    Empty without `github_env_file`. Otherwise only the GitHub variables are touched:
    GH_TOKEN/GITHUB_TOKEN = the project's builder token, GITHUB_REVIEWER_TOKEN empty.
    Other hosts' tokens (``FABRIKANT_GITLAB_TOKEN``) stay as they are."""
    if not _g()._current().env_file:
        return {}
    overrides = dict.fromkeys(GITHUB_TOKEN_VARS, "")
    dev = _g()._gh_token_safe("dev")
    if dev:
        overrides[GH_CLI_TOKEN_VAR] = overrides[GH_TOKEN_ENV["dev"]] = dev
    else:
        _logger.warning(
            "%s", t("gitops.fabrikant_warning_missing_in", v1=GH_TOKEN_ENV["dev"], v2=_g().token_env_file())
        )
    return overrides


def process_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Complete env for a run's subprocess without an identity: `base` (default `os.environ`) + project.

    GitLab role tokens never reach a host step without an identity, on any project. On a GitLab
    project the GitHub token variables are dropped as well, also with a project token file: no
    mixing of hosts (ADR 0062 amendment decision 6). The general ``FABRIKANT_GITLAB_TOKEN`` stays
    available as before. On GitHub, with a project token file, inherited token variables are
    replaced: GH_TOKEN/GITHUB_TOKEN by the project's builder token (for `gh` and scripts),
    GITHUB_REVIEWER_TOKEN is dropped (fabrikant then reads it from the file) — global values
    belong to a different identity."""
    from .hosting import select as hosting_select
    from .hosting.gitlab import GITLAB_ROLE_TOKEN_ENV

    env = dict(os.environ if base is None else base)
    for key in GITLAB_ROLE_TOKEN_ENV.values():
        env.pop(key, None)
    if hosting_select.resolve_kind() == "gitlab":
        for key in GITHUB_TOKEN_VARS:
            env.pop(key, None)
    else:
        for key, value in _g().token_overrides().items():
            if value:
                env[key] = value
            else:
                env.pop(key, None)
    env.update(_g()._current().env())
    return env


def _gh_token_safe(role: str = "dev") -> str:
    """Token for a GitHub identity (fresh per call: env → token file).

    The file is re-read on EVERY call so the external gh-token-refresh
    (1h installation token) takes effect without a restart. With a project override (`project_github`)
    only its file counts: global GITHUB_TOKEN env values belong to a different identity."""
    env_key = GH_TOKEN_ENV.get(role)
    if env_key is None:
        raise ValueError(f"unknown GitHub role: {role!r} (allowed: {list(GH_TOKEN_ENV)})")
    tok = "" if _g()._current().env_file else os.environ.get(env_key, "").strip()
    if tok:
        return tok
    return _g().token_from_env_file(_g().token_env_file(), env_key)


def _env_file_value(env_file: Path, key: str) -> str:
    """The value of ``key`` in an env file; empty if the file or the key is missing."""
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            m = re.match(rf'^{re.escape(key)}=["\']?([^"\']+)', line)
            if m:
                return m.group(1)
    return ""


def token_from_env_file(env_file: Path, env_key: str) -> str:
    """The value of ``env_key`` in the token file ``env_file``; empty if the file or the key is missing."""
    return _g()._env_file_value(env_file, env_key)


# Safety margin before a sandbox step starts: a token this close to expiry would otherwise fail mid-run (#534).
TOKEN_EXPIRY_MARGIN_S = 300.0
# GitHub App installation tokens (`ghs_…`) live one hour from minting. Without `<KEY>_EXPIRES_AT` metadata (older
# refresher versions) the token file's mtime gives the latest possible expiry: every write to the file bumps it, also
# one of another role's token, so it can prove a token stale but never fresh.
_INSTALLATION_TOKEN_LIFETIME_S = 3600.0


def parse_token_expiry(value: object) -> float | None:
    """Token expiry metadata → UTC epoch seconds; ISO-8601 (``Z``, offset or naive UTC) and epoch numbers."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        pass
    else:
        return number if math.isfinite(number) else None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def token_expiry_from_env_file(env_file: Path, env_key: str, token: str) -> float | None:
    """Expiry of a file-sourced token: its own ``<KEY>_EXPIRES_AT``, else for ``ghs_`` tokens the latest possible
    one (file mtime + 1h)."""
    explicit = _g().parse_token_expiry(_g()._env_file_value(env_file, f"{env_key}_EXPIRES_AT"))
    if explicit is not None:
        return explicit
    if token.startswith("ghs_") and env_file.is_file():
        try:
            return env_file.stat().st_mtime + _INSTALLATION_TOKEN_LIFETIME_S
        except OSError:
            return None
    return None


def _token_and_expiry(role: str = "dev") -> tuple[str, float | None]:
    """Token and its expiry, following the same precedence as :func:`_gh_token_safe`."""
    env_key = GH_TOKEN_ENV.get(role)
    if env_key is None:
        raise ValueError(f"unknown GitHub role: {role!r} (allowed: {list(GH_TOKEN_ENV)})")
    project = _g()._current().env_file
    env_tok = "" if project else os.environ.get(env_key, "").strip()
    if env_tok:
        expiry = _g().parse_token_expiry(os.environ.get(f"{env_key}_EXPIRES_AT"))
        if expiry is None:
            file = _g().token_env_file()
            if _g().token_from_env_file(file, env_key) == env_tok:
                expiry = _g().token_expiry_from_env_file(file, env_key, env_tok)
        return env_tok, expiry
    file = _g().token_env_file()
    tok = _g().token_from_env_file(file, env_key)
    if not tok:
        return "", None
    return tok, _g().token_expiry_from_env_file(file, env_key, tok)


def token_expiry(role: str = "dev") -> float | None:
    """Expiry (UTC epoch seconds) of the role's current token, or ``None`` when unknown."""
    return _g()._token_and_expiry(role)[1]


def token_expiry_problem(
    role: str = "dev",
    *,
    timeout_s: float = 0.0,
    margin_s: float = TOKEN_EXPIRY_MARGIN_S,
    now: float | None = None,
) -> str | None:
    """Why a sandbox step of ``timeout_s`` must not start with this role's token, or ``None`` if fresh/unknown.

    The token must outlive the step by ``margin_s``, so finished work never meets an expired one (#534). A token the
    token file carries only needs the margin: the sandbox runtimes deliver its rotations while the step runs (#573),
    and a 1h installation token could never cover a longer step. GitLab tokens are static project access tokens, not
    GitHub installation tokens, so the check does not apply to GitLab projects (ADR 0062 amendment decision 6)."""
    from .hosting import select as hosting_select

    if hosting_select.resolve_kind() == "gitlab":
        return None
    tok, expiry = _g()._token_and_expiry(role)
    if not tok or expiry is None:
        return None
    remaining = expiry - (time.time() if now is None else now)
    refreshed_in_step = bool(_g().token_from_env_file(_g().token_env_file(), GH_TOKEN_ENV[role]))
    if remaining > margin_s + (0.0 if refreshed_in_step else timeout_s):
        return None
    seconds = int(max(0.0, math.ceil(remaining)))
    return t("gitops.github_token_expiring", role=role, seconds=seconds)


def token_source(env: Mapping[str, str]) -> tuple[str, str]:
    """Where a fresh token of ``env``'s identity (`GH_IDENTITY_VAR`) is read: (token file, key); empty without one.

    The token file carried by the env mapping (``PROJECT_ENV_FILE_VAR``/``ENV_FILE_VAR``) wins over the ambient
    context: a runtime may be called outside the project's ``project_github`` block and must still read the
    project's ``github_env_file``, not the global default."""
    env_key = GH_TOKEN_ENV.get(env.get(GH_IDENTITY_VAR, ""))
    if not env_key:
        return "", ""
    raw = env.get(PROJECT_ENV_FILE_VAR, "").strip() or env.get(ENV_FILE_VAR, "").strip()
    return (str(Path(raw)) if raw else str(_g().token_env_file()), env_key)


GH_WRAPPER_DIR = config.STATE_DIR / "gh-wrapper"
_GH_WRAPPER_TEMPLATE = """#!/bin/sh
# fabrikant: gh with a fresh identity token from FABRIKANT_ENV_FILE (the token lives only 1h, ADR 0010).
f="${{FABRIKANT_ENV_FILE:-{default_env_file}}}"
tok=$(sed -n -E "s/^{env_key}=[\\"']?([^\\"']+).*/\\1/p" "$f" 2>/dev/null | head -n 1)
if [ -n "$tok" ]; then GH_TOKEN=$tok; GITHUB_TOKEN=$tok; export GH_TOKEN GITHUB_TOKEN; fi
PATH={real_path}
export PATH
exec {real_gh} "$@"
"""


def _gh_wrapper_dir(role: str, path: str) -> Path | None:
    """Directory with a `gh` wrapper that reads the token fresh per call from FABRIKANT_ENV_FILE.

    The env of a running agent process is fixed; runs with `timeout` > 1h would otherwise outlive
    their 1h token. If the env file or the key is missing, the token from the process env applies.
    None if no real `gh` is in the PATH."""
    wrapper_dir = _g().GH_WRAPPER_DIR / role
    clean_path = os.pathsep.join(p for p in path.split(os.pathsep) if p and Path(p) != wrapper_dir)
    real_gh = shutil.which("gh", path=clean_path)
    if not real_gh:
        return None
    script = _GH_WRAPPER_TEMPLATE.format(
        default_env_file=DEFAULT_ENV_FILE,
        env_key=GH_TOKEN_ENV[role],
        real_path=shlex.quote(clean_path),
        real_gh=shlex.quote(real_gh),
    )
    wrapper_dir.mkdir(parents=True, exist_ok=True)
    target = wrapper_dir / "gh"
    if not target.is_file() or target.read_text() != script:
        tmp = wrapper_dir / f".gh.{os.getpid()}"
        tmp.write_text(script)
        tmp.chmod(0o755)
        tmp.replace(target)  # atomic: parallel runs never see a half-written script
    return wrapper_dir


def github_env(role: str) -> dict[str, str]:
    """Process env under which `gh`/`git` (credential helper `gh`) run as identity `role`.

    For agent subprocesses (`github_identity:`): without these variables `gh` uses the
    OS user's local login. RuntimeError if the role's token is missing.
    In addition a `gh` wrapper is put at the front of the PATH that reads the token fresh per call from
    FABRIKANT_ENV_FILE — so the agent process also survives runtimes > 1h. In the sandboxes that file is not
    visible: the Kubernetes client process keeps a token file in the pod's memory volume fresh and a `gh`
    wrapper there reads it per call (`GH_IDENTITY_VAR`); the Docker adapter refreshes a mounted role token
    file from the host the same way."""
    tok = _g()._gh_token(role)
    env = {"GH_TOKEN": tok, "GITHUB_TOKEN": tok, GH_IDENTITY_VAR: role, **_g().subprocess_env()}
    path = os.environ.get("PATH", os.defpath)
    wrapper_dir = _g()._gh_wrapper_dir(role, path)
    if wrapper_dir:
        env["PATH"] = f"{wrapper_dir}{os.pathsep}{path}"
    return env


def identity_env(role: str) -> dict[str, str]:
    """Process env under which a `github_identity:` step runs as identity ``role``.

    GitHub: :func:`github_env` (`gh` as the role). GitLab (selected by
    :func:`fabrikant.hosting.select.resolve_kind`): ``FABRIKANT_GITLAB_TOKEN`` set to
    the role's project access token, every other code-host token variable cleared, no
    GitHub identity marker (so sandbox runtimes do not deliver a GitHub token), and the
    provider selection handed down so helpers pick the same host. RuntimeError if the
    role's token is missing (the single-token fallback counts)."""
    from .hosting import select as hosting_select
    from .hosting.base import HostingError
    from .hosting.gitlab import GITLAB_ROLE_TOKEN_ENV, TOKEN_ENV, gitlab_token

    spec = hosting_select.current_spec()
    kind = hosting_select.resolve_kind(None)
    hosting_env = hosting_select.subprocess_env(spec)
    if kind != "gitlab":
        env = {**_g().github_env(role), **hosting_env}
        for key in (TOKEN_ENV, *GITLAB_ROLE_TOKEN_ENV.values()):
            env[key] = ""
        return env
    try:
        tok = gitlab_token(role)
    except (HostingError, OSError) as e:  # surface as a step error, not a crash; never include a token
        raise RuntimeError(f"no GitLab token for identity {role!r}: {e}") from e
    env = {**_g().cleared_tokens(), **hosting_env, **_g().subprocess_env()}
    env[TOKEN_ENV] = tok
    return env


def _gh_token(role: str = "dev") -> str:
    tok = _g()._gh_token_safe(role)
    if not tok:
        env_key = GH_TOKEN_ENV[role]
        raise SetupError(t("gitops.not_available_env_or", env_key=env_key, v2=_g().token_env_file()))
    return tok
