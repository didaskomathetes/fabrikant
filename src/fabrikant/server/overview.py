"""Project overview payload (issue #642): identity, execution, roles/models and path vars.

Pure shaping of one loaded spec into JSON-able data for the project page and the one-line location
summary shown on runs and decision requests. Never emits secret *values*: only path-like variables
(their resolved server path plus an ``exists`` hint) and environment variable *names*.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .. import config, sandbox, spec_sources
from ..connections import ConnectionKind, list_connections
from ..specs import snapshot, spec_hash
from ..specs.expand import resolve_vars


def _repo_ref(spec: dict[str, Any], vars_: dict[str, Any]) -> str:
    """Repository slug/URL (`github:` first, then the `repo` variable)."""
    raw = spec.get("github") or vars_.get("repo") or ""
    return str(raw).strip()


def _repo_url(ref: str) -> str:
    """Browsable URL for a repository reference; bare ``owner/name`` targets github.com."""
    if not ref:
        return ""
    if "://" in ref or ref.startswith("git@"):
        return ref
    return f"https://github.com/{ref}"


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


def _roles(spec: dict[str, Any], vars_: dict[str, Any]) -> list[dict[str, str]]:
    """Backend and model per role from ``vars.*_backend``/``*_model`` and named connections."""
    connections: dict[str, Any] = {}
    try:
        connections = {c.name: c for c in list_connections(ConnectionKind.AGENT, with_secret=False)}
    except Exception:  # an unreadable connection store must not break the project page
        connections = {}
    roles: list[dict[str, str]] = []
    names = sorted({str(k).removesuffix("_backend") for k in vars_ if str(k).endswith("_backend")})
    for role in names:
        backend = str(vars_.get(f"{role}_backend") or "")
        model = str(vars_.get(f"{role}_model") or "")
        conn_name = str(vars_.get(f"{role}_connection") or "")
        if conn_name and conn_name in connections:
            c = connections[conn_name]
            backend = backend or str(c.driver or "")
            model = model or str(c.model or "")
        roles.append({"role": role, "backend": backend, "model": model, "connection": conn_name})
    seen = {r["connection"] for r in roles if r.get("connection")}
    for lname, ldef in (spec.get("loops") or {}).items():
        for step in (ldef or {}).get("steps") or []:
            if not isinstance(step, dict):
                continue
            cname = str(step.get("connection") or "").strip()
            if not cname or cname in seen or cname not in connections:
                continue
            seen.add(cname)
            c = connections[cname]
            roles.append(
                {
                    "role": f"{lname}/{step.get('name') or step.get('type') or 'agent'}",
                    "backend": str(c.driver or ""),
                    "model": str(c.model or step.get("model") or ""),
                    "connection": cname,
                }
            )
    return roles


def _looks_like_path(value: str) -> bool:
    """Heuristic for path variables: absolute/home/env paths or relative paths with a separator."""
    return value.startswith(("/", "~/", "$", "./", "../")) or (
        "/" in value and " " not in value and not value.startswith(("http://", "https://"))
    )


def _path_vars(vars_: dict[str, Any], root: str) -> list[dict[str, object]]:
    """Path-like variables with expanded server paths and an existence hint (never a hard error)."""
    out: list[dict[str, object]] = []
    base = Path(root) if root else None
    for key in sorted(vars_):
        name = str(key)
        lowered = name.lower()
        if any(word in lowered for word in ("secret", "token", "password", "passwd", "key")):
            continue
        raw = vars_[key]
        if not isinstance(raw, str) or not raw.strip():
            continue
        text = os.path.expandvars(raw.strip())
        if not _looks_like_path(text):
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


def project_overview(spec: dict[str, Any], *, name: str) -> dict[str, Any]:
    """Overview payload for one loaded spec: identity, execution, roles/models, path vars, env names."""
    raw_vars = spec.get("vars")
    vars_: dict[str, Any]
    try:
        vars_ = resolve_vars(raw_vars) if isinstance(raw_vars, dict) else {}
    except ValueError:
        vars_ = raw_vars if isinstance(raw_vars, dict) else {}
    path = Path(str(spec.get("_path") or ""))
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
            "spec": _spec_source(path, spec),
            "repo": ref,
            "repo_url": _repo_url(ref),
            "branch": str(repo_spec.get("branch") or "-"),
            "root": root,
            "folder": str(repo_spec.get("subpath") or ""),
        },
        "execution": {
            "sandbox": {
                "image": str(raw_sandbox.get("image") or sandbox.DEFAULT_IMAGE),
                "cpus": str(raw_sandbox.get("cpus") or ""),
                "memory": str(raw_sandbox.get("memory") or ""),
                "cpu_request": str(raw_sandbox.get("cpu_request") or ""),
                "memory_request": str(raw_sandbox.get("memory_request") or ""),
            },
            "worktrees_dir": str(config.WORKTREES_DIR),
            "egress": str(spec.get("egress") or sandbox.EGRESS_AGENT),
            "max_parallel": spec.get("max_parallel"),
        },
        "roles": _roles(spec, vars_),
        "path_vars": _path_vars(vars_, root),
        "env_names": sorted(str(k) for k in env),
    }
