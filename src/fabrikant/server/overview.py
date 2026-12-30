"""Project overview payload (issue #642): identity, execution, roles/models and path vars.

Pure shaping of one loaded spec into JSON-able data for the project page and the one-line location
summary shown on runs and decision requests. Never emits secret *values*: only path-like variables
(their resolved server path plus an ``exists`` hint) and environment variable *names*.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from .. import config, sandbox, spec_sources
from ..connections import AGENT_STEP_TYPES, ConnectionKind, list_connections
from ..specs import snapshot, spec_hash
from ..specs.expand import resolve_vars

_ROLE_SUFFIXES = ("_backend", "_model", "_connection")
_PATH_PREFIXES = ("/", "~/", "./", "../", "$HOME", "${HOME}")
_PATH_NAME_SUFFIXES = ("_dir", "_path", "_file", "_root")
_NON_PATH_NAME_SUFFIXES = ("_model", "_backend")
_SECRET_NAME_WORDS = ("secret", "token", "password", "passwd", "key")
_REPO_SLUG_RE = re.compile(r"[\w.-]+/[\w.-]+")
_HOME_VAR_RE = re.compile(r"\$(?:HOME\b|\{HOME\})")


def _repo_ref(spec: dict[str, Any], vars_: dict[str, Any]) -> str:
    """Repository slug/URL (`github:` first, then the `repo` variable), without credentials in the URL."""
    raw = str(spec.get("github") or vars_.get("repo") or "").strip()
    scheme, sep, rest = raw.partition("://")
    if not sep:
        return raw
    # User info, query and fragment can all carry a token.
    authority, slash, path = re.split(r"[?#]", rest, maxsplit=1)[0].partition("/")
    return f"{scheme}://{authority.rpartition('@')[2]}{slash}{path}"


def _repo_url(ref: str) -> str:
    """Browsable URL for a repository reference ("" when there is none); bare ``owner/name`` targets github.com.

    Only http(s) becomes a link: the value comes from the spec, and the page renders it as ``href``."""
    if ref.lower().startswith(("https://", "http://")):
        return ref
    return f"https://github.com/{ref}" if _REPO_SLUG_RE.fullmatch(ref) else ""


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


def _agent_steps(spec: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """``(loop/step label, step)`` for every agent step of the (expanded) spec."""
    if not isinstance(spec.get("loops"), dict):
        return []
    out: list[tuple[str, dict[str, Any]]] = []
    for lname, ldef in (spec.get("loops") or {}).items():
        if not isinstance(ldef, dict):
            continue
        for step in ldef.get("steps") or []:
            if not isinstance(step, dict):
                continue
            step_type = step.get("type")
            agent_keys = any(k in step for k in ("backend", "model", "connection"))
            if step_type in AGENT_STEP_TYPES or (not step_type and agent_keys):
                label = step.get("name") or step_type or "agent"
                out.append((f"{lname}/{label}", step))
    return out


def _var_roles(
    vars_: dict[str, Any],
    connections: dict[str, Any],
    steps: list[tuple[str, dict[str, Any]]],
) -> list[dict[str, str]]:
    """Roles named by ``vars.*_backend``/``*_model``/``*_connection`` (and missing template backends)."""
    names = sorted({str(k).removesuffix(s) for k in vars_ for s in _ROLE_SUFFIXES if str(k).endswith(s)})
    roles: list[dict[str, str]] = []
    for role in names:
        backend = str(vars_.get(f"{role}_backend") or "")
        model = str(vars_.get(f"{role}_model") or "")
        conn_name = str(vars_.get(f"{role}_connection") or "")
        c = connections.get(conn_name) if conn_name else None
        if c is not None:
            backend = backend or str(c.driver or "")
            model = model or str(c.model or "")
        if not backend and model:
            # Template defaults live in the expanded agent steps, not in vars.
            backend = next(
                (
                    str(step.get("backend") or "")
                    for _, step in steps
                    if str(step.get("model") or "") == model and step.get("backend")
                ),
                "",
            )
        roles.append({"role": role, "backend": backend, "model": model, "connection": conn_name})
    return roles


def _step_roles(
    steps: list[tuple[str, dict[str, Any]]],
    connections: dict[str, Any],
    seen_connections: set[str],
) -> list[dict[str, str]]:
    """Agent steps with a named connection or a literal backend/model of their own."""
    roles: list[dict[str, str]] = []
    for label, step in steps:
        cname = str(step.get("connection") or "").strip()
        if cname:
            c = connections.get(cname)
            if c is None:
                continue
            override = bool(step.get("backend") or step.get("model"))
            if cname in seen_connections and not override:
                continue
            seen_connections.add(cname)
            roles.append(
                {
                    "role": label,
                    "backend": str(step.get("backend") or c.driver or ""),
                    "model": str(step.get("model") or c.model or ""),
                    "connection": cname,
                }
            )
            continue
        backend = str(step.get("backend") or "")
        model = str(step.get("model") or "")
        if backend or model:
            roles.append({"role": label, "backend": backend, "model": model, "connection": ""})
    return roles


def _roles(spec: dict[str, Any], vars_: dict[str, Any]) -> list[dict[str, str]]:
    """Backend and model per role from vars, named connections and agent steps."""
    try:
        connections = {c.name: c for c in list_connections(ConnectionKind.AGENT, with_secret=False)}
    except Exception:  # an unreadable connection store must not break the project page
        connections = {}
    steps = _agent_steps(spec)
    roles = _var_roles(vars_, connections, steps)
    seen = {r["connection"] for r in roles if r.get("connection")}
    return roles + _step_roles(steps, connections, seen)


def _looks_like_path(value: str, name: str = "") -> bool:
    """Whether a variable value looks like a filesystem path (not a URL, model or repo slug)."""
    if "://" in value:
        return False
    if value.startswith(_PATH_PREFIXES):
        return True
    lowered = name.lower()
    if lowered.endswith(_NON_PATH_NAME_SUFFIXES) or " " in value:
        return False
    return lowered.endswith(_PATH_NAME_SUFFIXES)


def _path_vars(vars_: dict[str, Any], root: str) -> list[dict[str, object]]:
    """Path-like variables with ``$HOME`` expanded and an existence hint (never a hard error).

    Decides on the raw value and expands only ``$HOME``: any other ``$...`` reference is skipped
    instead of reading the server environment (which could expose secret values)."""
    out: list[dict[str, object]] = []
    base = Path(root) if root else None
    for key in sorted(vars_):
        name = str(key)
        lowered = name.lower()
        if any(word in lowered for word in _SECRET_NAME_WORDS):
            continue
        raw = vars_[key]
        if not isinstance(raw, str) or not raw.strip():
            continue
        raw = raw.strip()
        if not _looks_like_path(raw, name):
            continue
        text = _HOME_VAR_RE.sub(lambda _: str(Path.home()), raw)
        if "$" in text:
            continue
        path = Path(text).expanduser()
        if not path.is_absolute() and base is not None:
            path = base / path
        try:
            exists = path.exists()
        except OSError:
            exists = False
        out.append({"name": name, "value": str(path), "exists": bool(exists)})
    return out


def _sandbox_payload(raw_sandbox: dict[str, Any]) -> dict[str, str]:
    """Effective sandbox image and resources: spec overrides over the installation defaults."""
    try:
        base = sandbox.SandboxConfig.from_env()
    except RuntimeError:  # invalid FABRIKANT_SANDBOX_PIDS_LIMIT: still show the other env defaults
        base = sandbox.SandboxConfig(
            image=os.environ.get(sandbox.IMAGE_VAR) or sandbox.DEFAULT_IMAGE,
            memory=os.environ.get(sandbox.MEMORY_VAR) or sandbox.DEFAULT_MEMORY,
            cpus=os.environ.get(sandbox.CPUS_VAR) or sandbox.DEFAULT_CPUS,
        )
    return {
        "image": str(raw_sandbox.get("image") or base.image),
        "cpus": str(raw_sandbox.get("cpus") or base.cpus),
        "memory": str(raw_sandbox.get("memory") or base.memory),
        "cpu_request": str(raw_sandbox.get("cpu_request") or base.cpu_request or ""),
        "memory_request": str(raw_sandbox.get("memory_request") or base.memory_request or ""),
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
    root = str(spec.get("root") or "")
    raw_sb = spec.get("sandbox")
    raw_sandbox: dict[str, Any] = raw_sb if isinstance(raw_sb, dict) else {}
    raw_env = spec.get("env")
    env: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
    return {
        "project": name,
        "identity": {
            "spec": _spec_source(Path(str(spec.get("_path") or "")), spec),
            "repo": ref,
            "repo_url": _repo_url(ref),
            "branch": str(repo_spec.get("branch") or "-"),
            "root": root,
            "folder": str(repo_spec.get("subpath") or ""),
        },
        "execution": {
            "sandbox": _sandbox_payload(raw_sandbox),
            "worktrees_dir": str(config.WORKTREES_DIR),
            "egress": str(spec.get("egress") or sandbox.EGRESS_AGENT),
            "max_parallel": spec.get("max_parallel"),
        },
        "roles": _roles(spec, vars_),
        "path_vars": _path_vars(vars_, root),
        "env_names": sorted(str(k) for k in env),
    }
