"""Project overview payload (issue #642): identity, execution, roles/models and path vars.

Pure shaping of one loaded spec into JSON-able data for the project page and the one-line location
summary shown on runs and decision requests. Never emits secret *values*: only path-like variables
(their resolved server path plus an ``exists`` hint) and environment variable *names*.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .. import config, sandbox, spec_sources
from ..connections import AGENT_STEP_TYPES, ConnectionKind, InvalidConnection, resolve_connection, resolve_step
from ..hosting import HostingConfigError, get_provider
from ..hosting.base import repo_host
from ..secrets import is_secret_key
from ..specs import snapshot, spec_hash
from ..specs.expand import placeholders, resolve_vars

_ROLE_SUFFIXES = ("_backend", "_model", "_connection")
_PATH_PREFIXES = ("/", "~/", "./", "../", "$HOME", "${HOME}")
_PATH_NAME_SUFFIXES = ("_dir", "_path", "_file", "_root")
_NON_PATH_NAME_SUFFIXES = ("_model", "_backend")
_HOME_VAR_RE = re.compile(r"\$(?:HOME\b|\{HOME\})")


@dataclass(frozen=True)
class Role:
    """Who works in a role: a ``<role>_backend``/``_model``/``_connection`` variable or an agent step."""

    role: str
    backend: str = ""
    model: str = ""
    connection: str = ""
    connection_ok: bool = True  # False: the run would refuse the connection (unknown, or of another backend)

    def covers(self, other: Role) -> bool:
        """Whether ``other`` runs on the same backend, model and connection, so it needs no row of its own."""
        return other.connection_ok and replace(other, role=self.role) == self


def _steps(spec: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """``(loop name, step)`` for every step of the (expanded) spec."""
    loops = spec.get("loops")
    for lname, ldef in (loops if isinstance(loops, dict) else {}).items():
        steps = ldef.get("steps") if isinstance(ldef, dict) else None
        for step in steps or []:
            if isinstance(step, dict):
                yield str(lname), step


def _repo_ref(spec: dict[str, Any], vars_: dict[str, Any]) -> str:
    """The project's repository: ``github:``, then the ``repo`` variable, then the first step that names one
    (``with: repo:`` of a template)."""
    in_steps = (step.get("repo") for _, step in _steps(spec))
    for value in (spec.get("github"), vars_.get("repo"), *in_steps):
        if isinstance(value, str) and value.strip() and not placeholders(value):
            return value.strip()
    return ""


def _shown_repo(ref: str) -> str:
    """``ref`` as the page may show it: a URL without user info, query and fragment, "" when it may hold a password
    that cannot be told apart from the rest."""
    if "://" not in ref:
        return ref if "@" not in ref or ref.startswith("git@") else ""
    try:
        host, parts = repo_host(ref), urlsplit(ref)
    except ValueError:  # includes HostingConfigError
        return ""
    if "@" in f"{parts.path}{parts.query}{parts.fragment}":  # a `/`, `?` or `#` in the password cut the host off
        return ""
    return f"{parts.scheme}://{host or ''}{parts.path}"


def _repo_url(ref: str, spec: dict[str, Any]) -> str:
    """The repository's page on the project's code host, "" without one. The page renders it as ``href`` and the
    value comes from the spec, so only http(s) passes."""
    if not ref:
        return ""
    try:
        url = get_provider(ref, spec).repo_url(ref)
    except HostingConfigError:
        return ""
    return url if url.startswith(("https://", "http://")) else ""


def _spec_source(path: Path, spec: dict[str, Any]) -> dict[str, str]:
    """Spec path, source kind (``git`` for a target-repo spec, else ``file``) and content hash."""
    kind = "git" if path.parent.name in spec_sources.TARGET_SPEC_DIR_NAMES else "file"
    digest = ""
    try:
        if path.is_file():
            digest = spec_hash(path)
        else:
            snap = snapshot.build_snapshot(spec)
            digest = str(snap.get("hash") or snapshot.snapshot_hash(snap))
    except (OSError, ValueError):
        digest = ""
    return {"path": str(path), "kind": kind, "hash": digest}


def _step_role(label: str, step: dict[str, Any]) -> Role:
    """The backend, model and connection the step runs on, resolved like the engine does (default connection
    included)."""
    try:
        resolved, connection = resolve_step(step, with_secret=False)
        ok = True
    except InvalidConnection:
        resolved, connection, ok = step, str(step.get("connection") or ""), False
    return Role(label, str(resolved.get("backend") or ""), str(resolved.get("model") or ""), connection, ok)


def _step_roles(spec: dict[str, Any]) -> list[Role]:
    return [
        _step_role(f"{lname}/{step.get('name') or step['type']}", step)
        for lname, step in _steps(spec)
        if step.get("type") in AGENT_STEP_TYPES
    ]


def _var_role(name: str, vars_: dict[str, Any], steps: list[Role]) -> Role:
    """The role that ``<name>_backend``, ``<name>_model`` and ``<name>_connection`` describe. A missing backend or
    model comes from the connection, a backend also from a step with the same model (template defaults live there)."""
    backend, model, connection = (str(vars_.get(f"{name}{suffix}") or "") for suffix in _ROLE_SUFFIXES)
    conn = resolve_connection(connection, ConnectionKind.AGENT, with_secret=False) if connection else None
    if conn is not None:
        backend, model = backend or conn.driver, model or conn.model
    if not backend and model:
        backend = next((s.backend for s in steps if s.model == model and s.backend), "")
    usable = conn is not None and backend == conn.driver
    return Role(name, backend, model, connection, connection_ok=usable or not connection)


def _roles(spec: dict[str, Any], vars_: dict[str, Any]) -> list[Role]:
    """The roles named by variables, then every agent step that runs on something else."""
    steps = _step_roles(spec)
    names = sorted({str(k).removesuffix(s) for k in vars_ for s in _ROLE_SUFFIXES if str(k).endswith(s)})
    named = [_var_role(name, vars_, steps) for name in names]
    return named + [step for step in steps if not any(role.covers(step) for role in named)]


def _looks_like_path(value: str, name: str = "") -> bool:
    """Whether a variable value looks like a filesystem path (not a URL, model or repo slug)."""
    if "://" in value:
        return False
    lowered = name.lower()
    if any(char.isspace() for char in value):  # a command line, unless the name says path
        return value.startswith(_PATH_PREFIXES) and lowered.endswith(_PATH_NAME_SUFFIXES)
    if value.startswith(_PATH_PREFIXES):
        return True
    return lowered.endswith(_PATH_NAME_SUFFIXES) and not lowered.endswith(_NON_PATH_NAME_SUFFIXES)


def _path_var(name: str, raw: str, base: Path | None) -> dict[str, object] | None:
    """One path variable with ``$HOME`` and ``~`` expanded and an existence hint; None when it is no path or its
    value is only known in a run.

    Decides on the raw value and expands nothing else: any other ``$...`` reference is skipped instead of reading
    the server environment (which could expose secret values)."""
    if not _looks_like_path(raw, name) or placeholders(raw) or "$" in _HOME_VAR_RE.sub("", raw):
        return None
    try:
        path = Path(_HOME_VAR_RE.sub(lambda _: str(Path.home()), raw)).expanduser()
    except RuntimeError:  # no home directory, or `~user` of an unknown user
        return {"name": name, "value": raw, "exists": False}
    if not path.is_absolute() and base is not None:
        path = base / path
    try:
        exists = path.exists()
    except OSError:
        exists = False
    return {"name": name, "value": str(path), "exists": exists}


def _path_vars(vars_: dict[str, Any], root: str) -> list[dict[str, object]]:
    """The path-like variables, without those whose name says secret."""
    base = Path(root) if root else None
    named = ((str(key), value) for key, value in vars_.items())
    rows = (
        _path_var(name, value.strip(), base)
        for name, value in sorted(named, key=lambda item: item[0])
        if isinstance(value, str) and not is_secret_key(name)
    )
    return [row for row in rows if row is not None]


def _sandbox_payload(spec: dict[str, Any]) -> dict[str, str]:
    """Effective sandbox image and resources: spec overrides over the installation defaults."""
    try:
        base = sandbox.SandboxConfig.from_env()
    except RuntimeError:  # invalid FABRIKANT_SANDBOX_PIDS_LIMIT: still show the other env defaults
        base = sandbox.SandboxConfig(
            image=os.environ.get(sandbox.IMAGE_VAR) or sandbox.DEFAULT_IMAGE,
            memory=os.environ.get(sandbox.MEMORY_VAR) or sandbox.DEFAULT_MEMORY,
            cpus=os.environ.get(sandbox.CPUS_VAR) or sandbox.DEFAULT_CPUS,
        )
    overrides = sandbox.SandboxOverrides.from_spec(spec)
    try:
        cfg = overrides.apply(base)
    except ValueError:  # an image name this installation does not configure: show the name
        cfg = replace(overrides, image="").apply(base)
        cfg = replace(cfg, image=overrides.image)
    return {
        "image": cfg.image,
        "cpus": cfg.cpus,
        "memory": cfg.memory,
        "cpu_request": cfg.cpu_request or "",
        "memory_request": cfg.memory_request or "",
    }


def project_overview(spec: dict[str, Any], *, name: str) -> dict[str, Any]:
    """Overview payload for one loaded spec: identity, execution, roles/models, path vars, env names."""
    raw_vars = spec.get("vars")
    vars_: dict[str, Any]
    try:
        vars_ = resolve_vars(raw_vars) if isinstance(raw_vars, dict) else {}
    except ValueError:
        vars_ = raw_vars if isinstance(raw_vars, dict) else {}
    raw_repo = spec.get("repo")
    repo_spec: dict[str, Any] = raw_repo if isinstance(raw_repo, dict) else {}
    ref = _repo_ref(spec, vars_)
    shown_repo = _shown_repo(ref)
    root = str(spec.get("root") or "")
    raw_env = spec.get("env")
    env: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
    return {
        "project": name,
        "identity": {
            "spec": _spec_source(Path(str(spec.get("_path") or "")), spec),
            "repo": shown_repo,
            "repo_url": _repo_url(ref, spec) if shown_repo else "",
            "branch": str(repo_spec.get("branch") or "-"),
            "root": root,
            "folder": str(repo_spec.get("subpath") or ""),
        },
        "execution": {
            "sandbox": _sandbox_payload(spec),
            "worktrees_dir": str(config.WORKTREES_DIR),
            "egress": sandbox.EGRESS_AGENT,
            "max_parallel": spec.get("max_parallel"),
        },
        "roles": [asdict(role) for role in _roles(spec, vars_)],
        "path_vars": _path_vars(vars_, root),
        "env_names": sorted(str(k) for k in env),
    }
